"""Transport, pacing and desktop reply handling with no real credentials or requests."""

import http.client
import json
import time
import unittest
from unittest.mock import MagicMock, patch

from windowbridge.conversations import Channel
from windowbridge.workspace import History, QApplication, Turn, Window, poll_delay


def connection():
    conn = MagicMock()
    conn.host = "test.chatgpt.site"
    r = conn.getresponse.return_value.__enter__.return_value
    r.status = 200
    r.will_close = False
    r.length = 0
    r.isclosed.return_value = True
    r.read.return_value = b'{"lane":"A","stage":"idle"}'
    return conn


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch(
                "windowbridge.conversations.load_site",
                return_value=("test.chatgpt.site", "fixture", "fixture"),
            )
        )
        self.readable = self.enterContext(
            patch("windowbridge.conversations.select.select", return_value=([], [], []))
        )
        self.factory = self.enterContext(
            patch("windowbridge.conversations.http.client.HTTPSConnection")
        )
        self.first, self.second = connection(), connection()
        self.factory.side_effect = [self.first, self.second]
        self.channel = Channel("A")
        self.addCleanup(self.channel.close)
        self.channel.call("status", {})

    def test_reuses_after_complete_read(self):
        self.channel.call("send", {"text": "合成内容"})
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(self.first.request.call_count, 2)
        self.assertEqual(
            json.loads(self.first.request.call_args.args[2])["text"], "合成内容"
        )

    def test_stale_checked_before_send(self):
        self.readable.return_value = ([self.first.sock], [], [])
        self.channel.call("send", {})
        self.first.close.assert_called_once()
        self.assertEqual(self.first.request.call_count, 1)
        self.second.request.assert_called_once()

    def test_lost_status_reconnects(self):
        self.first.getresponse.side_effect = http.client.RemoteDisconnected()
        self.channel.call("status", {})
        self.first.close.assert_called_once()
        self.second.request.assert_called_once()

    def test_no_automatic_replay_on_send_failure(self):
        self.first.getresponse.side_effect = http.client.RemoteDisconnected()
        with self.assertRaises(http.client.RemoteDisconnected):
            self.channel.call("send", {})
        self.first.close.assert_called_once()
        self.assertIsNone(self.channel.idle)
        self.second.request.assert_not_called()

    def test_mismatched_lane_cannot_be_reused(self):
        r = self.first.getresponse.return_value.__enter__.return_value
        r.read.return_value = b'{"lane":"B"}'
        with self.assertRaises(ValueError):
            self.channel.call("status", {})
        self.first.close.assert_called_once()

    def test_partial_read_cannot_be_reused(self):
        self.first.getresponse.return_value.__enter__.return_value.length = 12
        with self.assertRaises(ValueError):
            self.channel.call("status", {})
        self.first.close.assert_called_once()


class ReplyTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.h = History(":memory:")
        self.addCleanup(self.h.db.close)
        self.w = Window(self.h, True)
        self.addCleanup(self.w.close)
        self.w.set_pool("AB")
        self.state = {
            "stage": "idle",
            "sessionBound": True,
            "generation": "g",
            "passes": 2,
            "expires": time.time() * 1000 + 60000,
        }
        for lane in "AB":
            self.w.apply_state(lane, dict(self.state))
        self.w.select("A")

    def test_timing_and_backoff(self):
        turn = Turn("m", "A", 10)
        for stage, at in [
            ("received", 12),
            ("taken", 14),
            ("taken", 15),
            ("answered", 20),
            ("answered", 22),
        ]:
            turn.observe(stage, at)
        self.assertEqual(turn.elapsed(25), 10)
        self.assertIn("取件前 4 秒", turn.summary(25))
        self.assertIn("取件后 6 秒", turn.summary(25))
        self.assertLess(poll_delay("received", 1), 1)
        self.assertLess(poll_delay("taken", 59), poll_delay("taken", 61))
        self.assertGreaterEqual(poll_delay("unknown", 700), 4)
        self.assertEqual(poll_delay("idle", 1), 25)

    def test_pending_status_and_stale_results(self):
        w = self.w
        w.turns["A"] = Turn("m", "A", time.monotonic() - 65)
        w.tickets["A"] = "latest"
        w.busy["A"] = "send"
        w.on_result("A", "old", self.state)
        self.assertEqual(w.busy["A"], "send")
        with patch.object(w, "task") as task:
            w.on_result("A", "latest", {"stage": "received", "mid": "m"})
            self.assertEqual(task.call_args.args[:2], ("A", "poll"))
        self.assertIn("等待取件", w.status.text())
        self.assertIn("一分钟", w.note.text())
        self.assertFalse(w.available("A"))
        self.assertTrue(w.available("B"))
        w.new()
        self.assertIn("通过 B", w.note.text())
        w.states["B"]["passes"] = 0
        w.update_controls()
        self.assertIn("另一条消息", w.note.text())

    def test_queued_reply_visible_before_ack(self):
        w = self.w
        w.turns["A"] = Turn("m", "A", time.monotonic() - 5)
        w.apply_state("A", dict(self.state, stage="taken", mid="m", kind="send"))
        w.update_controls()
        self.assertIn("已取件", w.status.text())
        answer = dict(
            self.state,
            stage="answered",
            mid="m",
            seen=False,
            answer="synthetic",
            kind="send",
        )
        with patch.object(w, "task") as task:
            w.tickets["A"] = 1
            w.busy["A"] = "poll"
            w.completed.emit("A", 1, answer)
            self.app.processEvents()
            self.assertEqual(task.call_args.args[:2], ("A", "ack"))
            self.assertEqual(list(self.h.items("A", "g")), [("Dot A", "synthetic")])
            self.assertFalse(w.available("A"))
            w.tickets["A"] = 2
            w.busy["A"] = "ack"
            w.on_result("A", 2, dict(answer, seen=True, answer=None))
            self.assertTrue(w.available("A"))
            self.assertIn("本轮用时", w.status.text())
            self.assertEqual(task.call_count, 1)

    def test_waiting_does_not_reload_all_child_records(self):
        with patch.object(self.w.store, "all") as read:
            self.w.apply_state(
                "A", dict(self.state, stage="received", mid="m", seen=False)
            )
            self.w.apply_state(
                "A", dict(self.state, stage="taken", mid="m", seen=False)
            )
            read.assert_not_called()

    def test_ack_fast_path_skips_followup_poll_and_legacy_falls_back(self):
        w = self.w
        full_ack = dict(self.state, lane="A", stage="answered", mid="m1", seen=True, ok=True)
        with patch("windowbridge.workspace.request") as req:
            emitted = []
            w.completed.connect(lambda l, t, r: emitted.append((l, r)))
            w.task("A", "ack", lambda: full_ack)
            deadline = time.monotonic() + 2
            while not emitted and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.005)
            req.assert_not_called()
            self.assertEqual(emitted[-1][1]["seen"], True)

        # Legacy Worker returning only {ok: true} still triggers authoritative status read.
        emitted.clear()
        with patch("windowbridge.workspace.request", return_value=full_ack) as req:
            w.task("A", "ack", lambda: {"ok": True})
            deadline = time.monotonic() + 2
            while not emitted and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.005)
            req.assert_called_once_with("A")
            self.assertEqual(emitted[-1][1]["seen"], True)

    def test_desktop_polling_tightens_taken_and_keeps_idle_warm(self):
        from types import SimpleNamespace

        w = self.w
        owned = {"A": object()}
        w.native_api = SimpleNamespace(
            pending=SimpleNamespace(desktop_priority=True),
            owned=owned,
            state=lambda lane, s: True,
            is_held=lambda lane: lane in owned,
        )
        t0 = time.monotonic()
        w.tickets["A"] = "t1"
        w.busy["A"] = "poll"
        w.on_result("A", "t1", dict(self.state, stage="taken", mid="m1", seen=False))
        self.assertLessEqual(w.next["A"] - t0, 0.20)

        t1 = time.monotonic()
        w.tickets["A"] = "t2"
        w.busy["A"] = "poll"
        w.on_result("A", "t2", dict(self.state, stage="received", mid="m1", seen=False))
        self.assertGreaterEqual(w.next["A"] - t1, 0.20)
        self.assertLessEqual(w.next["A"] - t1, 0.35)

        w.native_api.owned.clear()
        t2 = time.monotonic()
        w.tickets["A"] = "t3"
        w.busy["A"] = "poll"
        w.on_result("A", "t3", dict(self.state, stage="idle", seen=True))
        self.assertGreaterEqual(w.next["A"] - t2, 17.5)
        self.assertLessEqual(w.next["A"] - t2, 18.5)

    def test_single_pickup_speed_ranking_and_continuation_affinity(self):
        import hashlib

        from windowbridge.api.agent_history import CallJournal
        from windowbridge.api.agent_turn import AgentConfig, prepare_agent
        from windowbridge.api.runtime import NativeRuntime
        from windowbridge.api.workspace_controller import NativeController

        now = [1000.0]
        rt = NativeRuntime(lanes=("A", "E"), clock=lambda: now[0])
        self.addCleanup(rt.close)
        rt.desktop_priority = True
        live = {"A": "genA", "E": "genE"}
        digest = hashlib.sha256(b"speed-affinity").hexdigest()

        # Lane A completes once fast (10s); Lane E completes once slower (24s).
        for lane, pickup_s in (("A", 10.0), ("E", 24.0)):
            rt.scheduler.submit("u", "responses", digest, lanes=(lane,))
            lease = rt.scheduler.reserve(live)
            rt.scheduler.dispatch(lease)
            rt.scheduler.sent(lease)
            now[0] += pickup_s
            rt.scheduler.taken(lease)
            rt.scheduler.finish(lease, "completed")
            rt.scheduler.acknowledge(lease)

        # Even with 1 pickup on E, fast A MUST beat slower E on single turns.
        rt.scheduler.submit("u", "responses", digest, lanes=("A", "E"))
        picked = rt.scheduler.reserve(live, prefer_success=True)
        self.assertEqual(picked.lane, "A")
        rt.scheduler.dispatch(picked)
        rt.scheduler.finish(picked, "completed")
        rt.scheduler.acknowledge(picked)

        # Continuation affinity: follow-up turn prefers warm lane and waits briefly during ack.
        w = self.w
        w.lanes = "AE"
        for lane in ("A", "E"):
            w.apply_state(lane, dict(self.state, lane=lane, generation="gen" + lane))
        ctl = NativeController(w, rt, ("A", "E"), auto_approve=True)
        w.native_api = ctl
        cfg = AgentConfig(frozenset({"exec"}))
        journal = CallJournal()
        c1 = prepare_agent(
            {
                "model": "gpt-6.2-astra",
                "store": False,
                "prompt_cache_key": "sess-aff",
                "input": [{"role": "user", "content": "hi"}],
            },
            cfg, journal, "u", candidates=(("A", "genA"), ("E", "genE")), desktop=True,
        )
        c1.agent_turn = (c1.agent_turn[0] + ("E", "genE"), c1.agent_turn[1], c1.agent_turn[2])
        c1.verified_child_handle = "handle-on-e"
        ctl.continuations.remember(c1, [], time.time(), assistant_text="hello back")

        c2 = prepare_agent(
            {
                "model": "gpt-6.2-astra",
                "store": False,
                "prompt_cache_key": "sess-aff",
                "input": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello back"},
                    {"role": "user", "content": "follow up"},
                ],
            },
            cfg, journal, "u", candidates=(("A", "genA"), ("E", "genE")), desktop=True,
        )
        rt.admit(c2, owner="u", operation="responses", digest=digest, lanes=("A", "E"))

        # While E is finishing ack, c2 defers rather than cold-starting on A.
        w.busy["E"] = "ack"
        with patch.object(ctl, "_drive") as drive:
            ctl.pump()
            drive.assert_not_called()

        # Once E finishes ack, c2 picks E (warm continuation) even though A is faster!
        w.busy.pop("E", None)
        with patch.object(ctl, "_drive") as drive:
            ctl.pump()
            drive.assert_called_once()
            self.assertEqual(drive.call_args.args[1], "E")

    def test_desktop_pacing_uses_execution_age_and_only_new_fragments_reset(self):
        from types import SimpleNamespace

        w = self.w
        call = SimpleNamespace(native_reserved_at=1000, native_admitted_at=100)
        w.native_api = SimpleNamespace(
            pending=SimpleNamespace(desktop_priority=True), owned={"A": call},
            is_held=lambda lane: True, state=lambda lane, state: True,
        )

        def delay(age, stage="taken", **extra):
            now = 1000 + age
            w.busy["A"], w.tickets["A"] = "poll", age
            with patch("windowbridge.workspace.time.monotonic", return_value=now):
                w.on_result("A", age, dict(self.state, stage=stage, mid="native", **extra))
            self.assertNotIn("A", w.turns)
            return round(w.next["A"] - now, 2)

        for age, received, taken in (
            (0, 0.25, 0.12), (5, 0.5, 0.25), (15, 1, 0.5),
            (30, 2, 1), (60, 4, 2), (120, 4, 4), (290, 4, 4),
        ):
            self.assertEqual(delay(age, "received"), received)
            self.assertEqual(delay(age), taken)
        self.assertEqual(delay(291, replyPartial=True, replyPartCount=1), 0.12)
        self.assertEqual(delay(310, replyPartial=True, replyPartCount=1), 0.5)
        self.assertEqual(delay(311, replyPartial=True, replyPartCount=2), 0.12)
        self.assertEqual(delay(400, replyPartial=True, replyPartCount=1), 2)
        self.assertEqual(delay(401, replyPartial=True, replyPartCount=99), 2)
        w.native_api.owned.clear()
        self.assertEqual(delay(402, "idle"), 18)
        self.assertEqual(delay(420, "idle"), 35)

    def test_idle_timers_slow_down_and_admission_wakes_dispatch_immediately(self):
        from PySide6.QtCore import QTimer

        from windowbridge.api.runtime import NativeRuntime
        from windowbridge.api.workspace_controller import NativeController
        from windowbridge.responses_api import Call

        rt = NativeRuntime()
        self.addCleanup(rt.close)
        rt.desktop_priority = True
        w = self.w
        w.native_timer = QTimer(w)
        w.native_api = NativeController(w, rt, ("A",), auto_approve=True)
        w.native_wake.connect(w.pump_api)
        rt.wake = w.native_wake.emit
        w.pump_api()
        self.assertEqual((w.native_timer.interval(), w.timer.interval()), (500, 500))
        with patch.object(w.native_api, "_drive") as drive:
            call = Call("wake")
            rt.admit(call, owner="u", operation="responses", digest="a" * 64)
            drive.assert_called_once_with(call, "A")
            self.assertEqual((w.native_timer.interval(), w.timer.interval()), (40, 50))
        call.finish(409, {})
        w.pump_api()
        self.assertEqual((w.native_timer.interval(), w.timer.interval()), (500, 500))

    def test_blocked_or_deferred_queue_skips_scheduler_transactions(self):
        from windowbridge.api.runtime import NativeRuntime
        from windowbridge.responses_api import Call

        rt = NativeRuntime(lanes=("A", "B"))
        self.addCleanup(rt.close)
        call = Call("only A")
        rid, _ = rt.admit(call, owner="u", operation="responses", digest="a" * 64, lanes=("A",))
        statements = []
        rt.scheduler.db.set_trace_callback(statements.append)
        for _ in range(50):
            self.assertIsNone(rt.get_for({"B": "g"}))
            self.assertIsNone(rt.get_for({"A": "g"}, extra_deferred={rid}))
        self.assertEqual(statements, [])
        self.assertEqual(rt.get_for({"A": "g"}), (call, "A"))

    def test_idle_pump_and_repeated_taken_do_not_open_journal_transactions(self):
        from windowbridge.api.runtime import NativeRuntime
        from windowbridge.api.workspace_controller import NativeController
        from windowbridge.responses_api import Call

        rt = NativeRuntime()
        self.addCleanup(rt.close)
        rt.desktop_priority = True
        w = self.w
        api = w.native_api = NativeController(w, rt, ("A",), auto_approve=True)
        statements = []
        rt.scheduler.db.set_trace_callback(statements.append)
        for _ in range(50):
            api.pump()
            w.update_controls()
        self.assertEqual(statements, [])
        call = Call("fixture")
        rt.admit(call, owner="u", operation="responses", digest="c" * 64)
        rt.get_for({"A": "g"})
        rt.dispatch(call)
        rt.sent(call)
        call.route = ("A", "g", call.native_lease.mid)
        api.owned["A"] = call
        state = dict(self.state, stage="taken", mid=call.route[2], cancelVersion=1)
        w.apply_state("A", state)
        api.pump()
        statements.clear()
        for _ in range(50):
            w.apply_state("A", state)
            api.pump()
        self.assertEqual(statements, [])
        self.assertTrue(api.cancel_active("A"))
        with patch.object(w, "task") as task:
            api.pump()
            api.pump()
            task.assert_called_once()
            self.assertEqual(task.call_args.args[:2], ("A", "cancel"))
