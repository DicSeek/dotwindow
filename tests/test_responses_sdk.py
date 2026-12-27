import unittest
from types import SimpleNamespace

from windowbridge.responses_protocol import Invalid, output_item
from windowbridge.responses_sdk import chat_frames, parse_chat, parse_sdk


class SDKTests(unittest.TestCase):
    def test_replay(self):
        rows = [{"role": role, "content": text} for role, text in
                [("user", "first"), ("assistant", "reply"), ("user", "follow-up")]]
        chat = parse_chat({"model": "dot-window", "messages": rows})
        req = parse_sdk({"model": "dot-window", "input": rows, "instructions": "Use supplied history."})
        self.assertIn("Use supplied history.", req.text)
        for text in ("first", "reply", "follow-up"):
            self.assertIn(text, chat.text)

    def test_json_reply_is_validated_without_repair(self):
        req = parse_sdk({"model": "dot-window", "input": "Return object.",
                         "text": {"format": {"type": "json_object"}}})
        call = SimpleNamespace(request=req, id="test", created_at=0)
        for invalid in ('[]', '{"a":1,"a":2}', '{"a":NaN}', 'not JSON'):
            with self.assertRaises(Invalid):
                output_item(call, invalid)
        valid = output_item(call, '{"a": 1}')
        frames = chat_frames(call, {"model": "dot-window", "output": [valid]}, True)
        self.assertEqual(frames[1]["choices"][0]["delta"]["content"], '{"a": 1}')
        self.assertEqual(frames[2]["choices"][0]["finish_reason"], "stop")

    def test_no_silent_history_or_hosted_tools(self):
        for fields in ({"store": True}, {"previous_response_id": "resp_previous"}, {"tools": [{"type": "web_search"}]},
                       {"text": {"format": {"type": "json_schema"}}}):
            with self.assertRaises(Invalid):
                parse_sdk({"model": "dot-window", "input": "hello", **fields})
