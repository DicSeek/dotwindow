"""Wire contract checks against the verified, offline OpenAPI snapshot (appendix B2)."""
import gzip
import hashlib
import http.client
import json
import secrets
import time
import unittest
from pathlib import Path
from queue import Empty
from tempfile import TemporaryDirectory
from threading import Thread

from jsonschema import Draft202012Validator

from windowbridge.responses_api import Call, start
from windowbridge.responses_protocol import completed, final_events, response
from windowbridge.responses_sdk import chat_frames, parse_sdk

FIXTURE = Path(__file__).parent / "contract" / "m0-openapi.json.gz"
DIGEST = "e851c44a0d75bdf0a51f5dc7e6676132e6529bfdc6cd98c1ae79c71ea8e299a7"
ANSWER = "OK\u4e2d\u6587\U0001f44d\nline two"


class NativeWireContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        decoded = gzip.decompress(FIXTURE.read_bytes())
        if hashlib.sha256(decoded).hexdigest() != DIGEST:
            raise AssertionError("Unexpected contract fixture; review the pinned snapshot")
        cls.spec = json.loads(decoded)
        cls.validators = {name: Draft202012Validator(
            {"components": cls.spec["components"], "$ref": "#/components/schemas/" + name}
        ) for name in cls.spec["roots"]}

    def matches(self, name, data):
        failures = next(self.validators[name].iter_errors(data), None)
        if failures is not None:
            path = "/".join(map(str, failures.absolute_path))
            self.fail(f"{name} at {path}: {failures.message}")

    def test_mixed_items_and_refusal(self):
        req = parse_sdk({"model": "dot-window", "input": "sample"})
        call = Call(req.text, request=req)
        item = completed(call, ANSWER)["output"][0]
        call_1 = {"id": "fc_first", "type": "function_call", "name": "lookup_color",
                  "arguments": '{"color":"red"}', "call_id": "call_first", "status": "completed"}
        call_2 = {**call_1, "id": "fc_second", "arguments": '{"color":"blue"}', "call_id": "call_second"}
        second_part = {"type": "refusal", "refusal": "Not available"}
        item = {**item, "content": [*item["content"], second_part]}
        obj = response(call, "completed", [call_1, item, call_2])
        self.matches("Response", obj)
        ev = list(final_events(obj))
        for seq, (event, fields) in enumerate(ev, 1):
            self.matches("ResponseStreamEvent", {"type": event, "sequence_number": seq, **fields})
        self.assertEqual([f["output_index"] for k, f in ev if k == "response.output_item.done"], [0, 1, 2])
        self.assertEqual([f["content_index"] for k, f in ev if k == "response.content_part.done"], [0, 1])
        self.assertEqual([k for k, _ in ev].count("response.completed"), 1)
        chat, = chat_frames(call, obj, False)
        self.matches("CreateChatCompletionResponse", chat)
        choice = chat["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"]["content"], ANSWER)
        self.assertEqual(choice["message"]["refusal"], "Not available")
        self.assertEqual([entry["id"] for entry in choice["message"]["tool_calls"]], ["call_first", "call_second"])
        frames = chat_frames(call, obj, True)
        for frame in frames:
            self.matches("CreateChatCompletionStreamResponse", frame)
        linked = [entry for frame in frames for entry in frame["choices"][0]["delta"].get("tool_calls", [])]
        self.assertEqual([(e["index"], e["id"]) for e in linked], [(0, "call_first"), (1, "call_second")])
        self.assertEqual(frames[-1]["choices"][0]["finish_reason"], "tool_calls")

    def test_legacy_chat_single_function_round_trips(self):
        req = parse_sdk({"model": "dot-window", "input": "sample"})
        req.native_legacy_functions = True
        call = Call(req.text, request=req)
        f = {"id": "fc_example", "type": "function_call", "name": "lookup_color", "arguments": "{}",
             "call_id": "call_example", "status": "completed"}
        obj = response(call, "completed", [f])
        reply, = chat_frames(call, obj, False)
        self.matches("CreateChatCompletionResponse", reply)
        self.assertEqual(reply["choices"][0]["message"], {
            "role": "assistant", "content": None, "function_call": {"name": "lookup_color", "arguments": "{}"}})
        self.assertEqual(reply["choices"][0]["finish_reason"], "function_call")
        chunks = chat_frames(call, obj, True)
        for chunk in chunks:
            self.matches("CreateChatCompletionStreamResponse", chunk)
        self.assertEqual(chunks[1]["choices"][0]["delta"], {
            "function_call": {"name": "lookup_color", "arguments": "{}"}})
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "function_call")
        from windowbridge.responses_protocol import Invalid
        with self.assertRaises(Invalid):
            chat_frames(call, response(call, "completed", [f, {**f, "call_id": "call_second"}]), False)

    def test_real_loopback_json_and_framing_with_synthetic_peer(self):
        with TemporaryDirectory() as tmp:
            for native in (False, True):
                with self.subTest(native=native):
                    self._exercise_profile(native, tmp)

    def _exercise_profile(self, native, tmp):
        # Exercise the actual HTTP handler, not a patched sample or an SDK-generated mock.
        token = secrets.token_urlsafe(40)
        opts = ({"native": True, "scheduler_path": str(Path(tmp) / "jobs.sqlite"),
                 "resource_path": str(Path(tmp) / "resources.sqlite")} if native
                else {"compat": True, "sdk": True, "advanced": True})
        server, pending = start(0, token, **opts)
        trace_ids = set()

        def synthetic_round():
            if not native:
                try:
                    call = pending.get(timeout=6)
                except Empty:
                    return
                call.finish(200, completed(call, ANSWER))
                return
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                work = pending.get_for({"A": "synthetic"})
                if not work:
                    time.sleep(.005)
                    continue
                call, lane = work
                lease = call.native_lease
                call.route = (lane, lease.generation, lease.mid)
                if not pending.dispatch(call):
                    return
                call.native_notified = True
                pending.sent(call)
                pending.taken(call)
                from windowbridge.api.bridge import complete
                call.native_receipt_at = pending.scheduler.clock()
                call.finish(200, complete(call, ANSWER))
                pending.acknowledge(call)
                return

        def trace(response, client_rid):
            rid = response.getheader("x-request-id")
            self.assertIsNotNone(rid)
            self.assertRegex(rid, r"^[A-Za-z0-9_-]{4,128}$")
            self.assertNotIn(rid, trace_ids)
            trace_ids.add(rid)
            if client_rid is not None:
                self.assertEqual(response.getheader("X-Client-Request-Id"), client_rid)

        try:
            for chat in (False, True):
                for stream in (False, True):
                    with self.subTest(chat=chat, stream=stream):
                        fixture = Thread(target=synthetic_round, daemon=True)
                        fixture.start()
                        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=8)
                        req = {"model": "dot-window", "stream": stream, "store": False}
                        req.update({"messages": [{"role": "user", "content": "test"}]} if chat else {"input": "test"})
                        path = "/v1/chat/completions" if chat else "/v1/responses"
                        try:
                            conn.request("POST", path, json.dumps(req), {
                                "Content-Type": "application/json", "Authorization": "Bearer " + token,
                                "X-Client-Request-Id": f"fixture-{int(chat)}-{int(stream)}",
                            })
                            resp = conn.getresponse()
                            data = resp.read().decode("utf-8")
                            self.assertEqual(resp.status, 200, data)
                            trace(resp, f"fixture-{int(chat)}-{int(stream)}")
                            if native:
                                event = json.loads(next(line[6:] for line in data.splitlines()
                                                        if line.startswith("data: "))) if stream else json.loads(data)
                                response_id = event.get("response", event)["id"]
                                ack = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                                try:
                                    ack.request("POST", "/v1/dotwindow/receipts/" + response_id, "{}", {
                                        "Content-Type": "application/json", "Authorization": "Bearer " + token,
                                    })
                                    self.assertEqual(json.loads(ack.getresponse().read()), {"received": True})
                                finally:
                                    ack.close()
                                observations = pending.events(pending.owner_scope, response_id)
                                self.assertTrue({"request", "received", "notified", "first_reply", "first_write",
                                                 "client_write", "client_received"} <= {e["type"] for e in observations})
                            if not stream:
                                obj = json.loads(data)
                                self.matches("CreateChatCompletionResponse" if chat else "Response", obj)
                                actual = obj["choices"][0]["message"]["content"] if chat else obj["output"][0]["content"][0]["text"]
                                self.assertEqual(actual, ANSWER)
                                continue
                            self.assertIn("text/event-stream", resp.getheader("Content-Type"))
                            blocks = data.strip().split("\n\n")
                            if chat:
                                self.assertEqual(blocks.pop(), "data: [DONE]")
                                chunks = [json.loads(b.removeprefix("data: ")) for b in blocks]
                                self.assertEqual(len(chunks), 3)
                                for chunk in chunks:
                                    self.matches("CreateChatCompletionStreamResponse", chunk)
                                self.assertEqual(chunks[1]["choices"][0]["delta"]["content"], ANSWER)
                            else:
                                expected = ["response.created", "response.output_item.added", "response.content_part.added",
                                            "response.output_text.delta", "response.output_text.done",
                                            "response.content_part.done", "response.output_item.done", "response.completed"]
                                self.assertEqual(len(blocks), 8)
                                for seq, (block, name) in enumerate(zip(blocks, expected, strict=True)):
                                    event_line, data_line = block.splitlines()
                                    self.assertEqual(event_line, "event: " + name)
                                    obj = json.loads(data_line.removeprefix("data: "))
                                    self.assertEqual((obj["sequence_number"], obj["type"]), (seq, name))
                                    self.matches("ResponseStreamEvent", obj)
                                    if name == "response.completed":
                                        self.assertEqual(obj["response"]["output"][0]["content"][0]["text"], ANSWER)
                        finally:
                            conn.close()
                            fixture.join(timeout=6)
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                conn.request("GET", "/v1/models", headers={"X-Client-Request-Id": "fixture-no-auth"})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 401)
                self.assertIn("error", json.loads(resp.read()))
                trace(resp, None)
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()
