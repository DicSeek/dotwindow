import unittest
from types import SimpleNamespace
from unittest.mock import patch

from windowbridge.responses_protocol import Invalid
from windowbridge.responses_sdk_memory import Memory


class MemoryTests(unittest.TestCase):
    def test_receipt_scoped_and_old_instructions_not_replayed(self):
        m = Memory()
        req, saved, _ = m.prepare({"model": "dot-window", "store": True,
                                   "instructions": "previous top level", "input": "user first"})
        self.assertTrue(req.codex_info["store"])
        rid = "resp_" + "f" * 32
        route = ("A", "generation", "parent")
        call = SimpleNamespace(snapshot=saved, route=route)
        self.assertTrue(m.record(call, {"id": rid, "output": [{"content": [{"text": "first answer"}]}]}))
        next_req, saved, pin = m.prepare({"model": "dot-window", "previous_response_id": rid,
                                         "instructions": "next instructions", "input": "user next"})
        self.assertIsNone(saved)
        self.assertEqual(pin[1], route)
        self.assertIn("first answer", next_req.text)
        self.assertIn("next instructions", next_req.text)
        self.assertNotIn("previous top level", next_req.text)
        with (patch("windowbridge.responses_sdk_memory.time.monotonic", return_value=pin[0] + 1),
              self.assertRaises(Invalid)):
            m.prepare({"model": "dot-window", "previous_response_id": rid, "input": "too late"})
    def test_idle_prune_and_close(self):
        import time

        from windowbridge.responses_api import start

        m = Memory()
        m.records["stale"] = (time.monotonic() - 1, ("A", "g", "m"), b"private")
        with patch("windowbridge.responses_sdk_memory.Memory", return_value=m):
            server, _ = start(0, "v" * 43, sdk=True, sdk_memory=True)
        try:
            deadline = time.monotonic() + 2
            while m.records and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(m.records)
            m.records["fresh"] = (time.monotonic() + 300, ("A", "g", "m"), b"private")
        finally:
            server.shutdown()
            server.server_close()
        self.assertFalse(m.records)
        self.assertTrue(m.closed)

    def test_pin_expires_while_review_is_open(self):
        from windowbridge.responses_api import Call

        route = ("A", "g", "parent")
        call = Call("next", continuation=(100, route))
        with patch("windowbridge.responses_api.time.monotonic", side_effect=[99, 100]):
            self.assertTrue(call.matches(*route))
            self.assertFalse(call.matches(*route))
