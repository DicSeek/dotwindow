import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from windowbridge.conversations import verify_round
from windowbridge.history import History, ready


class HistoryTests(unittest.TestCase):
    def test_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "local.sqlite"
            h = History(path)
            self.assertEqual(h.add("A", "g", "m", "Dot", "sample-secret 🐈\n"), 1)
            self.assertEqual(h.add("A", "g", "m", "Dot", "repeat"), 0)
            h.db.close()
            self.assertNotIn(b"sample-secret", path.read_bytes())
            h = History(path)
            self.assertEqual(list(h.items("A", "g")), [("Dot", "sample-secret 🐈\n")])
            self.assertEqual(list(h.items("A", "new")), [])
            self.assertEqual(list(h.items("B", "g")), [])
            h.db.close()

    def test_gates(self):
        s = {"expires": time.time() * 1000 + 30000, "sessionBound": True, "passes": 2}
        self.assertTrue(ready({"A": s, "B": s}))
        for change in [{"expires": 0}, {"sessionBound": False}, {"passes": 1}]:
            self.assertFalse(ready({"A": s, "B": {**s, **change}}))
        self.assertFalse(ready({"A": s}))

    @patch("windowbridge.conversations.request")
    def test_manual_reply_not_consumed(self, send):
        s = {"stage": "answered", "generation": "g", "seen": False, "kind": "send"}
        self.assertEqual(verify_round("A", s), "manual_review")
        send.assert_not_called()

    @patch("windowbridge.conversations.request")
    def test_do_not_resend(self, send):
        for stage in ["taken", "unknown", "sending", "received", "rejected"]:
            self.assertEqual(
                verify_round("B", {"stage": stage, "generation": "g"}), stage
            )
        send.assert_not_called()
