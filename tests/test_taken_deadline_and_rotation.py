"""Unit tests for taken-stage deadline cancel, W1-W4/W6 review fixes, and 4 MiB agent-meta.log rotation."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from windowbridge.api import http as http_mod
from windowbridge.api.runtime import NativeRuntime, sanitize_error_message
from windowbridge.api.scheduler import ScheduleError, Scheduler
from windowbridge.api.workspace_controller import NativeController
from windowbridge.responses_api import Call, error
from windowbridge.responses_protocol import Request


def _controller(pending=None, states=None):
    w = SimpleNamespace(
        states=states if states is not None else {"A": {}},
        busy={},
        verified=lambda lane: lane == "A",
        task=MagicMock(),
    )
    if pending is None:
        sched = SimpleNamespace(timing_summary=lambda: "timing ok", outstanding=lambda: [])
        pending = SimpleNamespace(
            owner_scope="owner",
            accepting=True,
            desktop_priority=True,
            verified_lanes=("A",),
            verified_generations={"A": "g1"},
            scheduler=sched,
            cancel_active=MagicMock(return_value=True),
            match=lambda *_a: None,
            can_ack=lambda *_a: True,
            acknowledge_route=MagicMock(return_value=True),
            confirm_cancel=MagicMock(return_value=True),
            recover_terminal=MagicMock(return_value=True),
            sent=MagicMock(),
            uncertain=MagicMock(),
            redactor=None,
        )
    ctl = NativeController(w, pending, ("A",), auto_approve=True)
    return ctl, w, pending


class TakenDeadlineAndLateReplyTests(unittest.TestCase):
    def test_expire_taken_fires_once_only_cancel_and_highlights_diagnostic(self):
        lease = SimpleNamespace(lane="A", generation="g1", mid="m1", id="r1")
        call = SimpleNamespace(
            native_lease=lease,
            native_background=False,
            deadline=time.monotonic() - 1.0,
            route=("A", "g1", "m1"),
            reply=Future(),
            live=lambda: False,
        )
        ctl, _w, pending = _controller(states={"A": {"stage": "taken", "generation": "g1", "mid": "m1", "cancelVersion": 1}})
        ctl.owned["A"] = call
        now = time.monotonic()
        ctl._expire_taken(now)
        ctl._expire_taken(now + 1.0)
        pending.cancel_active.assert_called_once_with(call)
        self.assertTrue(call.execution_timed_out)
        self.assertEqual(ctl._taken_timeouts, 1)
        diag = ctl.diagnostic()
        self.assertIn("单回合执行超时，已请求取消", diag)
        self.assertIn("单回合执行超时并已请求取消 1 次", diag)

    def test_disconnected_taken_turn_is_not_classified_as_execution_timeout(self):
        lease = SimpleNamespace(lane="A", generation="g1", mid="m1", id="r1")
        fut = Future()
        call = SimpleNamespace(
            native_lease=lease,
            native_background=False,
            _disconnected=True,
            deadline=0,
            route=("A", "g1", "m1"),
            reply=fut,
            live=lambda: False,
            finish=lambda st, obj: fut.set_result((st, obj)),
        )
        ctl, _w, pending = _controller(states={"A": {"stage": "taken", "generation": "g1", "mid": "m1", "cancelVersion": 1}})
        ctl.owned["A"] = call
        ctl._expire_taken(time.monotonic())
        pending.cancel_active.assert_not_called()
        self.assertFalse(getattr(call, "execution_timed_out", False))
        self.assertEqual(ctl._taken_timeouts, 0)
        ctl.state("A", {"stage": "answered", "generation": "g1", "mid": "m1", "seen": False, "answer": "late"})
        st, obj = fut.result()
        self.assertEqual(st, 409)
        self.assertEqual(obj["error"]["code"], "cancelled")

    def test_expire_taken_exempts_background_jobs(self):
        lease = SimpleNamespace(lane="A", generation="g1", mid="m1", id="r1")
        call = SimpleNamespace(
            native_lease=lease,
            native_background=True,
            deadline=time.monotonic() - 5.0,
            route=("A", "g1", "m1"),
            reply=Future(),
        )
        ctl, _w, pending = _controller(states={"A": {"stage": "taken", "generation": "g1", "mid": "m1", "cancelVersion": 1}})
        ctl.owned["A"] = call
        ctl._expire_taken(time.monotonic())
        pending.cancel_active.assert_not_called()
        self.assertFalse(getattr(call, "execution_timed_out", False))

    def test_late_answered_after_deadline_finishes_504_not_403_and_skips_remember(self):
        lease = SimpleNamespace(lane="A", generation="g1", mid="m1", id="r1")
        fut = Future()
        call = SimpleNamespace(
            native_lease=lease,
            route=("A", "g1", "m1"),
            deadline=time.monotonic() - 2.0,
            execution_timed_out=True,
            reply=fut,
            live=lambda: False,
            finish=lambda st, obj: fut.set_result((st, obj)),
        )
        ctl, _w, _pending = _controller(states={"A": {"stage": "answered", "generation": "g1", "mid": "m1", "seen": False, "answer": "late"}})
        ctl.owned["A"] = call
        ctl.continuations.remember = MagicMock()
        ctl.state("A", {"stage": "answered", "generation": "g1", "mid": "m1", "seen": False, "answer": "late"})
        st, obj = fut.result()
        self.assertEqual(st, 504)
        self.assertEqual(obj["error"]["code"], "response_timeout")
        self.assertEqual(call.last_error_diag, {"reason": "execution_timeout_late_reply"})
        ctl.continuations.remember.assert_not_called()


class ReviewFixesW1W2W4W6Tests(unittest.TestCase):
    def test_w1_sanitize_redacts_bearer_token_in_record_outcome(self):
        tok = "mySecretToken_" + ("Z" * 34)
        rt = NativeRuntime(":memory:", lanes=("A",), redact_token=tok)
        try:
            rt._record_outcome("rid_1", 502, error("invalid_child_receipt", f"echo {tok} failed"))
            rec = rt._outcomes["rid_1"]
            self.assertNotIn(tok, rec["message"])
            self.assertIn("[REDACTED]", rec["message"])
        finally:
            rt.close()

    def test_w2_retry_blocks_not_polluted_on_submit_error(self):
        rt = NativeRuntime(":memory:", lanes=("A",))
        try:
            d1 = "a" * 64
            d_other = "b" * 64
            c1 = Call("resp_1", request=Request("hi"))
            rid1, ins1 = rt.admit(c1, owner="o1", operation="responses", key="k1", digest=d1, allow_retry_failed=True)
            self.assertTrue(ins1)
            call_res = rt.get_for({"A": "g1"})
            self.assertIsNotNone(call_res)
            rt._finish(call_res[0], 502, error("invalid_child_receipt", "bad"))
            # Force scheduler.submit to fail with idempotency_conflict
            with patch.object(rt.scheduler, "submit", side_effect=ScheduleError("conflict", "idempotency_conflict")):
                with self.assertRaises(ScheduleError):
                    c2 = Call("resp_2", request=Request("hi"))
                    rt.admit(c2, owner="o1", operation="responses", key="k1", digest=d_other, allow_retry_failed=True)
            self.assertNotIn(rid1, rt._retry_blocks)
        finally:
            rt.close()

    def test_w2_digest_or_lane_mismatch_sets_explicit_retry_block(self):
        rt = NativeRuntime(":memory:", lanes=("A", "B"))
        try:
            d1 = "c" * 64
            c1 = Call("resp_1", request=Request("hi"))
            rid1, _ = rt.admit(c1, owner="o1", operation="responses", key="k1", digest=d1, lanes=("A",), allow_retry_failed=True)
            call_res = rt.get_for({"A": "g1"})
            self.assertIsNotNone(call_res)
            rt._finish(call_res[0], 502, error("invalid_child_receipt", "bad"))
            # Same digest, different lane -> rejected duplicate with explicit digest_or_lane_mismatch
            c2 = Call("resp_2", request=Request("hi"))
            rid2, ins2 = rt.admit(c2, owner="o1", operation="responses", key="k1", digest=d1, lanes=("B",), allow_retry_failed=True)
            self.assertFalse(ins2)
            self.assertEqual(rid2, rid1)
            self.assertEqual(rt._retry_blocks.get(rid1), ("digest_or_lane_mismatch", 0))
        finally:
            rt.close()

    def test_w4_disconnected_call_deadline_not_resurrected_by_reserve(self):
        rt = NativeRuntime(":memory:", lanes=("A",))
        try:
            d1 = "d" * 64
            c = Call("resp_1", request=Request("hi"))
            c.deadline = time.monotonic() + 900
            c.native_exec_timeout = 300
            c._disconnected = False
            rt.admit(c, owner="o1", operation="responses", key=None, digest=d1)
            c._disconnected = True
            c.deadline = 0
            # Simulate reserve check under lock
            rt.get_for({"A": "g1"})
            self.assertEqual(c.deadline, 0)
        finally:
            rt.close()

    def test_w6_emit_agent_timeout_and_4mib_single_backup_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "agent-meta.log"
            bak_path = Path(tmp) / "agent-meta.log.1"
            pending = SimpleNamespace(
                log_agent_meta=True,
                log_agent_meta_path=log_path,
                owner_scope="o1",
                status=lambda *_a: {"cancel_requested": True},
            )
            call = SimpleNamespace(
                native_lease=SimpleNamespace(lane="A"),
                cancel_requested=True,
            )
            with patch.object(http_mod, "AGENT_META_MAX_BYTES", 64):
                http_mod._emit_agent_timeout(pending, call, "resp_timeout_1")
                self.assertTrue(log_path.exists())
                first_size = log_path.stat().st_size
                self.assertGreaterEqual(first_size, 64)
                http_mod._emit_agent_timeout(pending, call, "resp_timeout_2")
                self.assertTrue(bak_path.exists())
                self.assertIn("resp_timeout_1", bak_path.read_text(encoding="utf-8"))
                cur = log_path.read_text(encoding="utf-8")
                self.assertIn("resp_timeout_2", cur)
                self.assertIn("[agent-meta-timeout]", cur)
                self.assertIn("scope=execution", cur)
                self.assertIn("cancel_requested=True", cur)
        self.assertEqual(http_mod.AGENT_META_MAX_BYTES, 4 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
