import unittest
from types import SimpleNamespace

from windowbridge.responses_advanced import parse_advanced
from windowbridge.responses_protocol import Invalid, output_item
from windowbridge.responses_sdk import parse_chat

SCHEMA = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"],
          "additionalProperties": False}
FUNCTION = {"type": "function", "name": "echo_fixture", "parameters": SCHEMA, "strict": True}


class AdvancedTests(unittest.TestCase):
    def test_function_is_exactly_allowlisted_and_bound_to_challenge(self):
        data = {"model": "dot-window", "input": "Please propose this fixture.", "tools": [FUNCTION]}
        with self.assertRaises(Invalid):
            parse_advanced(data, set())
        req = parse_advanced(data, {"echo_fixture"})
        call = SimpleNamespace(request=req, id="request-123")
        original = ('{"type":"dotwindow.function.proposal","request_id":"request-123",'
                    '"name":"echo_fixture","arguments":{"value":"hello"}}')
        for bad in (original.replace("request-123", "other"), original.replace('"hello"', "123"),
                    original.replace("echo_fixture", "unapproved")):
            with self.assertRaises(Invalid):
                output_item(call, bad)
        item = output_item(call, original)
        self.assertEqual((item["type"], item["name"]), ("function_call", "echo_fixture"))

    def test_advanced_chat_json_schema_and_large_input(self):
        req = parse_chat({"model": "dot-window", "messages": [{"role": "user", "content": "x" * 84000}],
                          "response_format": {"type": "json_schema", "json_schema": {
                              "schema": SCHEMA, "strict": True, "name": "example"}}}, advanced=True)
        self.assertGreater(len(req.text), 84000)
        call = SimpleNamespace(request=req, id="request-123")
        with self.assertRaises(Invalid):
            output_item(call, '{"value":true}')
        self.assertEqual(output_item(call, '{"value":"valid"}')["type"], "message")
