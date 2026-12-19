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
