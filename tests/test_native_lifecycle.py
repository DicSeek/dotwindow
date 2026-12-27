"""No Worker, user profile or external network. Exercise the actual loopback transports."""

import threading
import time
import unittest
from unittest.mock import Mock, patch

from windowbridge.api.lifecycle import ForegroundWait, set_deadline, start_execution
from windowbridge.api.runtime import NativeRuntime
from windowbridge.api.scheduler import ScheduleError
from windowbridge.responses_api import Call


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.rt = NativeRuntime(on_reserve=start_execution)
        self.addCleanup(self.rt.close)
        self.call = Call("local fixture")
        set_deadline(self.call, 30, 900)
        self.rt.admit(self.call, owner="client", operation="responses", digest="a" * 64)

    def test_execution_budget_wins_against_stale_queue_deadline(self):
        original = self.call.deadline
        self.rt.get_for({"A": "test"})
        self.assertGreater(original - self.call.deadline, 850)
        self.assertFalse(self.rt.end_wait("client", self.call, timeout=True))
        self.assertFalse(self.call._disconnected)
        self.assertTrue(self.rt.dispatch(self.call))
        self.call.finish(200, {"status": "completed"})
        self.assertEqual(ForegroundWait(self.rt, "client", self.call).wait()[0], 200)
        self.assertFalse(self.rt.end_wait("client", self.call))

    def test_queued_timeout_is_recorded_once_without_a_worker(self):
        self.call.deadline = time.monotonic() - 1
        note = Mock()
        wait = ForegroundWait(self.rt, "client", self.call, on_timeout=note)
        status, body = wait.wait()
        self.assertEqual((status, body["error"]["code"]), (504, "response_timeout"))
        note.assert_called_once_with(self.rt, self.call, self.call.native_rid)
        self.assertFalse(self.call._disconnected)
        self.assertFalse(self.rt.end_wait("client", self.call, timeout=True))
        self.assertIsNone(self.rt.get_for({"A": "g"}))

    def test_local_terminal_write_failure_never_strands_an_unsent_waiter(self):
        for reason, status, expected in (("cancel", 409, "cancelled"), ("expire", 504, "cancelled"),
                                         ("revoke", 403, "failed"), ("reserve", 503, "failed")):
            with self.subTest(reason=reason):
                terminal = Mock(side_effect=OSError("no storage"))
                rt = NativeRuntime(on_terminal=terminal)
                self.addCleanup(rt.close)
                call = Call("sensitive body")
                rid, _ = rt.admit(call, owner="client", operation="responses", digest="d" * 64)
                if reason == "cancel":
                    self.assertTrue(rt.cancel_queued(rid))
                elif reason == "expire":
                    call.deadline = 0
                    self.assertIsNone(rt.get_for({"A": "gen"}))
                elif reason == "revoke":
                    self.assertEqual(rt.reject_revoked({"A"}), 1)
                else:
                    rt.on_reserve = Mock(side_effect=OSError("no storage"))
                    self.assertIsNone(rt.get_for({"A": "gen"}))
                self.assertTrue(call.reply.done())
                self.assertEqual(call.reply.result()[0], status)
                self.assertEqual(rt.status("client", rid)["stage"], expected)
                self.assertFalse(rt.has_calls())
                self.assertEqual(rt.held_leases(), ())
                self.assertEqual(rt.queue_snapshot().get("pending_bookkeeping"), 1)
                self.assertNotIn("sensitive body", repr(rt.queue_snapshot(details=True)))
                self.assertIsNone(rt.get_for({"A": "gen"}))
                terminal.side_effect = None
                rt.maintain()
                terminal.assert_called_with(rid, expected)
                self.assertFalse(rt.queue_snapshot().get("pending_bookkeeping"))
                self.assertFalse(rt.dispatch(call))

    def test_execution_timeout_retains_lease_without_marking_client_disconnected(self):
        self.rt.get_for({"A": "g"})
        self.rt.dispatch(self.call)
        self.rt.taken(self.call)
        self.call.deadline = 0
        wait = ForegroundWait(self.rt, "client", self.call)
        self.assertEqual(wait.wait()[0], 504)
        self.assertFalse(self.call._disconnected)
        self.assertFalse(self.rt.can_ack(self.call))
        self.assertEqual(self.rt.held_leases(), (self.call.native_lease,))

    def test_close_and_socket_errors_do_not_count_as_timeouts(self):
        note = Mock()
        wait = ForegroundWait(self.rt, "client", self.call, connection=Mock(), on_timeout=note)
        with patch("windowbridge.api.lifecycle.select.select", side_effect=ConnectionResetError):
            self.assertIsNone(wait.wait())
        self.assertTrue(self.call._disconnected)
        note.assert_not_called()
        wait.disconnect()
        self.assertFalse(self.rt.held_leases())

    def test_no_foreign_or_background_cancellation(self):
        call = self.call
        for owner, selected, rid in (
            ("other", call, call.native_rid),
            ("client", None, call.native_rid),
            ("client", call, "not-the-active-request"),
        ):
            with self.assertRaises(ScheduleError):
                self.rt.cancel_foreground(owner, selected, rid)
        bg = Call("background")
        self.rt.admit(bg, owner="client", operation="responses", digest="b" * 64, background=True)
        with self.assertRaises(ScheduleError):
            self.rt.cancel_foreground("client", bg, bg.native_rid)
        self.assertFalse(self.rt.end_wait("client", bg))
        self.assertEqual(self.rt.queue_snapshot()["queued_total"], 2)

    def test_peer_close_after_execution_budget_is_renewed(self):
        # Simulate a request crossing the queue/execute boundary inside end_wait.
        closed = threading.Event()
        self.call.deadline = 0

        def renewed(*args, **kwargs):
            if kwargs.get("timeout"):
                self.call.deadline = time.monotonic() + 30
                closed.set()
                return False
            return True

        with patch.object(self.rt, "end_wait", side_effect=renewed) as stop:
            self.assertIsNone(ForegroundWait(self.rt, "client", self.call, closed=closed).wait())
            self.assertEqual(stop.call_count, 2)


if __name__ == "__main__":
    unittest.main()
