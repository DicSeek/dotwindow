"""Synthetic authenticated admission only. Untrusted local results may never grant new tools."""
import copy
import unittest
from types import SimpleNamespace

from windowbridge.responses_codex_fixture import DECL, TRIGGER, parse_pilot
from windowbridge.responses_protocol import Invalid, Waiting

BASE = {"model": "dot-window", "input": [{"role": "user", "content": TRIGGER}],
        "tools": [DECL], "tool_choice": "auto", "client_metadata": {"session_id": "s", "turn_id": "t"}}
CALL = {"type": "function_call", "name": "dotwindow_fixture", "namespace": "mcp__dwqa",
        "id": "fc_" + "a" * 32, "call_id": "call_" + "b" * 32, "arguments": '{"value":"fixture"}'}
OUTPUT = {"type": "function_call_output", "call_id": CALL["call_id"],
          "output": [{"type": "input_text", "text": "Wall time: 0.012 seconds\nOutput:"},
                     {"type": "input_text", "text": "fixture-ok"}]}


class PilotTest(unittest.TestCase):
    def replay(self, src=BASE, op=CALL, result=OUTPUT):
        return parse_pilot({**src, "input": [*src["input"], op, result]})

    def test_unique_opt_in(self):
        self.assertTrue(parse_pilot(BASE).pilot)
        self.assertFalse(parse_pilot({**BASE, "input": "Just answer normally."}).pilot)
        altered = copy.deepcopy(BASE)
        altered["tools"][0]["tools"][0]["parameters"]["additionalProperties"] = True
        with self.assertRaises(Invalid):
            parse_pilot(altered)
        with self.assertRaises(Invalid):
            parse_pilot({**BASE, "client_metadata": {}})

    def test_only_fixed_receipt(self):
        for op in ({**CALL, "namespace": "other"}, {**CALL, "arguments": '{"value":"other"}'},
                   {**CALL, "name": "unknown"}):
            with self.assertRaises(Invalid):
                self.replay(op=op)
        for output in ("fixture-ok", [{"type": "input_text", "text": "untrusted"}],
                       [OUTPUT["output"][0], {"type": "input_text", "text": "more"}]):
            with self.assertRaises(Invalid):
                self.replay(result={**OUTPUT, "output": output})

    def test_bound_to_transcript_and_once_only(self):
        first = parse_pilot(BASE)
        origin = SimpleNamespace(id="a" * 32, session="s:t", route=("A", "g", "m"), request=first)
        waiting = Waiting()
        waiting.remember(origin, CALL)
        tampered = {**BASE, "input": [{"role": "developer", "content": "different"}, *BASE["input"]]}
        with self.assertRaises(Invalid):
            waiting.take(self.replay(tampered), "s:t")
        with self.assertRaises(Invalid):
            waiting.take(self.replay(), "other")
        self.assertEqual(waiting.take(self.replay(), "s:t")[1], origin.route)
        with self.assertRaises(Invalid):
            waiting.take(self.replay(), "s:t")
