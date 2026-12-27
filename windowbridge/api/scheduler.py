"""Bounded multi-lane arbiter. Pending bodies live only in the encrypted outbox.

Transport writes never happen here. dispatch() commits the intent before the
caller writes once. Timeouts and uncertain results keep their exact lane lease.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import uuid4

TERMINALS = frozenset(("completed", "failed", "cancelled", "incomplete"))
IN_FLIGHT = frozenset(("dispatch_intent", "uncertain", "sent", "taken"))
HEALTH_WINDOW_SECONDS = 900.0
UNCLAIMED_MISS_SECONDS = 35.0
COOLDOWN_STREAK_THRESHOLD = 2
COOLDOWN_BASE_SECONDS = 60.0
COOLDOWN_MAX_SECONDS = 300.0
AGING_SECONDS = 30.0
PRIORITIES = ("low", "normal", "high")


def effective_priority(priority, waited):
    return min(2, priority + int(max(0.0, waited) // AGING_SECONDS))


class ScheduleError(Exception):
    def __init__(self, code, status=409):
        self.code = code
        self.status = status
        super().__init__(code)


@dataclass(frozen=True)
class Lease:
    id: str
    lane: str
    generation: str
    mid: str


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _cred(owner):
    if not isinstance(owner, str) or not 1 <= len(owner) <= 1024:
        raise ScheduleError("invalid_scope", 403)
    return _hash(owner)


def _lane(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Z]", value) is not None


def _gen(value):
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None
    )


class Scheduler:
    """Single service owns transport. SQL transactions additionally serialize leases.

    Only verified, idle lanes should be passed to reserve(). Idempotency is
    scoped to principal + operation + key. Unkeyed equal inputs are distinct.
    Retention of released job metadata/idempotency keys is bounded by ttl.
    """

    def __init__(
        self,
        path=":memory:",
        *,
        max_queue=32,
        per_owner=8,
        max_bytes=32_000_000,
        max_records=4096,
        ttl=86400,
        clock=time.time,
    ):
        if min(max_queue, per_owner, max_bytes, max_records, ttl) < 1:
            raise ValueError("invalid scheduler limit")
        self.max_queue, self.per_owner, self.max_bytes = max_queue, per_owner, max_bytes
        self.max_records, self.ttl, self.clock = max_records, ttl, clock
        self._next_optimize = 0.0
        self.durable = str(path) != ":memory:"
        self.lock = threading.RLock()
        self.db = sqlite3.connect(
            str(path), check_same_thread=False, isolation_level=None
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA trusted_schema=OFF")
        try:
            app = self.db.execute("PRAGMA application_id").fetchone()[0]
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            catalog = {
                tuple(r)
                for r in self.db.execute(
                    "SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
                )
            }
            legacy = {
                ("table", "api4_jobs"),
                ("table", "api4_events"),
                ("index", "api4_state"),
                ("index", "api4_held"),
            }
            current = legacy | {("table", "api4_queue"), ("index", "api4_dispatch"),
                                ("index", "api4_expiry"), ("index", "api4_owner_dispatch")}
            if not (
                (app == 0 and version == 0 and (not catalog or catalog == legacy))
                or (app == 0x44575334 and version == 1 and catalog == legacy)
                or (app == 0x44575334 and version == 2 and catalog == current)
            ):
                raise ScheduleError("not_scheduler_database", 503)
        except BaseException:
            self.db.close()
            raise
        migrate = "ALTER TABLE api4_jobs ADD COLUMN priority INTEGER NOT NULL DEFAULT 1;" if version < 2 else ""
        self.db.executescript(f"""
            PRAGMA foreign_keys=ON;
            PRAGMA synchronous=FULL;
            PRAGMA secure_delete=ON;
            BEGIN IMMEDIATE;
            PRAGMA application_id=0x44575334;
            CREATE TABLE IF NOT EXISTS api4_jobs(
              seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
              owner TEXT NOT NULL, operation TEXT NOT NULL, digest TEXT NOT NULL, idem TEXT,
              lanes TEXT NOT NULL, size INTEGER NOT NULL, bg INTEGER NOT NULL,
              stage TEXT NOT NULL, lane TEXT, gen TEXT, mid TEXT,
              held INTEGER NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0,
              created REAL NOT NULL, changed REAL NOT NULL, dispatch_seq INTEGER NOT NULL DEFAULT 0,
              UNIQUE(owner,operation,idem)
            );
            {migrate}
            CREATE INDEX IF NOT EXISTS api4_state ON api4_jobs(stage,owner);
            CREATE UNIQUE INDEX IF NOT EXISTS api4_held ON api4_jobs(lane) WHERE held=1;
            CREATE INDEX IF NOT EXISTS api4_dispatch ON api4_jobs(dispatch_seq);
            CREATE INDEX IF NOT EXISTS api4_expiry ON api4_jobs(changed) WHERE held=0;
            CREATE INDEX IF NOT EXISTS api4_owner_dispatch ON api4_jobs(owner,dispatch_seq);
            CREATE TABLE IF NOT EXISTS api4_queue(
              job TEXT PRIMARY KEY REFERENCES api4_jobs(id) ON DELETE CASCADE,
              expires REAL NOT NULL, box BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS api4_events(
              job TEXT NOT NULL REFERENCES api4_jobs(id) ON DELETE CASCADE,
              seq INTEGER NOT NULL, type TEXT NOT NULL, at REAL NOT NULL,
              PRIMARY KEY(job,seq)
            );
            PRAGMA user_version=2;
            COMMIT;
        """)
        # The service owns this connection exclusively. Polling an empty queue
        # should not start transactions or scan the history on every idle tick.
        self._empty_at = self._empty_version()

    def _empty_version(self):
        if self.db.execute("SELECT 1 FROM api4_jobs LIMIT 1").fetchone() is None:
            return self.db.total_changes
        return None

    def maintain(self):
        """Periodic idle maintenance. Never delete an active, held or recoverable job."""
        now = self.clock()
        with self.lock:
            if now < self._next_optimize or self.db.total_changes == self._empty_at:
                return 0
            with self._txn():
                removed = self._expire(now)
            self.db.execute("PRAGMA optimize")
            self._empty_at = self._empty_version()
            self._next_optimize = now + 3600
            return removed

    def _expire(self, now):
        return self.db.execute(
            """DELETE FROM api4_jobs INDEXED BY api4_expiry WHERE held=0 AND changed < ? AND
            stage IN ('completed','failed','cancelled','incomplete')""", (now - self.ttl,)
        ).rowcount

    @contextmanager
    def _txn(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def close(self):
        with self.lock:
            self.db.close()

    def _event(self, rid, name, *, at=None):
        # Record the first observation of each internal milestone, not repeated
        # polls. Even prolonged transport flapping cannot grow a job indefinitely.
        if self.db.execute(
            "SELECT 1 FROM api4_events WHERE job=? AND type=?", (rid, name)
        ).fetchone():
            return
        n = self.db.execute(
            "SELECT coalesce(max(seq),-1)+1 FROM api4_events WHERE job=?", (rid,)
        ).fetchone()[0]
        self.db.execute(
            "INSERT INTO api4_events VALUES(?,?,?,?)", (rid, n, name, self.clock() if at is None else at)
        )

    def _stage(self, rid, stage, *, release=False):
        if stage == "dispatch_intent" or stage in TERMINALS:
            # Consuming the only recoverable body and committing the write intent
            # are indivisible. A crash cannot make a sent job eligible again.
            self.db.execute("DELETE FROM api4_queue WHERE job=?", (rid,))
        self.db.execute(
            "UPDATE api4_jobs SET stage=?, changed=?, held=CASE WHEN ? THEN 0 ELSE held END WHERE id=?",
            (stage, self.clock(), int(release), rid),
        )
        self._event(rid, stage)

    def submit(
        self,
        owner,
        operation,
        digest,
        *,
        lanes,
        key=None,
        background=False,
        size=0,
        response_id=None,
        allow_retry_unclaimed=False,
        allow_retry_failed=False,
        request_at=None,
        received_at=None,
        outbox=None,
        priority=1,
    ):
        scope = _cred(owner)
        if type(priority) is not int or not 0 <= priority <= 2:
            raise ScheduleError("invalid_priority", 400)
        if operation not in ("responses", "chat", "chat.completions"):
            raise ScheduleError("invalid_operation", 400)
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ScheduleError("invalid_digest", 400)
        if key is not None and (
            not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,256}", key)
        ):
            raise ScheduleError("invalid_idempotency_key", 400)
        if isinstance(lanes, str):
            lanes = (lanes,)
        if (
            not isinstance(lanes, (list, tuple, set, frozenset))
            or not lanes
            or not all(_lane(v) for v in lanes)
        ):
            raise ScheduleError("invalid_lanes", 400)
        lanes = "".join(sorted(set(lanes)))
        if type(size) is not int or size < 0 or size > self.max_bytes:
            raise ScheduleError("request_too_large", 413)
        if type(background) is not bool:
            raise ScheduleError("invalid_background", 400)
        rid = response_id if response_id is not None else "resp_" + uuid4().hex
        if not isinstance(rid, str) or not re.fullmatch(
            r"(?:resp_|chatcmpl[-_])[A-Za-z0-9_-]{1,128}", rid
        ):
            raise ScheduleError("invalid_response_id", 400)
        idem = _hash(key) if key is not None else None
        now = self.clock()
        with self._txn():
            self._expire(now)
            if idem is not None:
                old = self.db.execute(
                    "SELECT * FROM api4_jobs WHERE owner=? AND operation=? AND idem=?",
                    (scope, operation, idem),
                ).fetchone()
                if old:
                    if (
                        old["digest"] != digest
                        or old["bg"] != background
                        or old["lanes"] != lanes
                    ):
                        if (
                            allow_retry_failed
                            and old["bg"] == 0
                            and old["held"] == 0
                            and old["stage"] == "failed"
                        ):
                            return old["id"], False
                        raise ScheduleError("idempotency_conflict")
                    if (
                        allow_retry_unclaimed
                        and old["bg"] == 0
                        and old["held"] == 0
                        and old["stage"] == "cancelled"
                        and not self.db.execute(
                            "SELECT 1 FROM api4_events WHERE job=? AND type='taken'",
                            (old["id"],),
                        ).fetchone()
                    ):
                        self.db.execute(
                            "UPDATE api4_jobs SET idem=NULL WHERE id=?",
                            (old["id"],),
                        )
                    elif (
                        allow_retry_failed
                        and old["bg"] == 0
                        and old["held"] == 0
                        and old["stage"] == "failed"
                    ):
                        self.db.execute(
                            "UPDATE api4_jobs SET idem=NULL WHERE id=?",
                            (old["id"],),
                        )
                    else:
                        return old["id"], False
            # Held leases and the waiting queue are disjoint and small. An OR
            # here makes SQLite walk all archived jobs on every admission.
            totals = self.db.execute(
                """SELECT count(*),coalesce(sum(size),0),
                coalesce(sum(CASE WHEN owner=? THEN 1 ELSE 0 END),0) FROM (
                    SELECT size,owner FROM api4_jobs WHERE held=1
                    UNION ALL
                    SELECT size,owner FROM api4_jobs WHERE stage='queued' AND held=0
                )""",
                (scope,),
            ).fetchone()
            count = self.db.execute("SELECT count(*) FROM api4_jobs").fetchone()[0]
            if count >= self.max_records:
                # Preserve every idempotency promise and queryable background
                # result. Retire only released, unkeyed foreground diagnostics.
                removed = self.db.execute("""
                    DELETE FROM api4_jobs WHERE seq IN (
                        SELECT seq FROM api4_jobs WHERE held=0 AND bg=0 AND idem IS NULL
                        AND stage IN ('completed','cancelled','failed','incomplete')
                        ORDER BY changed,seq LIMIT ?
                    )""", (max(1, min(128, self.max_records // 16)),)).rowcount
                count -= removed
            if (
                max(
                    totals[0] - self.max_queue,
                    totals[2] - self.per_owner,
                    count - self.max_records,
                )
                >= 0
                or totals[1] + size > self.max_bytes
            ):
                raise ScheduleError("queue_full", 429)
            if self.db.execute("SELECT 1 FROM api4_jobs WHERE id=?", (rid,)).fetchone():
                raise ScheduleError("duplicate_response_id")
            self.db.execute(
                """INSERT INTO api4_jobs(id,owner,operation,digest,idem,lanes,size,bg,stage,created,changed,priority)
                VALUES(?,?,?,?,?,?,?,?,'queued',?,?,?)""",
                (
                    rid,
                    scope,
                    operation,
                    digest,
                    idem,
                    lanes,
                    size,
                    int(background),
                    now,
                    now,
                    priority,
                ),
            )
            if self.durable and outbox is not None:
                row = self._owned(owner, rid)
                expires, box = outbox.seal(row)
                self.db.execute("INSERT INTO api4_queue VALUES(?,?,?)", (rid, expires, box))
            if request_at is not None:
                self._event(rid, "request", at=request_at)
            if received_at is not None:
                self._event(rid, "received", at=received_at)
            self._event(rid, "queued")
            return rid, True

    def recent_timings(self):
        """Most recent dispatched turns, without prompts, handles or identities."""
        with self.lock:
            rows = self.db.execute("""
                WITH recent AS (
                    SELECT id,lane,stage,created FROM api4_jobs
                    WHERE dispatch_seq>0 ORDER BY dispatch_seq DESC LIMIT 50
                )
                SELECT r.id,r.lane,r.stage,r.created,e.type,e.at FROM recent r
                JOIN api4_events e ON r.id=e.job ORDER BY r.created DESC
            """).fetchall()
        jobs = {}
        for rid, lane, stage, created, kind, at in rows:
            jobs.setdefault(rid, (lane, stage, {"created": created}))[2][kind] = at
        return list(jobs.values())

    def timing_summary(self):
        from .metrics import timing_lines

        rows = self.recent_timings()
        if not rows:
            return "暂无派发记录"
        lines = timing_lines(rows)
        diag = self.lane_diagnostics()
        if diag:
            lane_parts = []
            for lane, info in sorted(diag.items()):
                status_label = {
                    "healthy": "健康",
                    "degraded": f"降级(连失{info['consecutive_misses']})",
                    "cooldown": f"冷却({info['cooldown_remaining']:.0f}s/连失{info['consecutive_misses']})",
                    "idle": "空闲",
                }.get(info["status"], info["status"])
                lat = (
                    f"接单中位{info['median_pickup_s']:.2f}s"
                    if info["median_pickup_s"] is not None
                    else "接单暂无"
                )
                lane_parts.append(
                    f"{lane}[{status_label} {info['score']}分 成{info['completed']}/败{info['failed']}/"
                    f"取{info['cancelled']}/超{info['timed_out']} {lat}]"
                )
            lines.append("通道健康：" + "；".join(lane_parts))
        return "\n".join(lines)

    @staticmethod
    def _cooldown_seconds(streak):
        if streak < COOLDOWN_STREAK_THRESHOLD:
            return 0.0
        exponent = min(streak - COOLDOWN_STREAK_THRESHOLD, 10)
        return min(COOLDOWN_MAX_SECONDS, COOLDOWN_BASE_SECONDS * (2**exponent))

    def lane_diagnostics(self, available=None):
        """Per-lane recent health, latency, miss streak, and bounded cooldown state.

        When `available` ({lane: generation}) is provided, stats are scoped strictly to
        those exact bindings. Without `available`, each recently observed lane is scoped
        to its latest observed binding. Never stores or exposes message bodies.
        """
        from statistics import median

        if available is not None and (
            not isinstance(available, dict)
            or not all(_lane(k) and _gen(v) for k, v in available.items())
        ):
            raise ScheduleError("invalid_lane_generation", 400)

        with self.lock:
            rows = [] if self.db.total_changes == self._empty_at or available == {} else self.db.execute("""
                WITH recent AS (
                    SELECT id, lane, gen, stage, created, changed, dispatch_seq
                    FROM api4_jobs INDEXED BY api4_dispatch
                    WHERE dispatch_seq>0 AND lane IS NOT NULL
                      AND stage IN ('completed','cancelled','failed','incomplete')
                    ORDER BY dispatch_seq DESC LIMIT 128
                )
                SELECT r.lane, r.gen, r.stage, r.created, r.changed,
                       max(CASE WHEN e.type='dispatch_intent' THEN e.at END),
                       max(CASE WHEN e.type='sent' THEN e.at END),
                       max(CASE WHEN e.type='taken' THEN e.at END),
                       max(CASE WHEN e.type='cancel_requested' THEN e.at END),
                       max(CASE WHEN e.type='completed' THEN e.at END),
                       max(CASE WHEN e.type='execution_timeout' THEN e.at END)
                FROM recent r
                LEFT JOIN api4_events e
                  ON e.job=r.id
                 AND e.type IN ('dispatch_intent','sent','taken','cancel_requested','completed','execution_timeout')
                GROUP BY r.id
                ORDER BY r.dispatch_seq DESC
            """).fetchall()

        now = self.clock()
        cutoff = now - HEALTH_WINDOW_SECONDS
        target_gens = dict(available) if available is not None else {}
        stats = {}

        def _entry(lane, gen):
            return stats.setdefault(
                lane,
                {
                    "generation": gen,
                    "completed": 0,
                    "failed": 0,
                    "cancelled": 0,
                    "timed_out": 0,
                    "consecutive_misses": 0,
                    "proven": False,
                    "_streak_open": True,
                    "_last_miss_at": None,
                    "_recent_ok": 0,
                    "_recent_bad": 0,
                    "_recent_pickups": [],
                    "_pickups": [],
                    "_totals": [],
                },
            )

        if available is not None:
            for lane, gen in sorted(available.items()):
                _entry(lane, gen)

        for (
            lane,
            gen,
            stage,
            created,
            changed,
            dispatched,
            sent,
            taken,
            cancel_at,
            completed_at,
            execution_timeout_at,
        ) in rows:
            if available is not None:
                if target_gens.get(lane) != gen:
                    continue
            else:
                expected_gen = target_gens.setdefault(lane, gen)
                if gen != expected_gen:
                    continue

            rec = _entry(lane, gen)
            if stage == "completed":
                rec["completed"] += 1
                if changed >= cutoff:
                    rec["_recent_ok"] += 1
                rec["proven"] = True
                rec["_streak_open"] = False
                if (
                    sent is not None
                    and taken is not None
                    and taken >= sent
                    and len(rec["_pickups"]) < 5
                ):
                    rec["_pickups"].append(taken - sent)
                    if changed >= cutoff:
                        rec["_recent_pickups"].append(taken - sent)
                end_at = completed_at if completed_at is not None else changed
                if (
                    end_at is not None
                    and created is not None
                    and end_at >= created
                    and len(rec["_totals"]) < 5
                ):
                    rec["_totals"].append(end_at - created)
                continue

            unclaimed_cancel_timeout = (
                stage == "cancelled"
                and taken is None
                and sent is not None
                and (
                    (
                        cancel_at is not None
                        and cancel_at - sent >= UNCLAIMED_MISS_SECONDS
                    )
                    or (
                        cancel_at is None
                        and changed - sent >= UNCLAIMED_MISS_SECONDS
                    )
                )
            )
            remote_failed = stage == "failed" and (
                sent is not None or dispatched is not None
            )
            remote_incomplete = stage == "incomplete" and (
                sent is not None or dispatched is not None
            )
            failed_timeout = (
                stage == "failed"
                and sent is not None
                and (
                    (taken is None and changed - sent >= UNCLAIMED_MISS_SECONDS)
                    or (taken is not None and changed - taken >= UNCLAIMED_MISS_SECONDS)
                )
            )
            execution_timeout = execution_timeout_at is not None
            is_timed_out = (
                unclaimed_cancel_timeout
                or failed_timeout
                or execution_timeout
                or stage == "incomplete"
            )

            if stage == "cancelled":
                rec["cancelled"] += 1
            elif stage == "failed":
                rec["failed"] += 1
            if is_timed_out:
                rec["timed_out"] += 1

            is_miss = (
                unclaimed_cancel_timeout
                or execution_timeout
                or remote_failed
                or remote_incomplete
            )
            if is_miss and changed >= cutoff:
                rec["_recent_bad"] += 1
            if rec["_streak_open"]:
                if changed < cutoff:
                    rec["_streak_open"] = False
                elif is_miss:
                    rec["consecutive_misses"] += 1
                    if rec["_last_miss_at"] is None:
                        rec["_last_miss_at"] = changed

        out = {}
        for lane in sorted(stats):
            rec = stats[lane]
            streak = rec["consecutive_misses"]
            last_miss = rec["_last_miss_at"]
            cooldown_dur = self._cooldown_seconds(streak)
            if cooldown_dur > 0.0 and last_miss is not None:
                cooldown_until = last_miss + cooldown_dur
                cooldown_remaining = max(0.0, cooldown_until - now)
            else:
                cooldown_until = None
                cooldown_remaining = 0.0
            in_cooldown = cooldown_remaining > 0.0
            missed = streak >= 1
            pickups = rec["_pickups"]
            totals = rec["_totals"]
            # Smooth a tiny sample with two prior successes. Use only recent
            # observations on this generation, excluding local refusals.
            ok, bad = rec["_recent_ok"], rec["_recent_bad"]
            latency = median(rec["_recent_pickups"]) if rec["_recent_pickups"] else 0
            score = round(100 - 60 * bad / (ok + bad + 2) - min(40, streak * 12)
                          - min(20, int(latency // 5) * 2) - (15 if in_cooldown else 0))
            score = max(0, score) if ok + bad else 75
            # Coarse buckets keep round-robin for similarly responsive lanes;
            # even one observed pickup separates direct vs relayed lanes.
            speed_bucket = int(median(pickups) // 5) if pickups else None
            if in_cooldown:
                health_status = "cooldown"
            elif missed:
                health_status = "degraded"
            elif rec["proven"]:
                health_status = "healthy"
            else:
                health_status = "idle"
            out[lane] = {
                "generation": rec["generation"],
                "score": score,
                "observations": ok + bad,
                "completed": rec["completed"],
                "failed": rec["failed"],
                "cancelled": rec["cancelled"],
                "timed_out": rec["timed_out"],
                "consecutive_misses": streak,
                "missed": missed,
                "proven": rec["proven"],
                "in_cooldown": in_cooldown,
                "cooldown_remaining": round(cooldown_remaining, 2),
                "cooldown_until": cooldown_until,
                "median_pickup_s": round(median(pickups), 2) if pickups else None,
                "median_total_s": round(median(totals), 2) if totals else None,
                "speed_bucket": speed_bucket,
                "status": health_status,
            }
        return out

    def lane_health(self, available):
        """Recent pickup times for this binding only. Never infer readiness here."""
        diag = self.lane_diagnostics(available)
        proven = {lane for lane, info in diag.items() if info["proven"]}
        missed = {lane for lane, info in diag.items() if info["missed"]}
        speed = {
            lane: info["speed_bucket"]
            for lane, info in diag.items()
            if info["speed_bucket"] is not None
        }
        return proven, missed, speed

    def reserve(
        self,
        available,
        *,
        deferred=(),
        fallback=(),
        prefer_success=False,
        preferred=None,
        live_ids=None,
        bindings=None,
    ):
        if not isinstance(available, dict) or not all(
            _lane(k) and _gen(v) for k, v in available.items()
        ):
            raise ScheduleError("invalid_lane_generation", 400)
        if not available:
            return None
        with self._txn():
            held = {
                r[0] for r in self.db.execute("SELECT lane FROM api4_jobs WHERE held=1")
            }
            free = set(available) - held
            if not free:
                return None
            # Stable sort preserves credential round-robin and FIFO ties within
            # an effective priority. Old jobs eventually compete at the top.
            rows = self.db.execute("""SELECT q.* FROM api4_jobs q WHERE q.stage='queued'
                ORDER BY (SELECT max(dispatch_seq) FROM api4_jobs WHERE owner=q.owner),q.seq""").fetchall()
            if not rows:
                return None
            now = self.clock()
            rows.sort(key=lambda r: -effective_priority(r["priority"], now - r["created"]))
            usage = {}
            if len(free) > 1:
                # Recent dispatches normally cover every candidate in a few
                # rows. A lane missing from this prefix may still have history.
                for lane, sequence in self.db.execute(
                    "SELECT lane,dispatch_seq FROM api4_jobs WHERE dispatch_seq>0 "
                    "ORDER BY dispatch_seq DESC LIMIT 64"
                ):
                    if lane in free:
                        usage.setdefault(lane, sequence)
                        if len(usage) == len(free):
                            break
                if len(usage) < len(free):
                    usage.update(self.db.execute(
                        "SELECT lane,max(dispatch_seq) FROM api4_jobs WHERE lane IS NOT NULL GROUP BY lane"
                    ))
            diag = self.lane_diagnostics(available) if len(available) > 1 else {}
            proven = (
                {l for l, info in diag.items() if info["proven"]}
                if prefer_success
                else set()
            )
            missed = {l for l, info in diag.items() if info["missed"]}
            cooling = {l for l, info in diag.items() if info["in_cooldown"]}
            streaks = {l: info["consecutive_misses"] for l, info in diag.items()}
            speed = (
                {
                    l: info["speed_bucket"]
                    for l, info in diag.items()
                    if info["speed_bucket"] is not None
                }
                if prefer_success
                else {}
            )
            for r in rows:
                if r["id"] in deferred or (live_ids is not None and r["id"] not in live_ids):
                    continue
                job_available = set(available).intersection(r["lanes"])
                pins = (bindings or {}).get(r["id"])
                if pins:
                    job_available = {l for l in job_available if pins.get(l) == available[l]}
                if r["lane"]:
                    # A reservation interrupted before intent keeps its original
                    # physical identity, including the session ledger MID.
                    job_available &= {r["lane"]} if available.get(r["lane"]) == r["gen"] else set()
                if not job_available:
                    continue
                eligible = free.intersection(job_available)
                if not eligible:
                    continue
                # Bounded cooldown: suppress cooling lanes whenever another eligible
                # lane in `available` is healthy (not in cooldown), even if momentarily
                # busy. Never suppress if this is the ONLY eligible lane or all are cooling.
                if len(job_available) > 1 and cooling:
                    if any(l not in cooling for l in job_available):
                        eligible = eligible - cooling
                        if not eligible:
                            continue
                rank_speed = (
                    prefer_success
                    and any(
                        l in speed
                        for l in eligible
                        if l in proven and l not in fallback
                    )
                )
                pref_lane = preferred.get(r["id"]) if preferred else None
                rank_score = bool(diag) and (prefer_success or all(diag[k]["observations"] for k in eligible))
                lane = min(
                    eligible,
                    key=lambda l: (
                        l in cooling,
                        (l in fallback and l not in proven) if prefer_success else False,
                        l in missed,
                        streaks.get(l, 0),
                        l in fallback,
                        l != pref_lane if pref_lane is not None else False,
                        -(diag[l]["score"] // 5) if rank_score else 0,
                        (l not in proven) if prefer_success else False,
                        (l not in speed, speed.get(l, 0)) if rank_speed else (False, 0),
                        usage.get(l, 0),
                        l,
                    ),
                )
                gen, mid = available[lane], r["mid"] or str(uuid4())
                self.db.execute(
                    """UPDATE api4_jobs SET lane=?,gen=?,mid=?,held=1,
                    dispatch_seq=(SELECT max(dispatch_seq)+1 FROM api4_jobs) WHERE id=?""",
                    (lane, gen, mid, r["id"]),
                )
                self._stage(r["id"], "reserved")
                if effective_priority(r["priority"], now - r["created"]) > r["priority"]:
                    self._event(r["id"], "aged")
                return Lease(r["id"], lane, gen, mid)
            return None

    def _lease_row(self, lease):
        if not isinstance(lease, Lease):
            raise ScheduleError("invalid_lease")
        row = self.db.execute(
            "SELECT * FROM api4_jobs WHERE id=? AND lane=? AND gen=? AND mid=?",
            (lease.id, lease.lane, lease.generation, lease.mid),
        ).fetchone()
        if row is None:
            raise ScheduleError("stale_lease")
        return row

    def _transition(self, lease, from_states, to, *, resumed=False, notified=False):
        with self._txn():
            row = self._lease_row(lease)
            if row["stage"] == "sent" and to == "sent" and row["held"] and notified:
                self._event(lease.id, "notified")
                return False
            if row["stage"] in from_states and row["held"]:
                self._stage(lease.id, to)
                if resumed:
                    self._event(lease.id, "child_resume")
                if notified:
                    self._event(lease.id, "notified")
                return True
            return False

    def dispatch(self, lease, *, resumed=False):
        return self._transition(lease, {"reserved"}, "dispatch_intent", resumed=resumed)

    def sent(self, lease, *, notified=False):
        return self._transition(lease, {"dispatch_intent", "uncertain"}, "sent", notified=notified)

    def taken(self, lease):
        return self._transition(
            lease, {"dispatch_intent", "uncertain", "sent"}, "taken"
        )

    def uncertain(self, lease):
        return self._transition(
            lease, {"dispatch_intent", "sent", "taken"}, "uncertain"
        )

    def finish(self, lease, status="completed", *, receipt_at=None, invalid_receipt=False,
               first_reply_at=None):
        if status not in TERMINALS:
            raise ValueError("invalid terminal status")
        with self._txn():
            row = self._lease_row(lease)
            if not row["held"] or row["stage"] in TERMINALS:
                return False
            if row["stage"] == "reserved" and status == "completed":
                raise ScheduleError("not_dispatched")
            if first_reply_at is not None:
                self._event(lease.id, "first_reply", at=first_reply_at)
            elif receipt_at is not None and status == "completed":
                # A single, fully validated reply is also the first observed part.
                self._event(lease.id, "first_reply", at=receipt_at)
            if receipt_at is not None:
                self._event(lease.id, "receipt", at=receipt_at)
                if invalid_receipt:
                    self._event(lease.id, "invalid_receipt", at=receipt_at)
            self._stage(lease.id, status, release=row["stage"] == "reserved")
            return True

    def written(self, owner, rid, first_at, finished_at):
        """Local transport completion is distinct from a client acknowledgement."""
        with self._txn():
            if self._owned(owner, rid)["stage"] != "completed":
                return
            if first_at is not None:
                self._event(rid, "first_write", at=first_at)
            self._event(rid, "client_write", at=finished_at)

    def client_receipt(self, owner, rid, *, at=None):
        """Only an explicit, authenticated client report can confirm receipt."""
        with self._txn():
            if self._owned(owner, rid)["stage"] != "completed":
                raise ScheduleError("result_not_complete")
            if not self.db.execute(
                "SELECT 1 FROM api4_events WHERE job=? AND type='client_write'", (rid,)
            ).fetchone():
                raise ScheduleError("result_not_written")
            self._event(rid, "client_received", at=at)

    def mark_execution_timeout(self, lease):
        if not isinstance(lease, Lease):
            raise ScheduleError("invalid_lease")
        with self._txn():
            row = self._lease_row(lease)
            if not row["held"] or row["stage"] in TERMINALS:
                return False
            self._event(lease.id, "execution_timeout")
            return True

    def acknowledge(self, lease):
        # Caller observed matching remote receipt acknowledged/definitively closed.
        with self._txn():
            row = self._lease_row(lease)
            if row["stage"] not in TERMINALS or not row["held"]:
                return False
            self.db.execute(
                "UPDATE api4_jobs SET held=0,changed=? WHERE id=?",
                (self.clock(), lease.id),
            )
            self._event(lease.id, "released")
            return True

    def outstanding(self):
        with self.lock:
            return [
                Lease(*r)
                for r in self.db.execute(
                    "SELECT id,lane,gen,mid FROM api4_jobs WHERE held=1 ORDER BY seq"
                )
            ]

    def _owned(self, owner, rid):
        row = self.db.execute(
            "SELECT * FROM api4_jobs WHERE id=? AND owner=?", (rid, _cred(owner))
        ).fetchone()
        if row is None:
            raise ScheduleError("not_found", 404)
        return row

    def _view(self, r):
        s = r["stage"]
        return {
            "id": r["id"],
            "stage": s,
            "status": s
            if s in TERMINALS
            else ("queued" if s == "queued" else "in_progress"),
            "created_at": int(r["created"]),
            "background": bool(r["bg"]),
            "cancel_requested": bool(r["cancel_requested"]),
            "held": bool(r["held"]),
        }

    def peek_by_key(self, owner, operation, key):
        """Read-only metadata lookup for an existing idempotency key in this owner scope."""
        if key is None:
            return None
        scope = _cred(owner)
        idem = _hash(key)
        with self.lock:
            row = self.db.execute(
                """SELECT id,digest,bg,lanes,stage,held,cancel_requested,created,changed,dispatch_seq
                FROM api4_jobs WHERE owner=? AND operation=? AND idem=?""",
                (scope, operation, idem),
            ).fetchone()
            return dict(row) if row is not None else None

    def admission_info(self, owner, rid):
        """Read-only metadata summary for an admitted job (never stores or returns bodies)."""
        scope = _cred(owner)
        with self.lock:
            row = self.db.execute(
                """SELECT id,stage,created,changed,bg,cancel_requested,held,dispatch_seq,idem IS NOT NULL AS has_idem
                FROM api4_jobs WHERE id=? AND owner=?""",
                (rid, scope),
            ).fetchone()
            if row is None:
                return None
            taken = bool(
                self.db.execute(
                    "SELECT 1 FROM api4_events WHERE job=? AND type='taken'",
                    (rid,),
                ).fetchone()
            )
            stage = row["stage"]
            return {
                "id": row["id"],
                "stage": stage,
                "status": stage
                if stage in TERMINALS
                else ("queued" if stage == "queued" else "in_progress"),
                "created_at": int(row["created"]),
                "changed_at": float(row["changed"]),
                "background": bool(row["bg"]),
                "cancel_requested": bool(row["cancel_requested"]),
                "held": bool(row["held"]),
                "taken": taken,
                "dispatch_seq": int(row["dispatch_seq"]),
                "has_idem": bool(row["has_idem"]),
            }

    def status(self, owner, rid):
        with self.lock:
            return self._view(self._owned(owner, rid))

    def cancel(self, owner, rid, *, disconnect=False, local=False, pickup_timeout=False):
        with self._txn():
            r = self._owned(owner, rid)
            if disconnect and r["bg"]:
                return self._view(r)
            if not disconnect and not local and not r["bg"]:
                raise ScheduleError("not_background", 400)
            if r["stage"] in ("queued", "reserved"):
                self._stage(rid, "cancelled", release=True)
            elif (
                r["stage"] in IN_FLIGHT and not r["cancel_requested"] and not disconnect
            ):
                self.db.execute(
                    "UPDATE api4_jobs SET cancel_requested=1 WHERE id=?", (rid,)
                )
                self._event(rid, "cancel_requested")
                if pickup_timeout:
                    self._event(rid, "pickup_timeout")
            return self._view(self._owned(owner, rid))

    def events(self, owner, rid, after=-1):
        # Internal ledger cursors only, not SSE sequence numbers.
        if type(after) is not int or after < -1 or after >= 2**63:
            raise ScheduleError("invalid_cursor", 400)
        with self.lock:
            self._owned(owner, rid)
            return [
                dict(r)
                for r in self.db.execute(
                    "SELECT seq,type,at FROM api4_events WHERE job=? AND seq>? ORDER BY seq",
                    (rid, after),
                )
            ]

    def reject_queued(self, owner, rid):
        with self._txn():
            if self._owned(owner, rid)["stage"] == "queued":
                self._stage(rid, "failed", release=True)

    def cold_start(self):
        """Requeue only protected pre-intent records. Never infer a safe resend."""
        with self._txn():
            for r in self.db.execute("""
                SELECT j.id,j.stage,j.bg,j.idem,q.expires,
                    EXISTS(SELECT 1 FROM api4_events e WHERE e.job=j.id AND e.type='dispatch_intent') AS attempted
                FROM api4_jobs j LEFT JOIN api4_queue q ON q.job=j.id
                WHERE j.stage IN ('queued','reserved','dispatch_intent')
            """).fetchall():
                if r["stage"] == "dispatch_intent" or r["attempted"]:
                    self.db.execute("DELETE FROM api4_queue WHERE job=?", (r["id"],))
                    self._stage(r["id"], "uncertain")
                elif r["expires"] is not None and r["expires"] > self.clock() and (r["bg"] or r["idem"]):
                    self._stage(r["id"], "queued", release=True)
                    self._event(r["id"], "restart_pending")
                else:
                    self._stage(r["id"], "failed", release=True)

    def waiting(self, owner):
        with self.lock:
            return [dict(r) for r in self.db.execute("""
                SELECT j.id,j.operation,j.lanes,j.bg,j.created,j.priority,j.lane,j.gen,q.expires
                FROM api4_jobs j JOIN api4_queue q ON q.job=j.id
                WHERE j.stage='queued' AND j.owner=? ORDER BY j.seq
            """, (_cred(owner),))]

    def queued_payload(self, owner, rid):
        from .outbox import unseal

        with self.lock:
            row = self._owned(owner, rid)
            sealed = self.db.execute("SELECT expires,box FROM api4_queue WHERE job=?", (rid,)).fetchone()
            if row["stage"] != "queued" or not sealed or sealed["expires"] <= self.clock():
                raise ScheduleError("queue_entry_unavailable")
            return unseal(row, sealed["expires"], sealed["box"])

    def claim_cancels(self, current):
        """Return once-only cancel write intents matching a *fresh* worker observation."""
        with self._txn():
            intents = []
            for r in self.db.execute("""SELECT id,lane,gen,mid,stage FROM api4_jobs j
                WHERE held=1 AND cancel_requested=1 AND NOT EXISTS (
                    SELECT 1 FROM api4_events e WHERE e.job=j.id AND e.type='cancel_intent'
                )""").fetchall():
                if r["stage"] in IN_FLIGHT and current.get(r["lane"]) == (
                    r["gen"],
                    r["mid"],
                ):
                    self._event(r["id"], "cancel_intent")
                    intents.append(Lease(r["id"], r["lane"], r["gen"], r["mid"]))
            return intents
