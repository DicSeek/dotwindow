"""Offline lifecycle regressions. No real channel, account, or history."""

import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from windowbridge.workspace import History, QApplication, Window


class AgentLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=self.folder))
        self.history = History(":memory:")
        self.addCleanup(self.history.db.close)
        self.win = Window(self.history, offline=True)
        self.addCleanup(self.win.close)
        self.hub = self.win.agents
        self.stop = self.enterContext(patch.object(self.win, "stop_turn", create=True))
        self.task = self.enterContext(patch.object(self.win, "task"))
        for lane in "AB":
            self.win.states[lane] = {
                "generation": f"g{lane}",
                "passes": 2,
                "sessionBound": True,
                "stage": "idle",
                "expires": time.time() * 1000 + 60000,
            }

    def make_agent(self, lane, mid=None):
        key = uuid4().hex
        data = {
            "alias": "wb_" + uuid4().hex[:16],
            "folder": self.folder,
            "title": key,
            "lane": lane,
            "generation": f"g{lane}",
            "model": "Dot 默认",
            "effort": "low",
            "mode": "read-only",
            "handle": "h-" + key,
        }
        if mid:
            data["pending"] = mid
        self.hub.save(key, data)
        self.hub.open(key)
        agent = self.hub.windows[key]
        self.addCleanup(agent.close)
        return agent

    def test_stop_submitted_targets_only_current_conversation(self):
        first = self.make_agent("A", "active")
        next_ = self.make_agent("A")
        other = self.make_agent("B", "independent")
        first.run, first.session = Mock(), Mock()
        self.assertFalse(first.stop.isHidden())
        self.assertEqual(first.stop.text(), "停止本轮")
        self.assertTrue(next_.stop.isHidden())

        first.stop.click()

        self.stop.assert_called_once_with("A", first.current, "active")
        self.assertIsNone(first.run)
        self.assertIsNone(first.session)
        self.assertTrue(other.proc)
        self.assertTrue(first.proc, "cannot imply success before the site confirms")

    def test_stop_queued_restores_draft_without_remote_call(self):
        first = self.make_agent("A", "active")
        next_ = self.make_agent("A")
        self.win.busy["A"] = "send"
        next_.editor.setPlainText("保留草稿")
        with patch.object(next_, "approve", return_value=True):
            next_.send()
        self.assertEqual(next_.stop.text(), "取消排队")
        next_.stop.click()
        next_.cancel()
        self.assertEqual(next_.editor.toPlainText(), "保留草稿")
        self.assertFalse(next_.proc)
        self.assertTrue(first.proc)
        self.stop.assert_not_called()
        self.task.assert_not_called()

    def test_failed_local_write_keeps_message_and_agent_record_atomic(self):
        agent = self.make_agent("A", "original")
        original = self.hub.records[agent.current].copy()
        raw = json.dumps(dict(mid="original", alias=agent.data["alias"], ok=True,
                              handle=agent.data["handle"], model=agent.data["model"],
                              reasoning_effort="low", reply="saved once"))
        state = dict(self.win.states["A"], stage="answered", seen=False,
                     kind="send", mid="original", answer=raw)
        db = self.history.db
        db.execute("""CREATE TEMP TRIGGER fail_agent BEFORE INSERT ON agents
                      BEGIN SELECT RAISE(ABORT, 'storage unavailable'); END""")
        with self.assertRaises(sqlite3.Error):
            self.win.apply_state("A", state)
        self.assertEqual(list(self.history.items(agent.current, "local")), [])
        self.assertEqual(self.hub.records[agent.current], original)
        self.assertTrue(agent.proc)
        self.task.assert_not_called()
        db.execute("DROP TRIGGER fail_agent")
        for _ in range(2):
            self.win.apply_state("A", state)
        self.assertEqual(list(self.history.items(agent.current, "local")), [("Dot", "saved once")])
        self.assertEqual(self.hub.records[agent.current]["last"], "original")
        self.assertFalse(agent.proc)
        self.assertEqual(self.task.call_args.args[:2], ("A", "ack"))

    def test_failed_outgoing_message_does_not_publish_orphan_session(self):
        agent = self.make_agent("A")
        original = self.hub.records[agent.current].copy()
        agent.data["title"] = "changed during composition"
        agent.editor.setPlainText("draft")
        self.history.db.execute("""CREATE TEMP TRIGGER fail_message BEFORE INSERT ON messages
                                   BEGIN SELECT RAISE(ABORT, 'storage unavailable'); END""")
        with patch.object(agent, "approve", return_value=True):
            agent.send()
        self.assertEqual(self.hub.records[agent.current], original)
        reopened = Window(self.history, offline=True)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.agents.records[agent.current], original)
        self.assertEqual(agent.editor.toPlainText(), "draft")
        self.assertFalse(agent.proc)
        self.task.assert_not_called()

    def test_undispatched_agent_restores_original_draft_on_binding_or_storage_change(self):
        for failure in ("binding", "storage", "cancel"):
            with self.subTest(failure=failure):
                self.win.states["A"]["generation"] = "gA"
                agent = self.make_agent("A")
                self.win.busy["A"] = "send"
                agent.editor.setPlainText("  保留前后空格\n")
                agent.include.setChecked(True)
                with patch.object(agent, "approve", return_value=True):
                    agent.send()
                self.assertIn(agent.current, self.hub.queue)
                del self.win.busy["A"]
                if failure == "binding":
                    self.win.states["A"]["generation"] = "rebound"
                    self.hub.pump()
                elif failure == "storage":
                    with patch.object(self.hub, "save", side_effect=sqlite3.OperationalError):
                        self.hub.pump()
                else:
                    with patch.object(self.history, "add", side_effect=sqlite3.OperationalError):
                        agent.cancel()
                self.assertEqual(agent.editor.toPlainText(), "  保留前后空格\n")
                self.assertTrue(agent.include.isChecked())
                self.assertFalse(agent.proc)
                self.assertNotIn(agent.current, self.hub.queue)
                self.assertNotIn("pending", agent.data)
                self.assertTrue(agent.editor.isEnabled())
                self.task.assert_not_called()

    def test_reconcile_releases_only_stale_pending_and_ignores_late_reply(self):
        first = self.make_agent("A", "stale")
        active = self.make_agent("A", "current")
        other = self.make_agent("B", "independent")
        self.hub.reconcile("A", "gA", "current")
        self.hub.reconcile("A", "gA", "current")
        self.assertFalse(first.proc)
        self.assertTrue(active.proc)
        self.assertTrue(other.proc)
        self.assertEqual(self.hub.agent_key("A", "gA", "current"), active.current)
        self.assertIsNone(self.hub.agent_key("B", "gA", "current"))
        self.assertEqual(len(list(self.history.items(first.current, "local"))), 1)
        first.data["last"] = "newer"
        self.hub.save(first.current, first.data.copy())
        self.assertTrue(self.hub.receive("gA", "stale", "old result", "A"))
        self.assertEqual(first.data["handle"], "h-" + first.current)
        self.assertEqual(len(list(self.history.items(first.current, "local"))), 1)

    def test_restart_releases_stale_turn_without_forgetting_binding(self):
        original = self.make_agent("A", "stale")
        key = original.current
        original.close()
        restarted = Window(self.history, offline=True)
        self.addCleanup(restarted.close)
        restarted.agents.reconcile("A", "gA", None)
        restarted.agents.open(key)
        reopened = restarted.agents.windows[key]
        self.addCleanup(reopened.close)
        self.assertFalse(reopened.proc)
        self.assertNotIn("pending", reopened.data)
        self.assertEqual(reopened.data["handle"], "h-" + key)
        self.assertEqual(reopened.data["generation"], "gA")
        self.assertTrue(reopened.stop.isHidden())

    def test_stop_check_does_not_resume_or_submit(self):
        agent = self.make_agent("A")
        agent.proc = agent.auto_check = True
        agent.check = Mock()
        agent.check.readAll.return_value = b"not for delivery"
        agent.output = b""
        with patch.object(agent, "feedback") as feedback:
            agent.cancel()
            agent.check.kill.assert_called_once()
            agent.checked(0)
            feedback.assert_not_called()
        self.assertFalse(agent.proc)
        self.stop.assert_not_called()
        self.task.assert_not_called()


if __name__ == "__main__":
    unittest.main()
