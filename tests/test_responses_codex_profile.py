"""Local Codex profile: these tests never start Codex or send a bridge event."""
import http.client
import json
import unittest
from concurrent.futures import ThreadPoolExecutor

from windowbridge.responses_api import completed, start
from windowbridge.responses_codex import parse_codex
from windowbridge.responses_protocol import Invalid, parse_request


class TestCodexProfile(unittest.TestCase):
    def body(self, **fields):
        return {"model": "dot-window", "input": "Synthetic text", **fields}

    def test_profile_opt_in(self):
        body = self.body(input=[{"role": "developer", "content": "d"}, {"role": "user", "content": "u"}])
        with self.assertRaises(Invalid):
            parse_request(body, compat=True)
        self.assertIn('"role":"developer"', parse_codex(body).text)

    def test_replay(self):
        items = [{"role": role, "content": [{"type": kind, "text": text}]} for role, kind, text in
                 [("developer", "input_text", "instructions"), ("user", "input_text", "first"),
                  ("assistant", "output_text", "quoted result"), ("user", "input_text", "second")]]
        req = parse_codex(self.body(input=items, instructions="envelope", tools=[
            {"type": "function", "name": "client_tool", "description": "local-only tool info"},
            {"type": "web_search", "external_web_access": True},
        ], tool_choice="auto", parallel_tool_calls=True, reasoning={"summary": "auto"},
            include=["reasoning.encrypted_content"], client_metadata={"thread_id": "test-private-id"}))
        self.assertEqual([m["content"][0] for m in json.loads(req.text.split("\n", 1)[1])["messages"]],
                         ["instructions", "first", "quoted result", "second"])
        self.assertIn("envelope", req.text)
        self.assertIn("local-only tool info", req.review)
        self.assertNotIn("local-only tool info", req.text)
        self.assertNotIn("test-private-id", req.review)
        self.assertNotIn("test-private-id", str(req.codex_info))

    def test_oversize_never_truncated(self):
        for text in ("x" * 12000, "漢" * 4000):
            with self.assertRaises(Invalid) as err:
                parse_codex(self.body(input=text))
            self.assertEqual((err.exception.status, err.exception.code), (400, "context_length_exceeded"))

    def test_reject_unavailable_capabilities(self):
        for fields in ({"previous_response_id": "resp_abc"}, {"input": [{"type": "function_call_output"}]},
                       {"reasoning": {"effort": "high"}}, {"tool_choice": "required"},
                       {"tools": [{"type": "computer_use", "name": "desktop"}]},
                       {"input": [{"role": [], "content": "invalid"}]}, {"input": "WB_CHILD_V1"},
                       {"text": {"format": {"type": "json_schema"}}}):
            with self.subTest(fields=fields), self.assertRaises(Invalid):
                parse_codex(self.body(**fields))

    def test_retry_does_not_dispatch_twice(self):
        token = "t" * 46
        server, q = start(0, token, codex=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def post(key, turn=None):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)
            try:
                conn.request("POST", "/v1/responses", json.dumps(self.body(
                    **({"client_metadata": {"session_id": "demo-session", "turn_id": turn}} if turn else {}))), {
                    "Authorization": "Bearer " + token, "Content-Type": "application/json",
                    "X-Client-Request-Id": key})
                res = conn.getresponse()
                return res.status, json.loads(res.read())
            finally:
                conn.close()
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(post, "retry-test-1")
            c = q.get(timeout=3)
            c.finish(200, completed(c, "fixture only"))
            self.assertEqual(result.result(4)[0], 200)
            status, duplicate = post("retry-test-1")
            self.assertEqual((status, duplicate["error"]["code"]), (400, "duplicate_request"))
            self.assertTrue(q.empty())
            for turn in ("first-turn", "second-turn"):
                result = pool.submit(post, "same-stock-transport-id", turn)
                c = q.get(timeout=3)
                c.finish(200, completed(c, "fixture only"))
                self.assertEqual(result.result(4)[0], 200)
            self.assertEqual(post("different-transport-id", "second-turn")[0], 400)
            self.assertTrue(q.empty())

