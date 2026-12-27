"""Offline transport-fault fixtures, including pre-outbox journal migration."""

import hashlib
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from windowbridge.api.runtime import NativeRuntime
from windowbridge.api.scheduler import ScheduleError, Scheduler

D = hashlib.sha256(b"fixture").hexdigest()


class SyntheticCall:
    def __init__(self):
        self.id = uuid4().hex
        self.reply = Future()
        self.expired = False

    def live(self):
        return not self.expired and not self.reply.done()


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.s = Scheduler()
        self.addCleanup(self.s.close)

    def add(self, owner="one", key=None, lanes=("A", "B"), **kwargs):
        return self.s.submit(owner, "responses", D, lanes=lanes, key=key, **kwargs)[0]

    def test_pre_restart_lease_cannot_close_a_parked_job(self):
        from windowbridge.api.outbox import Outbox, digest

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "restart.sqlite"
            scheduler = Scheduler(path)
            body = {"input": "pending"}
            box = Outbox(body, "policy", {}, "context", scheduler.clock() + 300)
            rid, _ = scheduler.submit("owner", "responses", digest(body), lanes="A",
                                      key="pending", outbox=box)
            old = scheduler.reserve({"A": "generation"})
            scheduler.close()
            rt = NativeRuntime(path)
            try:
                self.assertEqual(rt.status("owner", rid)["stage"], "queued")
                self.assertFalse(rt.scheduler.finish(old, "failed"))
                self.assertFalse(rt.scheduler.mark_execution_timeout(old))
                self.assertEqual(rt.scheduler.queued_payload("owner", rid).data.body, body)
                self.assertEqual(rt.scheduler.reserve({"A": "generation"}), old)
                self.assertTrue(rt.scheduler.dispatch(old))
                self.assertTrue(rt.scheduler.finish(old))
            finally:
                rt.close()

    def test_priority_aging_fifo_and_keyed_retries(self):
        now = [1000.0]
        self.s.clock = lambda: now[0]
        low = self.add(priority=0, key="same")
        self.assertEqual(self.add(priority=2, key="same"), low)

        def take(expected):
            lease = self.s.reserve({"A": "gen"})
            self.assertEqual(lease.id, expected)
            self.assertTrue(self.s.dispatch(lease))
            self.assertTrue(self.s.finish(lease))
            self.assertTrue(self.s.acknowledge(lease))

        now[0] += 29.99
        take(self.add(priority=1))
        now[0] = 1030.0
        normal = self.add(priority=1)
        take(self.add(priority=2))
        now[0] = 1060.0
        high = self.add(priority=2)
        take(low)
        take(normal)
        take(high)
        for rid, aged in ((low, 1), (normal, 1), (high, 0)):
            self.assertEqual(sum(e["type"] == "aged" for e in self.s.events("one", rid)), aged)

    def test_priority_cannot_bypass_lane_capacity_or_scope(self):
        for invalid in (-1, 3, 1.0, True, "high", None):
            with self.assertRaisesRegex(ScheduleError, "invalid_priority"):
                self.add(priority=invalid)
        high = self.add(lanes="A", priority=2)
        low = self.add(lanes="B", priority=0)
        self.assertEqual(self.s.reserve({"B": "g"}).id, low)
        self.assertIsNone(self.s.reserve({"B": "g"}))
        self.assertEqual(self.s.reserve({"A": "g"}).id, high)
        self.add(lanes="A", priority=2)
        self.assertIsNone(self.s.reserve({"A": "g", "B": "g"}))

    def test_v1_upgrade_preserves_held_intent_and_key_then_reopens(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v1.db"
            old = Scheduler(path)
            rid, _ = old.submit("one", "responses", D, lanes="A", key="original")
            lease = old.reserve({"A": "gen"})
            old.dispatch(lease)
            old.db.executescript("""
                DROP TABLE api4_queue;
                DROP INDEX api4_dispatch;
                DROP INDEX api4_expiry;
                DROP INDEX api4_owner_dispatch;
                ALTER TABLE api4_jobs DROP COLUMN priority;
                PRAGMA user_version=1;
            """)
            old.close()
            for _ in range(2):
                rt = NativeRuntime(path)
                try:
                    self.assertEqual(rt.scheduler.db.execute("PRAGMA user_version").fetchone()[0], 2)
                    self.assertEqual(rt.recoveries, {"A": lease})
                    self.assertEqual(rt.status("one", rid)["stage"], "uncertain")
                    self.assertEqual(rt.scheduler.submit("one", "responses", D, lanes="A", key="original"),
                                     (rid, False))
                    self.assertIsNone(rt.get_for({"A": "gen"}))
                finally:
                    rt.close()

    def test_idle_maintenance_and_pressure_preserve_held_and_keyed_jobs(self):
        now = [100.0]
        sched = Scheduler(clock=lambda: now[0], max_records=4, ttl=30)
        self.addCleanup(sched.close)

        def submit(lane, key=None):
            rid, _ = sched.submit("me", "responses", D, lanes=lane, key=key)
            lease = sched.reserve({lane: "g"})
            self.assertEqual(lease.id, rid)
            sched.dispatch(lease)
            sched.finish(lease)
            if lane == "A":
                sched.acknowledge(lease)
            return lease

        held = submit("B")
        stable = submit("A", "keep")
        for _ in range(16):
            submit("A")
        self.assertEqual(sched.submit("me", "responses", D, lanes="A", key="keep"), (stable.id, False))
        now[0] += 35
        self.assertEqual(sched.maintain(), 3)
        self.assertEqual(sched.maintain(), 0)
        self.assertEqual(sched.outstanding(), [held])
        self.assertEqual(sched.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_budget_counts_reserved_and_pending_ack_but_not_archived_jobs(self):
        s = Scheduler(per_owner=2, max_queue=3, max_bytes=100)
        self.addCleanup(s.close)
        owner = "user"
        def add(size, who=owner):
            return s.submit(who, "responses", D, size=size, lanes=("A", "B"))[0]
        add(40)
        a = s.reserve({"A": "g"})
        add(30)
        with self.assertRaisesRegex(ScheduleError, "queue_full"):
            add(1)
        s.dispatch(a)
        s.finish(a)
        with self.assertRaisesRegex(ScheduleError, "queue_full"):
            add(31, "other")
        add(30, "other")
        with self.assertRaisesRegex(ScheduleError, "queue_full"):
            add(0, "third")
        self.assertTrue(s.acknowledge(a))
        add(40)

    def test_lane_fairness_uses_history_older_than_recent_prefix(self):
        for lane in ["B", "A"] + ["C"] * 65:
            self.add(lanes=lane)
            lease = self.s.reserve({lane: "g"})
            self.s.dispatch(lease)
            self.s.finish(lease)
            self.s.acknowledge(lease)
        self.add(lanes=("A", "B", "C"))
        self.assertEqual(self.s.reserve({"A": "g", "B": "g", "C": "g"}).lane, "B")

    def test_desktop_prefers_successful_binding_but_uses_other_idle_lanes(self):
        self.add()
        first = self.s.reserve({"B": "vB"})
        self.assertTrue(self.s.dispatch(first))
        self.assertTrue(self.s.finish(first))
        self.assertTrue(self.s.acknowledge(first))
        live = {"A": "vA", "B": "vB"}
        for expected in ("B", "A"):
            self.add()
            self.assertEqual(self.s.reserve(live, prefer_success=True).lane, expected)

    def test_recent_pickup_timing_and_generation_scoped_backoff(self):
        now = [1000.0]
        self.s.clock = lambda: now[0]
        live = {"A": "genA", "B": "genB"}
        for lane, seconds in (("B", 10), ("A", 31), ("A", 32), ("B", 12)):
            self.add(lanes=(lane,))
            lease = self.s.reserve(live)
            self.s.dispatch(lease, resumed=True)
            self.s.sent(lease)
            now[0] += seconds
            self.s.taken(lease)
            self.s.finish(lease)
            self.s.acknowledge(lease)
        self.assertIn("P95 32.00", self.s.timing_summary())
        self.assertIn("4/4", self.s.timing_summary())
        self.add()
        lease = self.s.reserve(live, prefer_success=True)
        self.assertEqual(lease.lane, "B")
        self.s.dispatch(lease)
        self.s.sent(lease)
        now[0] += 75
        self.s.cancel("one", lease.id, local=True)
        self.s.finish(lease, "cancelled")
        self.s.acknowledge(lease)
        self.assertEqual(self.s.lane_health(live)[1], {"B"})
        self.assertFalse(self.s.lane_health({"B":"new"})[1])
        self.add()
        self.assertEqual(self.s.reserve(live, prefer_success=True).lane, "A")
        now[0] += 901
        self.assertFalse(self.s.lane_health(live)[1])

    def test_two_lanes_fifo_round_robin(self):
        ids = [self.add("one") for _ in range(3)] + [self.add("two") for _ in range(2)]
        live = {"A": "vA", "B": "vB"}
        a = self.s.reserve(live)
        b = self.s.reserve(live)
        self.assertEqual((a.id, b.id), (ids[0], ids[3]))
        self.assertNotEqual(a.lane, b.lane)
        self.assertIsNone(self.s.reserve(live))
        for lease in (a, b):
            self.assertTrue(self.s.dispatch(lease))
            self.assertTrue(self.s.finish(lease))
        self.assertIsNone(self.s.reserve(live))
        self.assertTrue(self.s.acknowledge(b))
        c = self.s.reserve(live)
        self.assertEqual(c.id, ids[1])
        self.assertEqual(c.lane, b.lane)

    def test_scoped_admission_budget_and_dedup(self):
        rid = self.add(key="s")
        self.assertEqual(rid, self.add(key="s"))
        for owner in ["other", "third"]:
            self.assertNotEqual(rid, self.add(owner, key="s"))
        with self.assertRaisesRegex(ScheduleError, "idempotency_conflict"):
            self.s.submit("one", "responses", "f" * 64, lanes=("A", "B"), key="s")
        self.assertNotEqual(self.add(), self.add())
        for _ in range(5):
            self.add()
        with self.assertRaisesRegex(ScheduleError, "queue_full"):
            self.add()
        self.assertEqual(rid, self.add(key="s"))
        with self.assertRaisesRegex(ScheduleError, "request_too_large"):
            self.add(size=40_000_000)
        with self.assertRaisesRegex(ScheduleError, "not_found"):
            self.s.status("other", rid)
        with self.assertRaisesRegex(ScheduleError, "not_found"):
            self.s.events("other", rid)
        with self.assertRaisesRegex(ScheduleError, "not_found"):
            self.s.cancel("other", rid)

    def test_same_lane_ten_in_order_and_external_busy(self):
        # One unavailable lane has no remaining dispatch path; Qt excludes it.
        for index in range(10):
            self.add("a" if index % 2 else "b", lanes=("A",))
        self.assertIsNone(self.s.reserve({"B": "unrelated"}))
        seen = set()
        for _ in range(10):
            a = self.s.reserve({"A": "v"})
            self.assertIsNotNone(a)
            self.assertNotIn(a.id, seen)
            seen.add(a.id)
            self.assertIsNone(self.s.reserve({"A": "v"}))
            self.s.dispatch(a)
            self.s.sent(a)
            self.s.taken(a)
            self.s.finish(a)
            self.s.acknowledge(a)
        self.assertIsNone(self.s.reserve({"A": "v"}))

    def test_generation_mid_must_match_and_single_terminal(self):
        rid = self.add(background=True)
        lease = self.s.reserve({"A": "v1"})
        for wrong in (replace(lease, generation="v2"), replace(lease, mid="wrong")):
            with self.assertRaisesRegex(ScheduleError, "stale_lease"):
                self.s.dispatch(wrong)
        self.assertTrue(self.s.dispatch(lease))
        self.assertFalse(self.s.dispatch(lease))
        self.assertTrue(self.s.uncertain(lease))
        self.assertFalse(self.s.dispatch(lease))
        self.assertTrue(self.s.taken(lease))
        self.assertTrue(self.s.cancel("one", rid)["cancel_requested"])
        self.assertTrue(self.s.cancel("one", rid)["cancel_requested"])
        self.assertEqual(self.s.status("one", rid)["status"], "in_progress")
        self.assertTrue(self.s.finish(lease))
        self.assertFalse(self.s.finish(lease, "cancelled"))
        self.assertEqual(self.s.status("one", rid)["status"], "completed")
        self.assertTrue(self.s.acknowledge(lease))
        self.assertFalse(self.s.acknowledge(lease))
        events = self.s.events("one", rid)
        self.assertEqual([e["seq"] for e in events], list(range(len(events))))
        self.assertEqual(self.s.events("one", rid, 3), events[4:])
        self.assertEqual(sum(e["type"] == "cancel_requested" for e in events), 1)
        self.assertEqual(sum(e["type"] == "completed" for e in events), 1)

    def test_cancel_disconnect_timing(self):
        before = self.add(background=True)
        self.assertEqual(
            self.s.cancel("one", before, disconnect=True)["status"], "queued"
        )
        self.assertEqual(self.s.cancel("one", before)["status"], "cancelled")
        self.assertEqual(self.s.cancel("one", before)["status"], "cancelled")
        sync = self.add(lanes=("A",))
        lease = self.s.reserve({"A": "v"})
        with self.assertRaisesRegex(ScheduleError, "not_background"):
            self.s.cancel("one", sync)
        self.s.cancel("one", sync, disconnect=True)
        self.assertFalse(self.s.dispatch(lease))
        self.assertFalse(self.s.status("one", sync)["held"])
        sync = self.add()
        lease = self.s.reserve({"A": "v"})
        self.s.dispatch(lease)
        self.assertFalse(
            self.s.cancel("one", sync, disconnect=True)["cancel_requested"]
        )
        self.assertTrue(self.s.status("one", sync)["held"])

    def test_racing_admissions_and_terminalization(self):
        def admit(_):
            return self.s.submit(
                "x", "responses", D, key="repeat", lanes=["A"], background=True
            )

        with ThreadPoolExecutor(max_workers=8) as ex:
            requests = list(ex.map(admit, range(64)))
            self.assertEqual(len({r[0] for r in requests}), 1)
            self.assertEqual(sum(r[1] for r in requests), 1)
            lease = self.s.reserve({"A": "v"})
            self.assertEqual(
                sum(ex.map(lambda _: self.s.dispatch(lease), range(64))), 1
            )
            gate = threading.Barrier(2)

            def race(status):
                gate.wait()
                return self.s.finish(lease, status)

            self.assertEqual(sum(ex.map(race, ["completed", "cancelled"])), 1)

    def test_abandon_before_publish_and_ack_loss_after_publish(self):
        for checkpoint in (
            "queued",
            "reserved",
            "intent",
            "uncertain",
            "sent",
            "taken",
            "committed",
            "acked",
        ):
            with (
                self.subTest(checkpoint=checkpoint),
                tempfile.TemporaryDirectory() as td,
            ):
                p = Path(td) / "journal.sqlite"
                rt = NativeRuntime(p)
                before = SyntheticCall()
                rid, _ = rt.admit(
                    before,
                    owner="secret-owner-4488",
                    operation="responses",
                    digest=D,
                    key="private-key-882277",
                    lanes=("A",),
                    background=True,
                )
                if checkpoint != "queued":
                    _, _ = rt.get_for({"A": "v"})
                    lease = before.native_lease
                    if checkpoint != "reserved":
                        self.assertTrue(rt.dispatch(before))
                    if checkpoint in (
                        "uncertain",
                        "sent",
                        "taken",
                        "committed",
                        "acked",
                    ):
                        rt.uncertain(before)
                    if checkpoint in ("sent", "taken", "committed", "acked"):
                        rt.sent(before)
                    if checkpoint in ("taken", "committed", "acked"):
                        rt.taken(before)
                    if checkpoint in ("committed", "acked"):
                        before.finish(
                            200,
                            {
                                "status": "completed",
                                "sentinel": "result-never-in-scheduler-8822",
                            },
                        )
                    if checkpoint == "acked":
                        rt.acknowledge(before)
                rt.close()
                rt = NativeRuntime(p)
                try:
                    other = SyntheticCall()
                    self.assertEqual(
                        rt.admit(
                            other,
                            owner="secret-owner-4488",
                            operation="responses",
                            digest=D,
                            key="private-key-882277",
                            lanes=("A",),
                            background=True,
                        ),
                        (rid, False),
                    )
                    self.assertIsNone(rt.get_for({"A": "v"}))
                    st = rt.status("secret-owner-4488", rid)
                    self.assertEqual(
                        st["held"], checkpoint not in ("queued", "reserved", "acked")
                    )
                    if st["held"]:
                        self.assertFalse(
                            rt.acknowledge_route("A", "different", lease.mid)
                        )
                        if checkpoint != "committed":
                            self.assertFalse(rt.acknowledge_route("A", "v", lease.mid))
                            self.assertTrue(
                                rt.recover_terminal("A", "v", lease.mid, "completed")
                            )
                        self.assertTrue(rt.acknowledge_route("A", "v", lease.mid))
                finally:
                    rt.close()
                raw = p.read_bytes()
                for secret in (
                    b"secret-owner-4488",
                    b"private-key-882277",
                    b"result-never-in-scheduler-8822",
                ):
                    self.assertNotIn(secret, raw)

    def test_one_thousand_interrupted_keyed_requests_zero_duplicate_dispatches(self):
        # Rotate pre-dispatch, ambiguous network write, remote receipt, committed
        # result, lost ACK and post-ACK retries. The write observer lives outside
        # the journal so we count simulated wire sends, not HTTP success statuses.
        sends = set()
        duplicates = 0
        for i in range(1000):
            key = f"attempt-{i}"
            rid = self.add(key=key, lanes=("A",), background=True)
            lease = self.s.reserve({"A": "v"})
            if i % 6 != 0:
                self.assertTrue(self.s.dispatch(lease))
                if lease.mid in sends:
                    duplicates += 1
                sends.add(lease.mid)
                if i % 6 == 1:
                    self.s.uncertain(lease)
                else:
                    self.s.sent(lease)
                if i % 6 >= 3:
                    self.s.taken(lease)
                if i % 6 >= 4:
                    self.s.finish(lease)
                if i % 6 == 5:
                    self.s.acknowledge(lease)
            self.assertEqual(self.add(key=key, lanes=("A",), background=True), rid)
            self.assertIsNone(self.s.reserve({"A": "v"}))
            if i % 6 == 0:
                self.s.cancel("one", rid)
            else:
                self.s.finish(lease)
                self.s.acknowledge(lease)
        self.assertEqual(duplicates, 0)
        self.assertEqual(len(sends), 833)

    def test_runtime_boundaries_and_persistence_before_ack(self):
        order = []
        rt = NativeRuntime(
            lanes=("A", "B"), on_finish=lambda *args: order.append("save") or args[1:]
        )
        self.addCleanup(rt.close)
        c = SyntheticCall()
        rid, _ = rt.admit(
            c, owner="user", operation="responses", digest=D, lanes=("A",)
        )
        with self.assertRaisesRegex(ScheduleError, "lane_not_enabled"):
            rt.admit(
                SyntheticCall(),
                owner="user",
                operation="responses",
                digest=D,
                lanes=("Z",),
            )
        self.assertIsNone(rt.get_for({"C": "v"}))
        self.assertEqual(rt.get_for({"A": "v"}), (c, "A"))
        self.assertTrue(rt.dispatch(c))
        c.reply.add_done_callback(
            lambda _: order.append(rt.status("user", rid)["stage"])
        )
        self.assertTrue(c.finish(200, {"status": "completed"}))
        self.assertEqual(order, ["save", "completed"])
        self.assertTrue(rt.status("user", rid)["held"])
        self.assertTrue(rt.acknowledge(c))

    def test_revocation_only_rejects_when_all_candidates_gone(self):
        rt = NativeRuntime(lanes=("A", "B"))
        self.addCleanup(rt.close)
        c, d = SyntheticCall(), SyntheticCall()
        rt.admit(c, owner="x", operation="responses", digest=D, lanes=("A",))
        rt.admit(d, owner="x", operation="responses", digest=D, lanes=("A", "B"))
        self.assertEqual(rt.reject_revoked(set()), 0)
        self.assertEqual(rt.reject_revoked({"A"}), 1)
        self.assertEqual(c.reply.result()[0], 403)
        self.assertFalse(d.reply.done())
        self.assertEqual(rt.get_for({"B": "valid"}), (d, "B"))
        self.assertTrue(rt.dispatch(d))

    def test_wrong_database_not_modified_and_flapping_journal_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "user.sqlite"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE user_data(note TEXT)")
            db.execute("INSERT INTO user_data VALUES('preserve')")
            db.commit()
            db.close()
            original = path.read_bytes()
            with self.assertRaisesRegex(ScheduleError, "not_scheduler_database"):
                NativeRuntime(path)
            self.assertEqual(path.read_bytes(), original)
        rid = self.add()
        lease = self.s.reserve({"A": "v"})
        self.s.dispatch(lease)
        for _ in range(100):
            self.s.uncertain(lease)
            self.s.sent(lease)
        self.assertLess(len(self.s.events("one", rid)), 8)
        self.assertFalse(self.s.dispatch(lease))

    def test_exclusive_journal_and_storage_failure_never_ack(self):
        def no_disk(*_):
            raise OSError("fixture")

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "s.sqlite"
            rt = NativeRuntime(path, on_finish=no_disk)
            try:
                with self.assertRaisesRegex(ScheduleError, "scheduler_in_use"):
                    NativeRuntime(path)
                c = SyntheticCall()
                rid, _ = rt.admit(c, owner="x", operation="responses", digest=D)
                rt.get_for({"A": "gen"})
                rt.dispatch(c)
                self.assertFalse(c.finish(200, {"status": "completed"}))
                self.assertEqual(c.reply.result()[0], 503)
                self.assertEqual(rt.status("x", rid)["stage"], "uncertain")
                self.assertFalse(rt.acknowledge(c))
                self.assertFalse(rt.dispatch(c))
            finally:
                rt.close()


if __name__ == "__main__":
    unittest.main()
