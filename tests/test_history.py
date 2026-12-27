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
            self.assertFalse(ready({"A": s, "B": {**s, **change}}, "B"))
            self.assertTrue(ready({"A": s, "B": {**s, **change}}))
        self.assertTrue(ready({"A": s}))
        self.assertFalse(ready({}))

    def test_history_cursor_is_scoped_and_does_not_decrypt_the_lookahead(self):
        h = History(":memory:")
        self.addCleanup(h.db.close)
        with patch("windowbridge.history.protect", side_effect=lambda data: data):
            for n in range(100):
                h.add("A", "one", str(n), "我", str(n))
                h.add("B", "two", str(n), "我", "foreign")
        with patch("windowbridge.history.unprotect", side_effect=lambda blob: blob) as decode:
            latest, more = h.page("A", "one")
            self.assertTrue(more)
            self.assertEqual(decode.call_count, 40)
            middle, more = h.page("A", "one", before=latest[0][0])
            self.assertTrue(more)
            first, more = h.page("A", "one", before=middle[0][0])
            self.assertFalse(more)
            self.assertEqual([int(row[2]) for row in first + middle + latest], list(range(100)))
            forward, more = h.page("A", "one", after=first[-1][0])
            self.assertEqual(forward, middle)
            self.assertTrue(more)
            self.assertEqual(h.page("A", "one", after=latest[-1][0]), ([], False))
            with self.assertRaises(ValueError):
                h.page("A", "one", before=80, after=1)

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
