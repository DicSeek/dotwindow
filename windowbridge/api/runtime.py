"""Qt-independent scheduler bridge. One process owns each durable journal.

The Qt driver supplies fresh, verified idle lanes and actual worker receipts.
This layer cannot turn a client disconnect into a confirmed remote cancellation.
Only authenticated, protected requests without a dispatch intent can be restored.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
import time
from collections import OrderedDict

from .scheduler import (
    AGING_SECONDS,
    IN_FLIGHT,
    TERMINALS,
    ScheduleError,
    Scheduler,
    effective_priority,
)

RETRYABLE_FAILED_CODES = frozenset(
    ("invalid_child_receipt", "invalid_backend_reply", "turn_ended")
)
MAX_FAILED_RETRIES = 1
_OUTCOME_CAP = 4096
_SECRET_RE = re.compile(
    r"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b(?:sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9_./=+-]{24,})\b)"
)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def sanitize_error_message(message, *, limit=160, redact=None):
    """Strip secrets and control chars and bound length for safe logs and 409 diagnostics."""
    if not isinstance(message, str) or not message:
        return ""
    text = message
    if redact and isinstance(redact, str):
        text = text.replace(redact, "[REDACTED]")
    text = _SECRET_RE.sub("[REDACTED]", text)
    text = _CTRL_RE.sub(" ", text)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: max(1, limit - 3)].rstrip() + "..."
    return text


def _error(code, detail):
    return {
        "error": {
            "type": "server_error",
            "code": code,
            "message": detail,
            "param": None,
        }
    }


class _Instance:
    def __init__(self, path):
        self.file = None
        if str(path) == ":memory:":
            return
        f = open(str(path) + ".lock", "a+b")  # noqa: SIM115 -- held for the service lifetime
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            f.close()
            raise ScheduleError("scheduler_in_use", 503) from e
        self.file = f

    def close(self):
        if self.file is not None:
            self.file.close()
            self.file = None


class NativeRuntime:
    def __init__(
        self,
        path=":memory:",
        *,
        lanes=("A",),
        on_finish=None,
        on_reserve=None,
        on_terminal=None,
        redactor=None,
        redact_token=None,
        **limits,
    ):
        self.lanes = tuple(lanes)
        if (
            not self.lanes
            or len(set(self.lanes)) != len(self.lanes)
            or any(
                not isinstance(k, str) or len(k) != 1 or not "A" <= k <= "Z"
                for k in self.lanes
            )
        ):
            raise ValueError("invalid configured lanes")
        self._lock = threading.RLock()
        self._delivery = threading.Condition(self._lock)
        self._instance = _Instance(path)
        try:
            self.scheduler = Scheduler(path, **limits)
            self.scheduler.cold_start()
            # A live call can leave _calls before its worker ACK arrives. Keep
            # those ordinary ACKs distinct from leases needing reconciliation.
            self._held_version = -1
            self._cancel_check = None
            self._review_leases = set(self.held_leases())
            self._storage_errors = set()
        except BaseException:
            if hasattr(self, "scheduler"):
                self.scheduler.close()
            self._instance.close()
            raise
        self._calls = {}
        self._parked = {}
        self._pending_bookkeeping = OrderedDict()
        self._next_maintenance = 0.0
        self.restored = self.restore_failures = 0
        self.repaired = 0
        self.read_committed = None
        self._admissions = 0
        self._outcomes = OrderedDict()
        self._failed_retries = OrderedDict()
        self._retry_blocks = OrderedDict()
        self.on_finish = on_finish
        self.on_reserve = on_reserve
        self.on_terminal = on_terminal
        self.redactor = redactor
        self.redact_token = redact_token
        self.closed = False
        self.accepting = True
        self.wake = None

    def _redaction_value(self):
        for value in (
            getattr(self, "redactor", None),
            getattr(self, "redact_token", None),
        ):
            if (isinstance(value, str) and value) or callable(value):
                return value
        return None

    def _sanitize_message(self, message, *, limit=160):
        redactor = self._redaction_value()
        if callable(redactor):
            try:
                message = redactor(message)
            except Exception:  # noqa: BLE001 -- never expose the input if a custom redactor fails
                return "[REDACTED]"
            redactor = None
        return sanitize_error_message(
            message,
            limit=limit,
            redact=redactor if isinstance(redactor, str) else None,
        )

    @staticmethod
    def _retry_key(owner, operation, key):
        return (
            hashlib.sha256(owner.encode("utf-8")).hexdigest(),
            operation,
            hashlib.sha256(key.encode("utf-8")).hexdigest(),
        )

    def _record_outcome(self, rid, status, obj, *, diag=None):
        err = obj.get("error") if isinstance(obj, dict) else None
        err = err if isinstance(err, dict) else {}
        rstatus = obj.get("status") if isinstance(obj, dict) else None
        code = err.get("code")
        if not isinstance(code, str) or not code:
            if status == 200 and rstatus == "cancelled":
                code = "cancelled"
            elif status == 200 and isinstance(rstatus, str):
                code = rstatus
            else:
                code = None
        msg = self._sanitize_message(err.get("message", "")) if err.get("message") else ""
        safe_diag = dict(diag) if isinstance(diag, dict) else None
        rec = {
            "status": status,
            "rstatus": rstatus if isinstance(rstatus, str) else None,
            "code": code,
            "message": msg,
            "diag": safe_diag,
            "at": self.scheduler.clock(),
        }
        self._outcomes[rid] = rec
        self._outcomes.move_to_end(rid)
        cap = max(self.scheduler.max_records, _OUTCOME_CAP)
        while len(self._outcomes) > cap:
            self._outcomes.popitem(last=False)

    def _prune_failed_retries(self):
        cutoff = self.scheduler.clock() - self.scheduler.ttl
        while self._failed_retries:
            _cnt, ts = next(iter(self._failed_retries.values()))
            if ts < cutoff or len(self._failed_retries) > max(self.scheduler.max_records, _OUTCOME_CAP):
                self._failed_retries.popitem(last=False)
            else:
                break

    def _set_retry_block(self, rid, reason, count=0):
        self._retry_blocks[rid] = (reason, count)
        self._retry_blocks.move_to_end(rid)
        cap = max(self.scheduler.max_records, _OUTCOME_CAP)
        while len(self._retry_blocks) > cap:
            self._retry_blocks.popitem(last=False)

    def admit(
        self,
        call,
        *,
        owner,
        operation,
        digest,
        key=None,
        lanes=None,
        background=False,
        size=0,
        response_id=None,
        on_admit=None,
        allow_retry_unclaimed=False,
        allow_retry_failed=False,
        outbox=None,
        priority=None,
    ):
        allowed = tuple(self.lanes if lanes is None else lanes)
        if priority is None:
            priority = 0 if background or getattr(call, "native_auxiliary", False) else 1
        if not allowed or not set(allowed).issubset(self.lanes):
            raise ScheduleError("lane_not_enabled", 403)
        with self._lock:
            if self.closed:
                raise ScheduleError("service_stopping", 503)
            if not self.accepting:
                raise ScheduleError("admission_paused", 503)
            retry_key = None
            retry_of = None
            retry_attempt = 0
            failed_retry_eligible = False
            block_reason = None
            prior_retries = 0
            existing = (
                self.scheduler.peek_by_key(owner, operation, key)
                if key is not None and isinstance(key, str) and re.fullmatch(r"[!-~]{1,256}", key)
                else None
            )
            if existing is not None:
                self._prune_failed_retries()
                retry_key = self._retry_key(owner, operation, key)
                prior_retries = self._failed_retries.get(retry_key, (0, 0.0))[0]
                old_stage = existing["stage"]
                old_held = bool(existing["held"])
                if existing["bg"]:
                    block_reason = "background_job"
                elif old_held:
                    block_reason = "held_awaiting_release"
                elif old_stage == "completed":
                    block_reason = "already_completed"
                elif old_stage == "incomplete":
                    block_reason = "already_incomplete"
                elif old_stage == "cancelled":
                    if not allow_retry_unclaimed:
                        block_reason = "explicit_key_or_policy"
                    else:
                        block_reason = "taken_cancelled"
                elif old_stage == "failed":
                    outcome = self._outcomes.get(existing["id"])
                    code = outcome.get("code") if outcome else None
                    if not allow_retry_failed:
                        block_reason = "explicit_key_or_policy"
                    elif outcome is None:
                        block_reason = "outcome_unavailable"
                    elif code not in RETRYABLE_FAILED_CODES:
                        block_reason = "non_retryable_code"
                    elif prior_retries >= MAX_FAILED_RETRIES:
                        block_reason = "budget_exhausted"
                    else:
                        failed_retry_eligible = True
                        if (
                            not background
                            and existing["digest"] == digest
                            and existing["lanes"] == "".join(sorted(set(allowed)))
                        ):
                            retry_of = existing["id"]
                            retry_attempt = prior_retries + 1
                        else:
                            block_reason = "digest_or_lane_mismatch"
                else:
                    block_reason = "in_flight"
            rid, inserted = self.scheduler.submit(
                owner,
                operation,
                digest,
                lanes=allowed,
                key=key,
                background=background,
                size=size,
                response_id=response_id
                or (("resp_" if operation == "responses" else "chatcmpl-") + call.id),
                allow_retry_unclaimed=allow_retry_unclaimed,
                allow_retry_failed=failed_retry_eligible,
                request_at=getattr(call, "native_request_at", None),
                received_at=getattr(call, "native_received_at", None),
                outbox=outbox, priority=priority,
            )
            if not inserted and block_reason is not None:
                self._set_retry_block(rid, block_reason, prior_retries)
            if inserted:
                call.native_lease = None
                call.native_rid = rid
                call.native_operation = operation
                self._admissions += 1
                call.native_number = self._admissions
                call.native_background = background
                call.native_priority = priority
                call.native_lanes = frozenset(allowed)
                call.native_admitted_at = time.monotonic()
                call.native_reserved_at = None
                call._disconnected = False
                if retry_key is None and key is not None:
                    retry_key = self._retry_key(owner, operation, key)
                call.native_retry_key = retry_key
                if retry_of is not None:
                    call.native_retry_of = retry_of
                    call.native_retry_attempt = retry_attempt
                if on_admit is not None:
                    try:
                        on_admit(call, rid)
                    except Exception:
                        self.scheduler.reject_queued(owner, rid)
                        self._record_outcome(
                            rid,
                            500,
                            _error("admit_failed", "Admission hook failed before dispatch."),
                        )
                        raise
                if existing is not None:
                    self._retry_blocks.pop(existing["id"], None)
                if retry_of is not None and retry_key is not None:
                    self._failed_retries[retry_key] = (retry_attempt, self.scheduler.clock())
                    self._failed_retries.move_to_end(retry_key)
                # A busy lane can stay occupied beyond the initial grace period.
                # Preserve precedence for just the first matching interactive turn.
                if getattr(self, "desktop_priority", False) and not getattr(call, "native_not_before", 0):
                    now = time.monotonic()
                    for earlier, principal in self._calls.values():
                        if (principal == owner and earlier.native_lease is None
                                and earlier.native_lanes == call.native_lanes
                                and getattr(earlier, "native_not_before", 0) > now
                                and not getattr(earlier, "native_yield_to", None)):
                            earlier.native_yield_to = rid
                self._calls[rid] = (call, owner)
                call.finish = lambda status, obj: self._finish(call, status, obj)
            if inserted and self.wake:
                try:
                    self.wake()
                except RuntimeError:
                    # Qt shutdown may already have deleted the signal owner; the durable
                    # admission remains valid. The timer is an independent fallback.
                    pass
            return rid, inserted

    def load_waiting(self, owner):
        """Read metadata only. Foreign credentials cannot consume or fail parked jobs."""
        with self._lock:
            self.owner_scope = owner
            self._parked = {r["id"]: r for r in self.scheduler.waiting(owner)}
            return tuple(rid for rid, r in self._parked.items() if r["bg"])

    def reconnect(self, owner, operation, key, digest):
        """A foreground waiter must present the original key and exact body again."""
        with self._lock:
            if not self._parked or not isinstance(key, str) or owner != self.owner_scope:
                return None
            row = self.scheduler.peek_by_key(owner, operation, key)
            if not row or row["id"] not in self._parked or row["bg"] or row["digest"] != digest:
                return None
            return self.scheduler.queued_payload(owner, row["id"])

    def restore(self, owner, saved, call):
        """Attach once to the original queue row. Never call submit or replay admission hooks."""
        from .outbox import preparation

        with self._lock:
            rid = saved.id
            if (self.closed or not self.accepting or owner != self.owner_scope or rid not in self._parked
                    or rid in self._calls or call.id != saved.call_id
                    or self.scheduler.status(owner, rid)["stage"] != "queued"):
                raise ScheduleError("queue_entry_unavailable")
            if not set(saved.lanes) <= set(self.lanes) or preparation(call) != saved.data.prepared:
                raise ScheduleError("queue_context_changed")
            now = self.scheduler.clock()
            remaining = saved.data.expires - now
            if remaining <= 0 or now < saved.created:
                raise ScheduleError("queue_entry_expired")
            monotonic = time.monotonic()
            call.deadline = monotonic + remaining
            if call.continuation:
                call.continuation = (call.deadline, call.continuation[1])
            call.created_at = int(saved.created)
            call.native_rid = rid
            call.native_lease = call.native_reserved_at = None
            call.native_operation = saved.operation
            call.native_priority = saved.priority
            call.native_background = bool(self._parked[rid]["bg"])
            call.native_lanes = frozenset(saved.lanes)
            call.native_restore_pins = saved.data.pins
            call.native_admitted_at = monotonic - (now - saved.created)
            call._disconnected = False
            self._admissions += 1
            call.native_number = self._admissions
            call.finish = lambda status, obj: self._finish(call, status, obj)
            self._calls[rid] = (call, owner)
            self._parked.pop(rid)
            self.restored += 1
            if self.wake:
                try:
                    self.wake()
                except RuntimeError:
                    pass
            return rid, True

    def _note_unsent_terminal(self, call, state):
        """The scheduler has already closed an unsent turn. Never hold its waiter
        or its conversation open because the separate session ledger is busy.
        Retry just the content-free terminal marker, never the original request.
        """
        if self.on_terminal is None:
            return
        rid = call if isinstance(call, str) else call.native_rid
        try:
            self.on_terminal(call, state)
        except Exception:  # noqa: BLE001 -- an optional persistence hook cannot strand the waiter
            self._pending_bookkeeping[rid] = state
            self._pending_bookkeeping.move_to_end(rid)
            if len(self._pending_bookkeeping) > self.scheduler.max_records:
                self._pending_bookkeeping.popitem(last=False)
        else:
            self._pending_bookkeeping.pop(rid, None)

    def reject_waiting(self, rid):
        with self._lock:
            if rid in self._parked:
                self.scheduler.reject_queued(self.owner_scope, rid)
                self._parked.pop(rid)
                self.restore_failures += 1
                self._note_unsent_terminal(rid, "failed")

    def maintain(self):
        with self._lock:
            now = self.scheduler.clock()
            if self.closed or now < self._next_maintenance:
                return
            self._next_maintenance = now + 1.0
            # Bound work on the GUI thread. Failed rows rotate to the back.
            for _ in range(min(4, len(self._pending_bookkeeping))):
                rid, state = self._pending_bookkeeping.popitem(last=False)
                self._note_unsent_terminal(rid, state)
            for rid, record in list(self._parked.items()):
                if record["expires"] <= now:
                    self.reject_waiting(rid)
            for rid, (call, owner) in list(self._calls.items()):
                if call.native_lease is None and not call.live():
                    self._drop_queued(owner, rid, call)

    def idle_maintenance(self):
        with self._lock:
            if not self.closed and not self._calls:
                return self.scheduler.maintain()
        return 0

    def repair(self, lease):
        """Verify durable output after a local failure. No remote writes or inferred success."""
        with self._lock:
            if not self.read_committed or lease not in self._storage_errors:
                return False
            current = self.recovery_status(lease)
            if not current or current["stage"] in TERMINALS:
                # A post-terminal bookkeeping failure still needs startup checks.
                return False
            try:
                status = self.read_committed(lease)
                if status not in TERMINALS or not self.scheduler.finish(lease, status):
                    return False
                if self.on_terminal:
                    self.on_terminal(lease, status)
            except (OSError, sqlite3.Error, ValueError, ScheduleError):
                return False
            self._storage_errors.discard(lease)
            self._review_leases.add(lease)
            self.repaired += 1
            return True

    def _persistence_failed(self, call, stage):
        """Keep a potentially committed result for reconciliation on restart."""
        lease = call.native_lease
        try:
            if stage == "reserved":
                # No dispatch intent was written. There is no remote turn.
                if self.scheduler.finish(lease, "failed"):
                    self._note_unsent_terminal(call, "failed")
            else:
                self._storage_errors.add(lease)
                self.scheduler.uncertain(lease)
        except (OSError, sqlite3.Error):
            # The journal itself can be out of space. Its existing held row
            # remains the durable guard even if we cannot update the stage.
            self._storage_errors.add(lease)
        self._calls.pop(lease.id, None)
        obj = _error("persistence_failed", "Could not commit the result.")
        self._record_outcome(lease.id, 503, obj)
        if not call.reply.done():
            call.reply.set_result((503, obj))
        return False

    def _finish(self, call, status, obj):
        with self._lock:
            cur = self._calls.get(call.native_rid)
            if cur is None or cur[0] is not call or self.closed:
                return False
            lease = call.native_lease
            if lease is None:
                # Only get_for() delivers calls to the transport.
                raise ScheduleError("not_reserved")
            state = self.scheduler.status(cur[1], lease.id)
            st = state["stage"]
            confirmed_cancel = isinstance(obj, dict) and obj.get("status") == "cancelled"
            if status < 400 and state.get("cancel_requested") and not confirmed_cancel:
                status, obj = 409, _error("cancelled", "Local cancellation suppressed the result.")
            if st in TERMINALS:
                return False
            if status < 400 and st == "reserved":
                raise ScheduleError("not_dispatched")
            # Application persistence, if enabled, precedes exposure and remote ack.
            if self.on_finish is not None:
                try:
                    status, obj = self.on_finish(call, status, obj)
                except Exception:  # noqa: BLE001 -- arbitrary storage hook failures hold the lease
                    return self._persistence_failed(call, st)
            terminal = "failed" if status >= 400 else "completed"
            if (
                status < 400
                and isinstance(obj, dict)
                and obj.get("status") in TERMINALS
            ):
                terminal = obj["status"]
            try:
                if not self.scheduler.finish(
                    lease, terminal, receipt_at=getattr(call, "native_receipt_at", None),
                    invalid_receipt=getattr(call, "native_invalid_receipt", False),
                    first_reply_at=getattr(call, "native_first_reply_at", None),
                ):
                    return False
            except (OSError, sqlite3.Error):
                return self._persistence_failed(call, st)
            if st == "reserved":
                self._note_unsent_terminal(call, terminal)
            elif self.on_terminal is not None:
                try:
                    self.on_terminal(call, terminal)
                except Exception:  # noqa: BLE001 -- session bookkeeping is part of the commit
                    return self._persistence_failed(call, st)
            self._record_outcome(
                lease.id,
                status,
                obj,
                diag=getattr(call, "last_error_diag", None),
            )
            rk = getattr(call, "native_retry_key", None)
            if rk is not None and terminal == "completed":
                self._failed_retries.pop(rk, None)
            self._calls.pop(lease.id, None)
            if not call.reply.done():
                call.reply.set_result((status, obj))
            return True

    def queued_calls(self):
        with self._lock:
            if self.closed:
                return ()
            return tuple(
                (rid, call)
                for rid, (call, _) in self._calls.items()
                if call.native_lease is None and call.live()
            )

    def has_calls(self):
        with self._lock:
            return bool(self._calls)

    def held_leases(self):
        """This process exclusively owns the journal. Re-read after any write."""
        with self.scheduler.lock:
            if getattr(self, "closed", False):
                return ()
            version = self.scheduler.db.total_changes
            if self._held_version != version:
                self._held = tuple(self.scheduler.outstanding())
                self._held_version = version
            return self._held

    @property
    def recoveries(self):
        with self._lock:
            return {t.lane: t for t in self.held_leases()
                    if t in self._review_leases or t in self._storage_errors}

    def require_review(self, call):
        """End a live waiter without guessing an outcome or releasing its lease."""
        with self._lock:
            lease = call.native_lease
            if self.closed or not lease or lease not in self.held_leases():
                return False
            if call.reply.done():
                # A confirmed local result may have lost its remote ACK. An
                # empty slot still requires operator review before release.
                if not self.can_ack(call) or lease.id in self._calls:
                    return False
                self._review_leases.add(lease)
                return True
            if self._calls.get(lease.id, (None,))[0] is not call:
                return False
            self.scheduler.uncertain(lease)
            self._review_leases.add(lease)
            self._calls.pop(lease.id)
            obj = _error("result_unavailable", "Check the original turn in DotWindow. Do not resend automatically.")
            self._record_outcome(lease.id, 502, obj)
            call.reply.set_result((502, obj))
            return True

    def recovery_status(self, lease):
        """Check both the original local scope and the exact held lease."""
        with self._lock:
            if self.recoveries.get(lease.lane) != lease or lease.id in self._calls:
                return None
            owner = getattr(self, "owner_scope", None)
            if owner is None:
                return None
            try:
                status = self.scheduler.status(owner, lease.id)
                status["storage_error"] = lease in self._storage_errors
                return status
            except ScheduleError as exc:
                if exc.code == "not_found":
                    return None
                raise

    def cancel_recovery(self, lease):
        with self._lock:
            state = self.recovery_status(lease)
            if (not state or state["storage_error"] or state["stage"] not in IN_FLIGHT
                    or state["cancel_requested"]):
                return False
            return self._cancel(self.owner_scope, lease.id, False, local=True)["cancel_requested"]

    def cancel_queued(self, rid):
        """Cancel only a still-queued item selected in this instance's local UI."""
        with self._lock:
            if not self.closed and rid in self._parked:
                return self._cancel(self.owner_scope, rid, False, local=True)["stage"] == "cancelled"
            entry = self._calls.get(rid)
            if self.closed or not entry:
                return False
            call, owner = entry
            if (call.native_lease is not None or not call.live()
                    or owner != getattr(self, "owner_scope", owner)):
                return False
            return self._cancel(owner, rid, False, local=True)["stage"] == "cancelled"

    def queue_snapshot(self, *, details=False):
        """Read-only, content-free snapshot of active and queued requests."""
        with self._lock:
            now = time.monotonic()
            active, waiting = [], []
            held = {lease.id: lease for lease in self.held_leases()}
            recoveries = self.recoveries
            in_flight = len(held) - len(recoveries)
            queued_interactive = 0
            queued_auxiliary = 0
            oldest_wait = None
            for rid, (call, owner) in self._calls.items():
                lease = call.native_lease
                auxiliary = getattr(call, "native_auxiliary", False)
                if not lease and not call.live():
                    continue
                reserved = call.native_reserved_at
                wait = max(0.0, (reserved if reserved is not None else now) - call.native_admitted_at)
                if lease is None:
                    if auxiliary or call.native_background:
                        queued_auxiliary += 1
                    else:
                        queued_interactive += 1
                    oldest_wait = wait if oldest_wait is None else max(oldest_wait, wait)
                elif rid not in held:
                    in_flight += 1
                if details and owner == getattr(self, "owner_scope", owner):
                    held.pop(rid, None)
                    (active if lease else waiting).append({
                        "id": rid,
                        "number": call.native_number,
                        "lanes": (lease.lane,) if lease else tuple(sorted(call.native_lanes)),
                        "phase": "active" if lease else "queued",
                        "kind": "background" if call.native_background else "auxiliary" if auxiliary else "interactive",
                        "operation": call.native_operation,
                        "priority": call.native_priority,
                        "effective_priority": effective_priority(call.native_priority, wait),
                        "wait_s": wait,
                        "run_s": max(0.0, now - reserved) if reserved is not None else None,
                        "cancel_requested": bool(getattr(call, "cancel_requested", False)),
                    })
            snapshot = {
                "lanes": self.lanes,
                "recovery_lanes": tuple(recoveries),
                "single_lane": len(self.lanes) == 1,
                "in_flight": in_flight,
                "queued_total": queued_interactive + queued_auxiliary,
                "queued_interactive": queued_interactive,
                "queued_auxiliary": queued_auxiliary,
                "oldest_wait_s": round(oldest_wait, 2) if oldest_wait is not None else None,
            }
            if details:
                # A committed call may already have left _calls before the ACK.
                remaining = [{
                    "id": lease.id, "lanes": (lease.lane,),
                    "phase": "recovery" if lease.lane in recoveries else "ack",
                } for lease in held.values()]
                parked = [{"id": rid, "lanes": tuple(row["lanes"]), "phase": "parked",
                           "kind": "background" if row["bg"] else "interactive",
                           "operation": row["operation"], "priority": row["priority"],
                           "wait_s": max(0, self.scheduler.clock() - row["created"])}
                          for rid, row in self._parked.items()]
                snapshot["rows"] = tuple(remaining + active + waiting + parked)
            if self._parked:
                snapshot["parked_total"] = len(self._parked)
            if self._pending_bookkeeping:
                snapshot["pending_bookkeeping"] = len(self._pending_bookkeeping)
            return snapshot

    def get_for(self, available, *, preferred=None, extra_deferred=()):
        with self._lock:
            if self.closed:
                return None
            for rid, (call, owner) in list(self._calls.items()):
                if call.native_lease is None and not call.live():
                    self._drop_queued(owner, rid, call)
            if not any(call.native_lease is None for call, _ in self._calls.values()):
                return None
            eligible = {k: g for k, g in available.items() if k in self.lanes}
            now = time.monotonic()
            deferred = set(extra_deferred)
            interactive_owners = set()
            if getattr(self, "desktop_priority", False):
                for c, owner in self._calls.values():
                    if not getattr(c, "native_auxiliary", False):
                        interactive_owners.add(owner)
            for rid, (call, owner) in self._calls.items():
                ahead = self._calls.get(getattr(call, "native_yield_to", None))
                if call.native_priority < 2 and now - call.native_admitted_at < AGING_SECONDS and (
                    getattr(call, "native_not_before", 0) > now
                    or (ahead and ahead[0].native_lease is None)
                    or (
                        getattr(call, "native_auxiliary", False)
                        and owner in interactive_owners
                    )
                ):
                    deferred.add(rid)
            # A queue pinned to A cannot use an idle B. Avoid opening a write
            # transaction on every pump until an eligible slot becomes ready.
            bindings = {rid: call.native_restore_pins for rid, (call, _) in self._calls.items()
                        if getattr(call, "native_restore_pins", None)}
            if not any(
                call.native_lease is None and rid not in deferred
                and not call.native_lanes.isdisjoint(eligible)
                and (rid not in bindings or any(eligible.get(k) == v for k, v in bindings[rid].items()))
                for rid, (call, _owner) in self._calls.items()
            ):
                return None
            while (lease := self.scheduler.reserve(eligible, deferred=deferred,
                                                   live_ids=self._calls, bindings=bindings,
                                                   fallback=getattr(self, "fallback_lanes", ()),
                                                   prefer_success=getattr(self, "desktop_priority", False),
                                                   preferred=preferred)) is not None:
                entry = self._calls.get(lease.id)
                if entry is None:
                    self.scheduler.finish(lease, "failed")
                    continue
                call = entry[0]
                call.native_lease = lease
                call.native_reserved_at = time.monotonic()
                route = getattr(call, "agent_route", ())
                candidates = getattr(call, "agent_candidates", ())
                if candidates and not route:
                    route = (lease.lane, lease.generation)
                    if route not in candidates:
                        call.finish(409, _error("lane_changed", "The authorized route changed."))
                        continue
                    scope, history, catalog = call.agent_turn
                    call.agent_route = route
                    call.agent_turn = (scope + route, history, catalog)
                if route and route != (lease.lane, lease.generation):
                    call.finish(409, _error("lane_changed", "The authorized route changed."))
                    continue
                if self.on_reserve is not None:
                    try:
                        self.on_reserve(call)
                    except (OSError, sqlite3.Error, ValueError, ScheduleError):
                        self._persistence_failed(call, "reserved")
                        continue
                return call, lease.lane
            return None

    def _drop_queued(self, owner, rid, call):
        # Native background jobs have an independent deadline; client disconnect
        # never reaches this path while that deadline remains valid.
        if call.native_background:
            self.scheduler.cancel(owner, rid)
        else:
            self.scheduler.cancel(owner, rid, disconnect=True)
        self._calls.pop(rid, None)
        self._note_unsent_terminal(call, "cancelled")
        exp_obj = _error("request_expired", "Request expired before dispatch.")
        self._record_outcome(rid, 504, exp_obj)
        if not call.reply.done():
            call.reply.set_result((504, exp_obj))

    def reject_revoked(self, revoked):
        """Drop only queued requests with *all* eligible lanes affirmatively revoked."""
        if not revoked:
            return 0
        failed = 0
        with self._lock:
            if self.closed:
                return 0
            for rid, (call, owner) in list(self._calls.items()):
                if call.native_lease is None and call.native_lanes.issubset(revoked):
                    self.scheduler.reject_queued(owner, rid)
                    self._calls.pop(rid, None)
                    self._note_unsent_terminal(call, "failed")
                    rev_obj = _error("route_revoked", "Authorized lanes were revoked.")
                    self._record_outcome(rid, 403, rev_obj)
                    if not call.reply.done():
                        call.reply.set_result((403, rev_obj))
                    failed += 1
        return failed

    def dispatch(self, call):
        with self._lock:
            if (
                self.closed
                or self._calls.get(call.native_rid, (None,))[0] is not call
                or not call.live()
            ):
                return False
            return self.scheduler.dispatch(call.native_lease,
                resumed=bool(getattr(call, "astra_child", {}).get("handle")))

    def sent(self, call):
        return self.scheduler.sent(call.native_lease, notified=getattr(call, "native_notified", False))

    def written(self, owner, rid, first_at=None, *, single=False):
        """Batch wire timings after flush. A telemetry failure cannot change a reply."""
        now = self.scheduler.clock()
        with self._lock:
            if not self.closed and rid:
                try:
                    self.scheduler.written(owner, rid, now if single else first_at, now)
                    self._delivery.notify_all()
                except (ScheduleError, OSError, sqlite3.Error):
                    return False
                return True
        return False

    def client_receipt(self, owner, rid):
        # A fast loopback reader can respond while the writer is still committing
        # its timestamp, particularly when an upstream ACK holds the runtime lock.
        arrived = self.scheduler.clock()
        until = time.monotonic() + 0.5
        with self._delivery:
            while not self.closed:
                try:
                    return self.scheduler.client_receipt(owner, rid, at=arrived)
                except ScheduleError as exc:
                    remaining = until - time.monotonic()
                    if exc.code != "result_not_written" or remaining <= 0:
                        raise
                    self._delivery.wait(remaining)
            raise ScheduleError("service_stopping", 503)

    def taken(self, call):
        return self.scheduler.taken(call.native_lease)

    def uncertain(self, call):
        return self.scheduler.uncertain(call.native_lease)

    def acknowledge(self, call):
        with self._lock:
            lease = call.native_lease
            if lease in self._storage_errors or not self.scheduler.acknowledge(lease):
                return False
            self._review_leases.discard(lease)
            return True

    def match(self, lane, gen, mid):
        return next(
            (
                t
                for t in self.held_leases()
                if (t.lane, t.generation, t.mid) == (lane, gen, mid)
            ),
            None,
        )

    def acknowledge_route(self, lane, gen, mid):
        with self._lock:
            lease = self.match(lane, gen, mid)
            if not lease or lease in self._storage_errors or not self.scheduler.acknowledge(lease):
                return False
            self._review_leases.discard(lease)
            return True

    def recover_terminal(self, lane, gen, mid, status):
        """Caller already verified authoritative, durable outcome; no payload delivery."""
        with self._lock:
            lease = self.match(lane, gen, mid)
            if lease is None or lease.id in self._calls or lease in self._storage_errors:
                return False
            if not self.scheduler.finish(lease, status):
                return False
            if self.on_terminal is not None:
                try:
                    self.on_terminal(lease, status)
                except Exception:
                    self._storage_errors.add(lease)
                    raise
            return True

    def status(self, owner, rid):
        return self.scheduler.status(owner, rid)

    def admission_detail(self, owner, rid):
        """Return safe metadata and sanitized outcome for an already-admitted job."""
        with self._lock:
            info = self.scheduler.admission_info(owner, rid)
            if info is None:
                return None
            outcome = self._outcomes.get(rid)
            block_reason, retry_count = self._retry_blocks.get(rid, (None, 0))
            return {
                **info,
                "outcome": dict(outcome) if outcome is not None else None,
                "retry_block": block_reason,
                "retry_count": retry_count,
            }

    def events(self, owner, rid, after=-1):
        return self.scheduler.events(owner, rid, after)

    def _cancel(self, owner, rid, disconnect, *, local=False, pickup_timeout=False):
        with self._lock:
            result = self.scheduler.cancel(owner, rid, disconnect=disconnect, local=local,
                                           pickup_timeout=pickup_timeout)
            current = self._calls.get(rid)
            if current and (
                result["stage"] == "cancelled" or result.get("cancel_requested")
            ):
                current[0].cancel_requested = True
            if result["stage"] == "cancelled":
                if self._parked.pop(rid, None):
                    self._note_unsent_terminal(rid, "cancelled")
                entry = self._calls.pop(rid, None)
                if entry:
                    self._note_unsent_terminal(entry[0], "cancelled")
                    if not entry[0].reply.done():
                        cancel_obj = _error(
                            "cancelled", "Request was cancelled before dispatch."
                        )
                        self._record_outcome(rid, 409, cancel_obj)
                        entry[0].reply.set_result((409, cancel_obj))
            return result

    def cancel(self, owner, rid):
        return self._cancel(owner, rid, False)

    def cancel_active(self, call, *, pickup_timeout=False):
        """Desktop gesture only; no request-provided ownership or ambiguous ID."""
        with self._lock:
            rid = getattr(call, "native_rid", None)
            current = self._calls.get(rid)
            if not current or current[0] is not call:
                return False
            if getattr(call, "execution_timed_out", False):
                mark = getattr(self.scheduler, "mark_execution_timeout", None)
                if callable(mark):
                    mark(call.native_lease)
            state = self._cancel(current[1], rid, False, local=True, pickup_timeout=pickup_timeout)
            return state["stage"] == "cancelled" or bool(state.get("cancel_requested"))

    def disconnect(self, owner, rid):
        # Only the foreground desktop agent owns this connection. Other
        # profiles (including durable background jobs) keep their semantics.
        with self._lock:
            entry = self._calls.get(rid)
            if (getattr(self, "desktop_priority", False) and entry
                    and not entry[0].native_background and hasattr(entry[0], "agent_turn")):
                return self._cancel(owner, rid, False, local=True)
            return self._cancel(owner, rid, True)

    def end_wait(self, owner, call, *, timeout=False):
        """Stop only this foreground waiter, atomically with reservation and finish.

        A reservation can renew the deadline between a network thread's last
        read and this lock. Never expire the new execution budget in that race.
        """
        with self._lock:
            rid = getattr(call, "native_rid", None)
            entry = self._calls.get(rid)
            if (self.closed or not entry or entry[0] is not call or entry[1] != owner
                    or call.native_background or call.reply.done()
                    or getattr(call, "native_wait_ended", False)):
                return False
            if timeout and time.monotonic() < call.deadline:
                return False
            call.native_wait_ended = True
            if not timeout:
                call._disconnected = True
                call.deadline = 0
            self.disconnect(owner, rid)
            return True

    def cancel_foreground(self, owner, call, rid):
        """A WebSocket can cancel only the matching turn on this connection."""
        with self._lock:
            entry = self._calls.get(rid)
            if (self.closed or not entry or entry[0] is not call or entry[1] != owner
                    or call.native_background):
                raise ScheduleError("not_found", 404)
            return self._cancel(owner, rid, False, local=True)

    def close(self):
        with self._lock:
            if self.closed:
                return
            self.closed = True
            self._delivery.notify_all()
            for rid, (call, owner) in self._calls.items():
                stage = self.scheduler.status(owner, rid)["stage"]
                if stage in IN_FLIGHT:
                    self.scheduler.uncertain(call.native_lease)
                if not call.reply.done():
                    stop_obj = _error(
                        "service_stopping",
                        "Service stopped; do not resend an uncertain dispatch.",
                    )
                    self._record_outcome(rid, 503, stop_obj)
                    call.reply.set_result((503, stop_obj))
            self._calls.clear()
            self.scheduler.close()
            self._instance.close()

    def next_cancels(self, current):
        """Caller supplies only matching receipts with a negotiated cancel capability."""
        with self._lock, self.scheduler.lock:
            if self.closed or not current:
                return []
            # A timer also drives this method when no cancellation has changed.
            key = (self.scheduler.db.total_changes, current)
            if self._cancel_check == key:
                return []
            recovered = self.recoveries
            eligible = {
                lane: route for lane, route in current.items()
                if lane not in recovered or (recovered[lane] not in self._storage_errors
                                              and self.recovery_status(recovered[lane]))
            }
            intents = self.scheduler.claim_cancels(eligible) if eligible else []
            self._cancel_check = (self.scheduler.db.total_changes, dict(current))
            return intents

    def confirm_cancel(self, lane, gen, mid, response_obj=None):
        """Exact authenticated worker acknowledgement, not the earlier HTTP request.

        A terminal resource is committed before the confirmed cancelled worker slot
        is released. If failure/success already won, don't replace that terminal.
        """
        with self._lock:
            lease = self.match(lane, gen, mid)
            if lease is None:
                return False
            entry = self._calls.get(lease.id)
            if entry:
                call = entry[0]
                if response_obj is None:
                    from ..responses_protocol import response

                    response_obj = response(call, "cancelled")
                if (
                    response_obj.get("status") != "cancelled"
                    or response_obj.get("id") != lease.id
                ):
                    raise ScheduleError("invalid_cancel_receipt", 502)
                if not self._finish(call, 200, response_obj):
                    return False
            elif not self.recover_terminal(lane, gen, mid, "cancelled"):
                # A known completed response still takes precedence.
                return False
            return self.scheduler.acknowledge(lease)

    def can_ack(self, call):
        """True only after a durable terminal outcome for this exact held wire lease."""
        with self._lock, self.scheduler.lock:
            if (self.closed or not getattr(call, "native_lease", None)
                    or call.native_lease in self._storage_errors):
                return False
            row = self.scheduler._lease_row(call.native_lease)
            return bool(row["held"] and row["stage"] in TERMINALS)
