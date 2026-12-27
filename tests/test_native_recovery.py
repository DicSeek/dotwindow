"""Restart with only the metadata journal. Never use a real profile or Worker."""

import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QDialog, QPlainTextEdit

from windowbridge.api.runtime import NativeRuntime
from windowbridge.api.scheduler import ScheduleError
from windowbridge.api.workspace_controller import NativeController
from windowbridge.responses_api import Call
from windowbridge.tray import format_tray_status
from windowbridge.workspace import History, QApplication, QMessageBox, Window


class RecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(tmp) / "jobs.sqlite3"
        self.history = History(":memory:")
        self.addCleanup(self.history.db.close)
        self.win = Window(self.history, offline=True)
        self.addCleanup(self.win.close)
        self.addCleanup(setattr, self.win, "native_api", None)
        self.worker = self.enterContext(patch("windowbridge.workspace.request", return_value={}))
        self.tasks = self.enterContext(patch.object(self.win, "task", side_effect=lambda l, op, fn: fn()))
        self.args = {"owner": "fixture", "operation": "responses", "digest": "0" * 64, "key": "stable"}

    def restart(self, *, committed=False, owner="fixture", lanes=("A",)):
        before = NativeRuntime(self.path)
        try:
            call = Call("sensitive prompt")
            before.admit(call, **self.args)
            before.get_for({"A": "original"})
            self.assertTrue(before.dispatch(call))
            self.assertTrue(before.sent(call))
            self.assertTrue(before.taken(call))
            if committed:
                call.finish(200, {"status": "completed"})
                self.assertFalse(before.recoveries)  # Live ACK, not a recovered turn.
            self.lease = call.native_lease
        finally:
            before.close()
        self.rt = NativeRuntime(self.path, lanes=lanes)
        self.addCleanup(self.rt.close)
        self.rt.owner_scope = owner
        self.ctl = self.win.native_api = NativeController(self.win, self.rt, lanes, True)
        self.assertEqual(self.ctl.recoveries, {"A": self.lease})
        self.assertFalse(self.ctl.owned)

    def state(self, stage, **kwargs):
        self.win.apply_state(
            "A",
            {
                "lane": "A",
                "generation": "original",
                "mid": self.lease.mid,
                "kind": "send",
                "cancelVersion": 1,
                "stage": stage,
                "passes": 2,
                "sessionBound": True,
                "expires": time.time() * 1000 + 60000,
                "seen": False,
                **kwargs,
            },
        )

    def test_uncommitted_reply_stays_unread_and_visible_until_explicit_discard(self):
        self.restart()
        self.assertTrue(self.win.poll_lane("A"))
        self.worker.assert_called_once_with("A", "status", generation="original", mid=self.lease.mid)
        self.worker.reset_mock()
        self.state("answered", answer="sensitive reply")
        self.ctl.pump()
        snap = self.rt.queue_snapshot()
        self.assertEqual(snap["recovery_lanes"], ("A",))
        for text in (*format_tray_status(snap), self.ctl.diagnostic()):
            self.assertIn("待恢复", text)
            self.assertNotIn("sensitive", text)
            self.assertNotIn(self.lease.mid, text)
        self.assertNotIn("当前任务 无", self.ctl.diagnostic())
        self.assertFalse(self.win.available("A"))
        self.assertEqual(list(self.history.items("A", "original")), [])
        self.assertFalse(self.ctl.resolve_recovery(replace(self.lease, mid="wrong"), "discard"))
        self.worker.assert_not_called()
        self.assertTrue(self.ctl.resolve_recovery(self.lease, "discard"))
        self.worker.assert_called_once_with("A", "ack", generation="original", mid=self.lease.mid)
        self.assertTrue(self.ctl.is_held("A"))
        self.assertEqual(self.rt.status("fixture", self.lease.id)["stage"], "failed")
        self.state("answered", seen=True)
        self.assertFalse(self.ctl.is_held("A"))
        self.assertTrue(self.win.available("A"))
        self.assertEqual(self.rt.admit(Call("same"), **self.args), (self.lease.id, False))
        self.assertEqual(self.rt.queue_snapshot()["recovery_lanes"], ())

    def test_first_recovery_loads_visible_chat_and_suppresses_unrelated_receipt(self):
        self.restart()
        child = self.win.store.new("original", "chat", "Dot 默认", "low")
        self.state("answered", answer="not in chat")
        self.assertIn(child["alias"], self.win.chats)
        self.state("answered", kind="test", mid="foreign", answer="test")
        self.assertFalse(self.ctl.resolve_recovery(self.lease, "discard"))
        self.worker.assert_not_called()
        self.assertTrue(self.ctl.is_held("A"))

    def test_saved_result_only_repeats_ack_until_seen(self):
        self.restart(committed=True)
        self.state("answered", answer="saved")
        self.worker.assert_called_once_with("A", "ack", generation="original", mid=self.lease.mid)
        self.assertFalse(self.ctl.resolve_recovery(self.lease, "discard"))
        self.state("answered", seen=True)
        self.assertFalse(self.ctl.is_held("A"))
        self.assertEqual(self.rt.status("fixture", self.lease.id)["stage"], "completed")

    def test_missing_result_even_when_seen_requires_confirmation(self):
        self.restart()
        self.state("answered", seen=True)
        self.assertTrue(self.ctl.is_held("A"))
        self.assertTrue(self.ctl.resolve_recovery(self.lease, "discard"))
        self.assertFalse(self.ctl.is_held("A"))
        self.worker.assert_not_called()

    def test_recovered_cancel_is_once_only_and_waits_for_exact_remote_confirmation(self):
        self.restart()
        self.state("taken")
        self.assertTrue(self.ctl.resolve_recovery(self.lease, "cancel"))
        self.assertFalse(self.ctl.resolve_recovery(self.lease, "cancel"))
        self.ctl.pump()
        self.worker.assert_called_once_with("A", "cancel", generation="original", mid=self.lease.mid)
        self.state("cancelled", mid="another")
        self.assertTrue(self.ctl.is_held("A"))
        self.state("cancelled")
        self.assertFalse(self.ctl.is_held("A"))
        self.assertEqual(self.rt.status("fixture", self.lease.id)["stage"], "cancelled")

    def test_cancel_racing_answer_does_not_erase_uncommitted_reply(self):
        self.restart()
        self.state("received")
        self.assertTrue(self.ctl.resolve_recovery(self.lease, "cancel"))
        self.state("answered", answer="reply won")
        self.assertEqual(self.ctl.recovery_info(self.lease)[1], "discard")
        self.assertTrue(self.ctl.is_held("A"))
        self.assertEqual(self.worker.call_count, 1)

    def test_mismatched_route_and_stale_selection_do_not_write(self):
        self.restart()
        self.state("taken")
        self.state("taken", mid="other")
        self.assertFalse(self.ctl.resolve_recovery(self.lease, "cancel"))
        self.state("rejected", generation="rebound")
        self.assertTrue(self.ctl.is_held("A"))
        self.state("timed_out", lane="B")
        self.assertTrue(self.ctl.is_held("A"))
        self.worker.assert_not_called()
        self.state("timed_out")
        self.assertFalse(self.ctl.is_held("A"))
        self.assertEqual(self.rt.status("fixture", self.lease.id)["stage"], "failed")

    def test_no_access_to_previous_owner_or_disabled_lane(self):
        self.restart(owner="other")
        self.assertTrue(self.win.poll_lane("A"))
        self.worker.assert_called_once_with("A")  # No other owner's route identifiers.
        self.worker.reset_mock()
        self.state("taken")
        self.assertFalse(self.ctl.resolve_recovery(self.lease, "cancel"))
        self.state("cancelled")
        self.assertTrue(self.ctl.is_held("A"))
        self.rt.owner_scope = "fixture"
        self.ctl.policy = replace(self.ctl.policy, lanes=("B",))
        self.state("answered", seen=False, answer="reply")
        self.assertFalse(self.ctl.resolve_recovery(self.lease, "discard"))
        self.worker.assert_not_called()

    def test_idle_never_releases_automatically_or_touches_remote(self):
        self.restart()
        self.state("idle", mid=None, kind=None)
        self.ctl.pump()
        self.assertTrue(self.ctl.is_held("A"))
        self.assertTrue(self.ctl.resolve_recovery(self.lease, "release_idle"))
        self.assertFalse(self.ctl.is_held("A"))
        self.worker.assert_not_called()

    def test_exit_guard_includes_inherited_lease(self):
        self.restart()
        self.win.setAttribute(Qt.WA_DontShowOnScreen)
        self.win.show()
        event = QCloseEvent()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No) as question:
            self.win.closeEvent(event)
            question.assert_called_once()
            self.assertFalse(event.isAccepted())
        self.win.project_cli = SimpleNamespace(process=None)
        # A different CLI profile cannot resolve the original owner's lease.
        # Once its terminal has exited, allow a guarded exit to switch profiles.
        self.rt.owner_scope = "different"
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.win.closeEvent(event)
            self.assertTrue(event.isAccepted())
        self.assertTrue(self.ctl.is_held("A"))
        self.win.project_cli.process = SimpleNamespace(poll=lambda: None)
        with patch.object(QMessageBox, "information"), patch.object(self.win, "showMinimized"):
            self.win.closeEvent(event)
            self.assertFalse(event.isAccepted())
        self.win.project_cli = None

    def test_parked_foreground_is_visible_in_exit_guard_tray_and_diagnostics(self):
        from windowbridge.api.outbox import Outbox, digest

        payload = {"input": "sensitive parked turn"}
        before = NativeRuntime(self.path)
        try:
            before.admit(Call("fixture"), **{**self.args, "digest": digest(payload)},
                         outbox=Outbox(payload, "policy", {}, "fixture", time.time() + 120))
        finally:
            before.close()
        rt = NativeRuntime(self.path)
        self.addCleanup(rt.close)
        self.assertEqual(rt.load_waiting("fixture"), ())
        api = self.win.native_api = NativeController(self.win, rt, ("A",), True)
        snap = rt.queue_snapshot()
        self.assertEqual((snap["queued_total"], snap["parked_total"]), (0, 1))
        for line in (*format_tray_status(snap), api.diagnostic()):
            self.assertIn("待接回 1", line)
            self.assertNotIn("sensitive", line)
        self.win.setAttribute(Qt.WA_DontShowOnScreen)
        self.win.show()
        event = QCloseEvent()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No) as question:
            self.win.closeEvent(event)
            self.assertFalse(event.isAccepted())
            question.assert_called_once()
            self.assertIn("待接回 1", question.call_args.args[2])
            self.assertNotIn("排队内容无法恢复", question.call_args.args[2])
        self.assertEqual(rt.queue_snapshot()["parked_total"], 1)
        self.worker.assert_not_called()

    def test_view_receipt_is_plain_text_explicit_and_requires_current_scope(self):
        self.restart()
        answer = "<a>private</a>"
        self.state("answered", answer=answer)
        self.win.show_queue_panel()
        panel = self.win.queue_panel
        self.addCleanup(panel.close)
        panel.table.selectRow(0)
        with patch.object(QDialog, "exec", return_value=0) as dialog:
            panel.view.click()
            dialog.assert_called_once()
            body = panel.findChild(QPlainTextEdit)
            self.assertEqual(body.toPlainText(), answer)
            self.assertTrue(body.isReadOnly())
            self.rt.owner_scope = "other"
            panel.view_receipt()
            dialog.assert_called_once()
        self.assertTrue(self.ctl.is_held("A"))
        self.worker.assert_not_called()

    def test_panel_rechecks_and_revalidates_confirmation_for_recovered_reply(self):
        self.restart()
        self.state("answered", answer="sensitive reply")
        self.win.show_queue_panel()
        panel = self.win.queue_panel
        self.addCleanup(panel.close)
        panel.table.selectRow(0)
        self.assertIn("待恢复", panel.table.item(0, 0).text())
        self.assertIn("放弃", panel.action.text())
        self.assertNotIn("sensitive", panel.table.item(0, 0).toolTip())
        panel.inspect.click()
        self.worker.assert_called_once_with("A", "status", generation="original", mid=self.lease.mid)
        self.worker.reset_mock()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            panel.action.click()
        self.worker.assert_not_called()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            panel.action.click()
        self.worker.assert_called_once_with("A", "ack", generation="original", mid=self.lease.mid)
        self.state("answered", seen=True)
        panel.refresh()
        self.assertEqual(panel.table.rowCount(), 0)
        self.assertFalse(panel.action.isEnabled())


class QueueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        h = History(":memory:")
        self.addCleanup(h.db.close)
        self.win = Window(h, offline=True)
        self.addCleanup(self.win.close)
        self.rt = NativeRuntime()
        self.addCleanup(self.rt.close)
        self.rt.owner_scope = "queue-fixture"
        self.api = self.win.native_api = NativeController(self.win, self.rt, ("A",), True)

    def admit(self, **kwargs):
        call = Call("private message")
        self.rt.admit(call, owner=self.rt.owner_scope, operation="responses", digest="a" * 64, **kwargs)
        return call

    def test_queue_metadata_and_atomic_cancel_of_both_kinds(self):
        first = self.admit()
        bg = self.admit(background=True)
        third = self.admit()
        self.rt.get_for({"A": "g"})
        snap = self.rt.queue_snapshot(details=True)
        self.assertEqual((snap["in_flight"], snap["queued_total"]), (1, 2))
        self.assertEqual(
            [item["kind"] for item in snap["rows"]], ["interactive", "background", "interactive"]
        )
        self.assertNotIn("private message", str(snap))
        self.assertNotIn("queue-fixture", str(snap))
        self.assertFalse(self.rt.cancel_queued(first.native_rid))
        self.assertTrue(self.rt.cancel_queued(third.native_rid))
        self.assertTrue(self.rt.cancel_queued(bg.native_rid))
        self.assertFalse(self.rt.cancel_queued(bg.native_rid))
        for call in (bg, third):
            self.assertEqual(call.reply.result()[0], 409)
            self.assertEqual(self.rt.status(self.rt.owner_scope, call.native_rid)["stage"], "cancelled")
        self.rt.dispatch(first)
        first.finish(200, {"status": "completed"})
        self.assertEqual(self.rt.queue_snapshot(details=True)["rows"][0]["phase"], "ack")
        self.rt.acknowledge(first)
        self.assertEqual(self.rt.queue_snapshot(details=True)["rows"], ())

    def test_pause_select_refresh_and_close_nonmodal_dialog(self):
        first, second = self.admit(), self.admit(background=True)
        self.win.show_queue_panel()
        panel = self.win.queue_panel
        self.addCleanup(panel.close)
        self.assertFalse(panel.isModal())
        panel.pause.click()
        with self.assertRaisesRegex(ScheduleError, "admission_paused"):
            self.admit()
        panel.table.selectRow(1)
        self.rt.cancel_queued(first.native_rid)
        panel.refresh()
        self.assertEqual(panel.selected()["id"], second.native_rid)
        self.assertEqual(panel.table.item(0, 0).text(), "排队中 · 任务 2")
        self.assertIn("后台", panel.table.item(0, 2).text())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            panel.action.click()
        self.assertTrue(second.reply.done())
        self.assertFalse(panel.action.isEnabled())
        panel.pause.click()
        self.assertFalse(self.api.paused)
        panel.close()
        self.assertFalse(panel.timer.isActive())
        self.win.show_queue_panel()
        self.assertIs(panel, self.win.queue_panel)
        self.assertTrue(panel.timer.isActive())

    def test_selection_cannot_cancel_a_request_reserved_during_confirmation(self):
        first, second = self.admit(), self.admit()
        self.win.show_queue_panel()
        panel = self.win.queue_panel
        self.addCleanup(panel.close)
        panel.table.selectRow(0)

        def advance(*args):
            self.rt.get_for({"A": "g"})
            panel.refresh()
            panel.table.selectRow(1)
            return QMessageBox.Yes

        with (
            patch.object(QMessageBox, "question", side_effect=advance),
            patch.object(QMessageBox, "information") as changed,
        ):
            panel.action.click()
            changed.assert_called_once()
        self.assertIsNotNone(first.native_lease)
        self.assertFalse(first.reply.done())
        self.assertFalse(second.reply.done())
