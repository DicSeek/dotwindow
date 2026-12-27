"""Offline regression checks for the synthetic gateway exercise."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from codex_parity_probe import scripted_project, digest


class ProjectTrace(unittest.TestCase):
    def setUp(self):
        self.state = {"calls": [{"stage": "read", "input_sha256": digest(b"read")}]}
        self.items = [
            dict(type="custom_tool_call", call_id="a", input="read"),
            dict(type="custom_tool_call_output", call_id="a",
                 output="Process exited with code 0\nFIXTURE_" + "a"*40),
        ]

    def replay(self):
        return scripted_project(None, self.items, None, self.state, [("read", None)])

    def test_replay_integrity(self):
        self.assertEqual(self.replay(), "FIXTURE_" + "a"*40)
        self.items[1]["output"] += "!"
        with self.assertRaisesRegex(ValueError, "changed result"):
            self.replay()

    def test_wrong_pair(self):
        self.items[1]["call_id"] = "b"
        with self.assertRaisesRegex(ValueError, "unpaired"):
            self.replay()

    def test_duplicate_pair(self):
        self.items *= 2
        self.state["calls"] *= 2
        with self.assertRaisesRegex(ValueError, "unpaired"):
            self.replay()

    def test_failed_read_stops(self):
        self.items[1]["output"] = "Process exited with code 1"
        self.assertEqual(self.replay(), "FIXTURE_STOP")
        self.assertEqual(self.state["terminal"], "unexpected_read_result")
