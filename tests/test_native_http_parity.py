"""End-to-end HTTP/1.1, SSE, WS, extensions, compat, multi-model, and official-full parity tests."""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

from windowbridge.api.http import parity_options_from_env, start_native
from windowbridge.api.official_gateway import OfficialAccess
from windowbridge.api.profiles import Profile
from windowbridge.api.agent_turn import AgentConfig
from windowbridge.api.ws import WS_GUID
from windowbridge.children import receipt as _child_receipt
from windowbridge.responses_protocol import MODEL

TOKEN = "T" * 48
OFFICIAL_LOCAL_TOKEN = "L" * 48
OFFICIAL_KEY = "sk-test-" + "K" * 40


def _load_schema_components():
    path = Path(__file__).resolve().parent / "contract" / "m0-openapi.json.gz"
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        doc = json.load(fh)
    return doc["components"]


_SCHEMA_COMPONENTS = None


def _assert_openapi_valid(testcase, schema_name: str, obj):
    global _SCHEMA_COMPONENTS
    if _SCHEMA_COMPONENTS is None:
        _SCHEMA_COMPONENTS = _load_schema_components()
    validator = Draft202012Validator(
        {"components": _SCHEMA_COMPONENTS, "$ref": f"#/components/schemas/{schema_name}"}
    )
    errors = list(validator.iter_errors(obj))
    if errors:
        msg = "; ".join(f"{list(e.path)}: {e.message}" for e in errors[:3])
        testcase.fail(f"{schema_name} OpenAPI validation failed: {msg}")


def _raw_http(port: int, payload: bytes) -> tuple[int, dict[str, str], bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(payload)
        chunks = []
        while True:
            try:
                block = sock.recv(65536)
            except TimeoutError:
                break
            if not block:
                break
            chunks.append(block)
    raw = b"".join(chunks)
    head, body = raw.split(b"\r\n\r\n", 1)
    lines = head.decode("ascii").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers = {}
    for line in lines[1:]:
        k, v = line.split(":", 1)
        headers[k.strip().lower()] = v.strip()
    return status, headers, body


def _chunked(data: bytes, chunk_size: int = 17) -> bytes:
    out = bytearray()
    for i in range(0, len(data), chunk_size):
        piece = data[i : i + chunk_size]
        out.extend(f"{len(piece):x}\r\n".encode("ascii"))
        out.extend(piece + b"\r\n")
    out.extend(b"0\r\n\r\n")
    return bytes(out)


def _auto_dispatch(pending, handler_fn, *, stop_event: threading.Event, lanes=("A",)):
    verified = {l: f"gen_{l}" for l in lanes}
    pending.verified_lanes = tuple(lanes)
    pending.verified_generations = verified

    def loop():
        while not stop_event.is_set():
            got = pending.get_for(verified)
            if got is None:
                time.sleep(0.01)
                continue
            call, lane = got
            if not pending.dispatch(call):
                continue
            pending.sent(call)
            pending.taken(call)
            call.route = (lane, call.native_lease.generation, call.native_lease.mid)
            try:
                handler_fn(call)
            except Exception as exc:
                call.finish(500, {"error": {"code": "server_error", "message": str(exc)}})
            finally:
                try:
                    pending.acknowledge(call)
                except Exception:
                    pass

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


class _FakeConn:
    """Minimal mock HTTPSConnection for OfficialAccess full passthrough tests."""

    def __init__(self, handler):
        self._handler = handler
        self.requests = []
        self.closed = False

    def request(self, method, path, body=None, headers=None):
        self.requests.append((method, path, body, dict(headers or {})))

    def getresponse(self):
        return self._handler(self.requests[-1])

    def close(self):
        self.closed = True


class _FakeUpstreamResponse:
    def __init__(self, status: int, headers: dict[str, str], body: bytes):
        self.status = status
        self._headers = list(headers.items())
        self._body = body
        self._pos = 0

    def getheaders(self):
        return self._headers

    def getheader(self, name, default=None):
        low = name.lower()
        for k, v in self._headers:
            if k.lower() == low:
                return v
        return default

    def read1(self, n=65536):
        if self._pos >= len(self._body):
            return b""
        out = self._body[self._pos : self._pos + n]
        self._pos += len(out)
        return out

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


class NativeHttpParityTests(unittest.TestCase):
    def _start(self, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server, pending = start_native(
            0,
            TOKEN,
            resource_path=Path(tmp.name) / "res.sqlite3",
            scheduler_path=Path(tmp.name) / "jobs.sqlite3",
            files_path=Path(tmp.name) / "files.sqlite3",
            **kwargs,
        )
        stop = threading.Event()
        self.addCleanup(lambda: (stop.set(), server.shutdown(), server.server_close()))
        return server, pending, stop

    def _req(self, port, method, path, body=None, *, host=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            hdrs = {"Authorization": f"Bearer {TOKEN}"}
            if host is not None:
                hdrs["Host"] = host
            if body is not None:
                raw = json.dumps(body).encode("utf-8") if not isinstance(body, (bytes, bytearray)) else bytes(body)
                hdrs["Content-Type"] = "application/json"
            else:
                raw = None
            if headers:
                hdrs.update(headers)
            conn.request(method, path, body=raw, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()

    def test_http11_chunked_smuggling_and_loopback_hosts(self):
        server, pending, stop = self._start(full_parity=True)
        port = server.server_port
        _auto_dispatch(pending, lambda c: c.finish(200, __import__("windowbridge.api.bridge", fromlist=["complete"]).complete(c, "ok")), stop_event=stop)

        # localhost & [::1] Host accepted.
        st, _, _ = self._req(port, "GET", "/v1/models", host=f"localhost:{port}")
        self.assertEqual(st, 200)
        st, _, _ = self._req(port, "GET", "/v1/models", host=f"[::1]:{port}")
        self.assertEqual(st, 200)

        # External Host & Origin still 403.
        st, _, _ = self._req(port, "GET", "/v1/models", host=f"evil.example:{port}")
        self.assertEqual(st, 403)
        st, _, _ = self._req(port, "GET", "/v1/models", headers={"Origin": "https://evil.example"})
        self.assertEqual(st, 403)

        # Chunked POST succeeds.
        payload = json.dumps({"model": MODEL, "input": "chunked hello"}).encode("utf-8")
        req_bytes = (
            f"POST /v1/responses HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {TOKEN}\r\n"
            f"Content-Type: application/json\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + _chunked(payload)
        st, _, body = _raw_http(port, req_bytes)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["output"][0]["content"][0]["text"], "ok")

        # Dual Content-Length + Transfer-Encoding rejected (RFC 9112 smuggling guard).
        smuggle = (
            f"POST /v1/responses HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {TOKEN}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + _chunked(payload)
        st, _, _ = _raw_http(port, smuggle)
        self.assertEqual(st, 400)

        # Unknown Transfer-Encoding rejected.
        bad_te = (
            f"POST /v1/responses HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {TOKEN}\r\n"
            f"Content-Type: application/json\r\n"
            f"Transfer-Encoding: gzip\r\n"
            f"Connection: close\r\n\r\n0\r\n\r\n"
        ).encode("ascii")
        st, _, _ = _raw_http(port, bad_te)
        self.assertEqual(st, 400)

    def test_compat_stop_usage_compact_child_models_and_mixed_tools(self):
        from windowbridge.api.bridge import complete as bridge_complete

        server, pending, stop = self._start(full_parity=True)
        port = server.server_port

        def responder(call):
            if getattr(call, "astra_child", None):
                receipt_json = json.dumps(
                    {
                        "mid": call.native_lease.mid,
                        "alias": call.astra_child["alias"],
                        "model": call.astra_child["model"],
                        "reasoning_effort": call.astra_child["effort"],
                        "handle": "h_test_1",
                        "ok": True,
                        "reply": "child reply",
                    }
                )
                resp_obj = bridge_complete(call, receipt_json)
            elif getattr(call.request, "native_tools", None):
                proposal = json.dumps(
                    {
                        "type": "dotwindow.function.proposal.v2",
                        "request_id": call.id,
                        "message": "Calling custom fn.",
                        "calls": [{"name": "custom_fn", "arguments": {"x": 7}}],
                    }
                )
                resp_obj = bridge_complete(call, proposal)
            else:
                resp_obj = bridge_complete(call, "Hello world END ignored tail")
            call.finish(200, resp_obj)

        _auto_dispatch(pending, responder, stop_event=stop)

        # /v1/models lists Dot child models.
        st, _, raw = self._req(port, "GET", "/v1/models")
        self.assertEqual(st, 200)
        ids = {m["id"] for m in json.loads(raw)["data"]}
        self.assertIn(MODEL, ids)
        self.assertIn("gpt-6.3-astra", ids)

        # input_tokens endpoint.
        st, hdrs, raw = self._req(port, "POST", "/v1/responses/input_tokens", {"model": MODEL, "input": "hello world"})
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-dotwindow-usage"), "estimated")
        self.assertEqual(json.loads(raw)["object"], "response.input_tokens")
        self.assertGreater(json.loads(raw)["input_tokens"], 0)

        # local compact endpoint.
        st, hdrs, raw = self._req(
            port,
            "POST",
            "/v1/responses/compact",
            {
                "model": MODEL,
                "input": [
                    {"role": "user", "content": "Rule: keep concise."},
                    {"role": "assistant", "content": "OK."},
                    {"role": "user", "content": "Summarize."},
                ],
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-dotwindow-compaction"), "local-plaintext-summary")
        self.assertTrue(json.loads(raw)["dotwindow_local_summary"])

        # Chat compat_hints + stop + include_usage streaming.
        st, hdrs, raw = self._req(
            port,
            "POST",
            "/v1/chat/completions",
            {
                "model": MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "temperature": 0.4,
                "stop": [" END"],
                "stream": True,
                "stream_options": {"include_usage": True},
            },
        )
        self.assertEqual(st, 200)
        self.assertIn("temperature", hdrs.get("x-dotwindow-ignored-parameters", ""))
        self.assertEqual(hdrs.get("x-dotwindow-usage"), "estimated")
        sse_lines = [ln[6:] for ln in raw.decode("utf-8").splitlines() if ln.startswith("data: ")]
        self.assertEqual(sse_lines[-1], "[DONE]")
        chunks = [json.loads(ln) for ln in sse_lines[:-1]]
        text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
        self.assertEqual(text, "Hello world")
        self.assertEqual(chunks[-1]["choices"], [])
        self.assertIn("prompt_tokens", chunks[-1]["usage"])
        for chunk in chunks:
            _assert_openapi_valid(self, "CreateChatCompletionStreamResponse", chunk)

        # Multi-model child routing on Responses.
        st, _, raw = self._req(
            port,
            "POST",
            "/v1/responses",
            {
                "model": "gpt-6.3-astra",
                "reasoning": {"effort": "ultra"},
                "store": False,
                "input": "hello child",
            },
        )
        self.assertEqual(st, 200)
        child_resp = json.loads(raw)
        self.assertEqual(child_resp["model"], "gpt-6.3-astra")
        self.assertEqual(child_resp["output"][0]["content"][0]["text"], "child reply")
        _assert_openapi_valid(self, "Response", child_resp)

        # Multi-model child routing on Chat Completions too.
        st, _, raw = self._req(
            port,
            "POST",
            "/v1/chat/completions",
            {
                "model": "gpt-6.3-astra",
                "reasoning_effort": "ultra",
                "messages": [{"role": "user", "content": "hello child chat"}],
            },
        )
        self.assertEqual(st, 200)
        child_chat = json.loads(raw)
        self.assertEqual(child_chat["model"], "gpt-6.3-astra")
        self.assertEqual(child_chat["choices"][0]["message"]["content"], "child reply")
        _assert_openapi_valid(self, "CreateChatCompletionResponse", child_chat)

        # Chat mixed [message, function_call] with allow_declared_functions + usage schema check.
        st, _, raw = self._req(
            port,
            "POST",
            "/v1/chat/completions",
            {
                "model": MODEL,
                "messages": [{"role": "user", "content": "call custom_fn"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "custom_fn",
                            "parameters": {
                                "type": "object",
                                "properties": {"x": {"type": "integer"}},
                                "required": ["x"],
                                "additionalProperties": False,
                            },
                        },
                    }
                ],
                "tool_choice": "auto",
            },
        )
        self.assertEqual(st, 200)
        mixed_chat = json.loads(raw)
        self.assertEqual(mixed_chat["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(mixed_chat["choices"][0]["message"]["content"], "Calling custom fn.")
        self.assertEqual(mixed_chat["choices"][0]["message"]["tool_calls"][0]["function"]["name"], "custom_fn")
        _assert_openapi_valid(self, "CreateChatCompletionResponse", mixed_chat)

        # allow_declared_functions + mixed [message, function_call] over Responses SSE with response.in_progress.
        st, _, raw = self._req(
            port,
            "POST",
            "/v1/responses",
            {
                "model": MODEL,
                "input": "call custom_fn",
                "stream": True,
                "tools": [
                    {
                        "type": "function",
                        "name": "custom_fn",
                        "parameters": {
                            "type": "object",
                            "properties": {"x": {"type": "integer"}},
                            "required": ["x"],
                            "additionalProperties": False,
                        },
                    }
                ],
                "tool_choice": "auto",
            },
        )
        self.assertEqual(st, 200)
        events = []
        for ln in raw.decode("utf-8").splitlines():
            if ln.startswith("data: "):
                events.append(json.loads(ln[6:]))
        event_types = [e["type"] for e in events]
        self.assertIn("response.created", event_types)
        self.assertIn("response.in_progress", event_types)
        self.assertIn("response.completed", event_types)
        for ev in events:
            _assert_openapi_valid(self, "ResponseStreamEvent", ev)
        final_resp = events[-1]["response"]
        self.assertEqual([it["type"] for it in final_resp["output"]], ["message", "function_call"])
        self.assertIn("input_tokens", final_resp["usage"])
        _assert_openapi_valid(self, "Response", final_resp)

    def test_progressive_streaming_websocket_and_extensions_over_http(self):
        from windowbridge.api.bridge import complete as bridge_complete

        server, pending, stop = self._start(full_parity=True, progressive_parts=True, local_moderation=True)
        port = server.server_port

        def streamer(call):
            if getattr(call, "on_text_delta", None):
                call.on_text_delta("part-1 ")
                time.sleep(0.05)
                call.on_text_delta("part-2")
                time.sleep(0.05)
            call.finish(200, bridge_complete(call, "part-1 part-2"))

        _auto_dispatch(pending, streamer, stop_event=stop)

        # Progressive SSE on Responses + OpenAPI event validation.
        st, hdrs, raw = self._req(
            port, "POST", "/v1/responses", {"model": MODEL, "input": "stream me", "stream": True}
        )
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-dotwindow-streaming"), "progressive-parts")
        prog_events = [
            json.loads(ln[6:])
            for ln in raw.decode("utf-8").splitlines()
            if ln.startswith("data: ")
        ]
        for ev in prog_events:
            _assert_openapi_valid(self, "ResponseStreamEvent", ev)
        deltas = [ev["delta"] for ev in prog_events if ev["type"] == "response.output_text.delta"]
        self.assertEqual("".join(deltas), "part-1 part-2")
        self.assertGreaterEqual(len(deltas), 2)

        # WebSocket GET /v1/responses over start_native (multi-turn with Idempotency-Key on upgrade).
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(
            (
                f"GET /v1/responses HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Authorization: Bearer {TOKEN}\r\n"
                f"Idempotency-Key: upgrade-idem-key-1\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Version: 13\r\n"
                f"Sec-WebSocket-Key: {key}\r\n\r\n"
            ).encode("ascii")
        )
        resp = bytearray()
        while b"\r\n\r\n" not in resp:
            resp.extend(sock.recv(4096))
        head = bytes(resp).split(b"\r\n\r\n", 1)[0].decode("ascii")
        self.assertIn("101 Switching Protocols", head.splitlines()[0])

        def ws_turn(prompt_text):
            payload = json.dumps({"type": "response.create", "model": MODEL, "input": prompt_text}).encode("utf-8")
            mask = b"\x01\x02\x03\x04"
            hdr = bytes([0x81, 0x80 | len(payload)]) + mask
            sock.sendall(hdr + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
            seen = []
            while True:
                b0, b1 = sock.recv(2)
                ln = b1 & 0x7F
                if ln == 126:
                    ln = struct.unpack("!H", sock.recv(2))[0]
                buf = bytearray()
                while len(buf) < ln:
                    buf.extend(sock.recv(ln - len(buf)))
                ev = json.loads(buf.decode("utf-8"))
                self.assertNotEqual(ev["type"], "error", f"Unexpected WS error: {ev}")
                _assert_openapi_valid(self, "ResponseStreamEvent", ev)
                seen.append(ev["type"])
                if ev["type"] == "response.completed":
                    self.assertEqual(ev["response"]["output"][0]["content"][0]["text"], "part-1 part-2")
                    return seen

        seen1 = ws_turn("ws turn 1")
        seen2 = ws_turn("ws turn 2")
        self.assertIn("response.in_progress", seen1)
        self.assertIn("response.in_progress", seen2)

        # Extensions E2E over HTTP: Batches (real _run_batch_generation), Uploads, Vector Stores.
        boundary = "----dwhttpparitybatch"
        jsonl = (
            json.dumps({"custom_id": "b1", "method": "POST", "url": "/v1/responses", "body": {"model": MODEL, "input": "batch 1"}})
            + "\n"
            + json.dumps({"custom_id": "b2", "method": "POST", "url": "/v1/chat/completions", "body": {"model": MODEL, "messages": [{"role": "user", "content": "batch 2"}]}})
        ).encode("utf-8")
        mp = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="purpose"\r\n\r\nuser_data\r\n'
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="batch.jsonl"\r\n'
            f"Content-Type: application/jsonl\r\n\r\n"
        ).encode("utf-8") + jsonl + f"\r\n--{boundary}--\r\n".encode("utf-8")
        st, _, raw = self._req(
            port,
            "POST",
            "/v1/files",
            mp,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        self.assertEqual(st, 200)
        batch_fid = json.loads(raw)["id"]

        st, _, raw = self._req(
            port,
            "POST",
            "/v1/batches",
            {"input_file_id": batch_fid, "endpoint": "/v1/responses", "completion_window": "24h"},
        )
        self.assertEqual(st, 200)
        bid = json.loads(raw)["id"]
        deadline = time.monotonic() + 8
        cur = {}
        while time.monotonic() < deadline:
            st, _, raw = self._req(port, "GET", f"/v1/batches/{bid}")
            self.assertEqual(st, 200)
            cur = json.loads(raw)
            if cur["status"] in ("completed", "failed", "expired", "cancelled"):
                break
            time.sleep(0.03)
        self.assertEqual(cur["status"], "completed")
        self.assertEqual(cur["request_counts"]["total"], 2)
        self.assertEqual(cur["request_counts"]["completed"], 1)
        self.assertEqual(cur["request_counts"]["failed"], 1)
        self.assertIsNotNone(cur["output_file_id"])
        self.assertIsNotNone(cur["error_file_id"])

        # Vector Store E2E over HTTP.
        st, _, raw = self._req(port, "POST", "/v1/vector_stores", {"name": "http-vs"})
        self.assertEqual(st, 200)
        vs_id = json.loads(raw)["id"]
        st, _, _ = self._req(port, "POST", f"/v1/vector_stores/{vs_id}/files", {"file_id": batch_fid})
        self.assertEqual(st, 200)
        st, hdrs, raw = self._req(port, "POST", f"/v1/vector_stores/{vs_id}/search", {"query": "batch"})
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-dotwindow-search"), "local-lexical")
        self.assertGreaterEqual(len(json.loads(raw)["data"]), 1)

        # Extensions: local moderations + unconfigured embeddings 501 over HTTP.
        st, hdrs, raw = self._req(port, "POST", "/v1/moderations", {"input": "ordinary safe text"})
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-dotwindow-moderation"), "local-rules")
        self.assertFalse(json.loads(raw)["results"][0]["flagged"])

        st, _, raw = self._req(port, "POST", "/v1/embeddings", {"model": "local", "input": "hi"})
        self.assertEqual(st, 501)
        self.assertEqual(json.loads(raw)["error"]["code"], "adapter_not_configured")

    def test_official_full_passthrough_opt_in(self):
        captured = []

        def fake_connect(_host, _port, timeout=None):
            def respond(req):
                captured.append(req)
                _method, path, _body, hdrs = req
                self.assertEqual(hdrs.get("Authorization"), f"Bearer {OFFICIAL_KEY}")
                self.assertNotIn(OFFICIAL_LOCAL_TOKEN, str(hdrs))
                if path == "/v1/audio/speech":
                    return _FakeUpstreamResponse(
                        200,
                        {"content-type": "audio/mpeg", "x-request-id": "req_up_audio"},
                        b"MP3BYTES",
                    )
                return _FakeUpstreamResponse(
                    200,
                    {"content-type": "application/json", "x-request-id": "req_up_1"},
                    json.dumps({"object": "list", "data": []}).encode("utf-8"),
                )

            return _FakeConn(respond)

        # Default strict OfficialAccess rejects GET /v1/models.
        strict_access = OfficialAccess(
            dot_token=TOKEN,
            local_token=OFFICIAL_LOCAL_TOKEN,
            official_key=OFFICIAL_KEY,
            allowed_models=("gpt-5",),
            connect=fake_connect,
            full_passthrough=False,
        )
        srv_strict, _, _ = self._start(official_access=strict_access)
        st, _, _ = self._req(
            srv_strict.server_port,
            "GET",
            "/v1/models",
            headers={"Authorization": f"Bearer {OFFICIAL_LOCAL_TOKEN}"},
        )
        self.assertEqual(st, 404)

        # Opt-in full_passthrough proxies GET /v1/models and POST /v1/audio/speech with honest headers.
        full_access = OfficialAccess(
            dot_token=TOKEN,
            local_token=OFFICIAL_LOCAL_TOKEN,
            official_key=OFFICIAL_KEY,
            allowed_models=("gpt-5", "gpt-4o-mini-tts"),
            connect=fake_connect,
            full_passthrough=True,
        )
        srv_full, _, _ = self._start(official_access=full_access)
        st, hdrs, raw = self._req(
            srv_full.server_port,
            "GET",
            "/v1/models",
            headers={"Authorization": f"Bearer {OFFICIAL_LOCAL_TOKEN}"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-dotwindow-backend"), "official")
        self.assertEqual(hdrs.get("x-dotwindow-official-mode"), "full-passthrough")
        self.assertEqual(hdrs.get("x-request-id"), "req_up_1")

        st, hdrs, raw = self._req(
            srv_full.server_port,
            "POST",
            "/v1/audio/speech",
            {"model": "gpt-4o-mini-tts", "input": "hi", "voice": "alloy"},
            headers={"Authorization": f"Bearer {OFFICIAL_LOCAL_TOKEN}"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(raw, b"MP3BYTES")
        self.assertEqual(hdrs.get("content-type"), "audio/mpeg")

        # Disallowed model rejected cleanly on full_passthrough.
        st, _, _ = self._req(
            srv_full.server_port,
            "POST",
            "/v1/audio/speech",
            {"model": "unapproved-model", "input": "hi", "voice": "alloy"},
            headers={"Authorization": f"Bearer {OFFICIAL_LOCAL_TOKEN}"},
        )
        self.assertEqual(st, 400)

        # Upstream redirects strictly fail closed (502 upstream_redirect).
        def redirect_connect(_host, _port, timeout=None):
            return _FakeConn(
                lambda _req: _FakeUpstreamResponse(
                    302,
                    {"location": "https://evil.example/steal", "content-type": "application/json"},
                    b"{}",
                )
            )

        redir_access = OfficialAccess(
            dot_token=TOKEN,
            local_token=OFFICIAL_LOCAL_TOKEN,
            official_key=OFFICIAL_KEY,
            allowed_models=("gpt-5",),
            connect=redirect_connect,
            full_passthrough=True,
        )
        srv_redir, _, _ = self._start(official_access=redir_access)
        st, _, raw = self._req(
            srv_redir.server_port,
            "GET",
            "/v1/models",
            headers={"Authorization": f"Bearer {OFFICIAL_LOCAL_TOKEN}"},
        )
        self.assertEqual(st, 502)
        self.assertEqual(json.loads(raw)["error"]["code"], "upstream_redirect")

    def test_parity_options_from_env_and_multi_model_profile(self):
        defaults = parity_options_from_env({})
        self.assertFalse(defaults["full_parity"])
        self.assertFalse(defaults["compat_hints"])
        self.assertFalse(defaults["progressive_parts"])
        self.assertIsNone(defaults["local_adapters"])

        custom = parity_options_from_env(
            {
                "DOTWINDOW_API_FULL_PARITY": "1",
                "DOTWINDOW_API_CHILD_MODELS": "gpt-6.3-astra,gpt-5.5",
                "DOTWINDOW_API_PROGRESSIVE_PARTS": "1",
                "DOTWINDOW_API_LOCAL_MODERATION": "1",
            }
        )
        self.assertTrue(custom["full_parity"])
        self.assertTrue(custom["progressive_parts"])
        self.assertEqual(custom["child_models"], ("gpt-6.3-astra", "gpt-5.5"))
        self.assertTrue(custom["local_moderation"])
        self.assertIsNotNone(custom["local_adapters"])

        with self.assertRaises(ValueError):
            parity_options_from_env({"DOTWINDOW_API_FULL_PARITY": "2"})
        with self.assertRaises(ValueError):
            parity_options_from_env({"DOTWINDOW_API_CHILD_MODELS": "not-a-dot-model"})
        with self.assertRaises(ValueError):
            parity_options_from_env({"DOTWINDOW_API_EMBEDDINGS_URL": "https://example.com"})

        prof = Profile.codex_desktop(
            AgentConfig(allowed=frozenset({"lookup_item"})),
            models=(MODEL, "gpt-6.3-astra", "gpt-5.5"),
            allow_chat=True,
            allow_store=True,
        )
        self.assertTrue(prof.allow_chat)
        self.assertTrue(prof.allow_store)
        self.assertEqual(prof.select_model("gpt-6.3-astra"), "gpt-6.3-astra")
        self.assertIsNone(prof.select_model("gpt-4o"))

        srv, _, _ = self._start(profile=prof)
        st, _, raw = self._req(srv.server_port, "GET", "/v1/models")
        self.assertEqual(st, 200)
        ids = {m["id"] for m in json.loads(raw)["data"]}
        self.assertEqual(ids, {MODEL, "gpt-6.3-astra", "gpt-5.5"})

    def test_chat_history_file_id_resolution_over_http(self):
        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtGui import QColor, QImage
        from windowbridge.api.bridge import complete as bridge_complete

        img = QImage(4, 4, QImage.Format_ARGB32)
        img.fill(QColor("#11aa55"))
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        img.save(buf, "PNG")
        png = bytes(buf.data())

        seen_photos = []
        server, pending, stop = self._start(full_parity=True)
        port = server.server_port

        def responder(call):
            seen_photos.append(len(call.photos))
            call.finish(200, bridge_complete(call, "saw green"))

        _auto_dispatch(pending, responder, stop_event=stop)

        boundary = "----dwchatfileid"
        mp = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="purpose"\r\n\r\nvision\r\n'
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="green.png"\r\n'
            f"Content-Type: image/png\r\n\r\n"
        ).encode("utf-8") + png + f"\r\n--{boundary}--\r\n".encode("utf-8")
        st, _, raw = self._req(
            port,
            "POST",
            "/v1/files",
            mp,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        self.assertEqual(st, 200)
        fid = json.loads(raw)["id"]

        st, _, raw = self._req(
            port,
            "POST",
            "/v1/chat/completions",
            {
                "model": MODEL,
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "image_url", "image_url": {"file_id": fid, "detail": "low"}}],
                    },
                    {"role": "assistant", "content": "Stored."},
                    {"role": "user", "content": "What color was it?"},
                ],
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(seen_photos, [1])
        _assert_openapi_valid(self, "CreateChatCompletionResponse", json.loads(raw))

    def test_codex_desktop_profile_with_full_parity_without_desktop_priority_flag(self):
        from windowbridge.api.agent_turn import finish_agent
        from windowbridge.project_cli import TOOLS

        allow = frozenset(
            s.strip()
            for s in (
                TOOLS
                + ",exec,wait,request_user_input_async,functions.list_agent_models,"
                + "functions.send_message_to_user_async,clock.sleep,"
                + "collaboration.list_agents,collaboration.wait_agent,collaboration.interrupt_agent"
            ).split(",")
            if s.strip()
        )
        prof = Profile.codex_desktop(AgentConfig(allowed=allow))
        # Intentionally do NOT set pending.desktop_priority = True.
        server, pending, stop = self._start(profile=prof, full_parity=True, progressive_parts=True)
        port = server.server_port
        self.assertFalse(getattr(pending, "desktop_priority", False))

        seen_models = []

        def responder(call):
            seen_models.append((call.astra_child["model"], call.astra_child["effort"]))
            cat = call.agent_turn[2]
            names = {e.qualified_name for e in cat.entries}
            self.assertIn("functions.exec", names)
            self.assertIn("exec", names)
            self.assertNotIn("collaboration.spawn_agent", names)
            ref = next(e.ref for e in cat.entries if e.qualified_name == "functions.exec")
            prop = json.dumps(
                {
                    "type": "dotwindow.agent.proposal.v3",
                    "request_id": call.id,
                    "catalog_id": cat.catalog_id,
                    "actions": [{"tool_ref": ref, "kind": "custom", "input": "text('ok')"}],
                }
            )
            call.finish(200, finish_agent(call, prop))

        _auto_dispatch(pending, responder, stop_event=stop)

        # full_parity expands child models on Profile.codex_desktop (transport="child").
        st, _, raw = self._req(port, "GET", "/v1/models")
        self.assertEqual(st, 200)
        ids = {m["id"] for m in json.loads(raw)["data"]}
        self.assertTrue({MODEL, "gpt-6.2-astra", "gpt-6.3-astra", "gpt-5.5"} <= ids)

        # Missing prompt_cache_key + max effort + all_turns + stream_options + metadata
        # + both functions.exec & Magpie-style top-level exec + encrypted spawn_agent.
        base_payload = {
            "model": "gpt-6.2-astra",
            "store": False,
            "stream": True,
            "reasoning": {"effort": "max", "context": "all_turns"},
            "include": ["reasoning.encrypted_content"],
            "stream_options": {},
            "metadata": {"source": "codex-desktop"},
            "text": {"verbosity": "low"},
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "tools": [
                {
                    "type": "namespace",
                    "name": "functions",
                    "description": "Core",
                    "tools": [
                        {"type": "custom", "name": "exec", "description": "JS", "format": {"type": "text"}}
                    ],
                },
                {
                    "type": "function",
                    "name": "exec",
                    "description": "Magpie exec",
                    "parameters": {"type": "object", "properties": {"input": {"type": "string"}}},
                },
                {
                    "type": "namespace",
                    "name": "collaboration",
                    "description": "Collab",
                    "tools": [
                        {
                            "type": "function",
                            "name": "spawn_agent",
                            "parameters": {"type": "object", "properties": {"s": {"type": "string", "encrypted": True}}},
                        }
                    ],
                },
            ],
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "Inspect repo"}]}],
        }
        st, hdrs, raw = self._req(port, "POST", "/v1/responses", base_payload)
        self.assertEqual(st, 200, raw)
        text = raw.decode("utf-8")
        self.assertIn("custom_tool_call", text)
        self.assertIn("metadata", hdrs.get("x-dotwindow-ignored-parameters", ""))
        self.assertEqual(hdrs.get("x-dotwindow-usage"), "estimated")

        # gpt-6.3-astra with persistent effort also works when full_parity expands models.
        p63 = {**base_payload, "model": "gpt-6.3-astra", "reasoning": {"effort": "persistent", "context": "all_turns"}}
        st, _, raw = self._req(port, "POST", "/v1/responses", p63)
        self.assertEqual(st, 200, raw)
        self.assertEqual(seen_models, [("gpt-6.2-astra", "max"), ("gpt-6.3-astra", "persistent")])

        # Invalid stream_options (stream: false) and malformed metadata still fail closed.
        st, _, _ = self._req(port, "POST", "/v1/responses", {**base_payload, "stream": False})
        self.assertEqual(st, 400)
        st, _, _ = self._req(port, "POST", "/v1/responses", {**base_payload, "metadata": {"bad": 123}})
        self.assertEqual(st, 400)

        # project_v2 stays strictly pinned to gpt-6.2-astra even with full_parity=True.
        pv2 = Profile.project_v2(AgentConfig(allowed=frozenset({"functions.exec"})))
        srv2, _, _ = self._start(profile=pv2, full_parity=True)
        st, _, raw = self._req(srv2.server_port, "GET", "/v1/models")
        self.assertEqual(st, 200)
        self.assertEqual({m["id"] for m in json.loads(raw)["data"]}, {"gpt-6.2-astra"})
        st, _, _ = self._req(srv2.server_port, "POST", "/v1/responses", p63)
        self.assertEqual(st, 404)

    def test_codex_agent_allows_control_markers_in_history_but_raw_routes_reject(self):
        """Regression: Dot replying 'PROJECT_V2' or reading dotwindow source must not 400-bomb turn 2."""
        from windowbridge.api.agent_history import CallJournal
        from windowbridge.api.agent_turn import AgentConfig, finish_agent, prepare_agent
        from windowbridge.api.profiles import Profile
        from windowbridge.responses_protocol import Invalid, _text, parse_request

        # Raw non-agent routes MUST keep rejecting control protocol strings.
        for marker in ("WB_CHILD_V1", "PROJECT_V2", "bridge_take", "bridge_reply", "bridge_check"):
            with self.assertRaises(Invalid):
                _text(f"hello {marker}")
        with self.assertRaises(Invalid):
            parse_request({"model": MODEL, "input": "PROJECT_V2\n{}"})

        # prepare_agent wraps history in an instruction prefix + single-line JSON,
        # so markers inside prior assistant/user/tool text cannot start line 1.
        cfg = AgentConfig(allowed=frozenset({"exec", "functions.exec"}))
        for model in (MODEL, "gpt-6.2-astra"):
            call = prepare_agent(
                {
                    "model": model,
                    "store": False,
                    "tool_choice": "auto",
                    "tools": [
                        {
                            "type": "function",
                            "name": "exec",
                            "parameters": {"type": "object", "properties": {"input": {"type": "string"}}},
                        }
                    ],
                    "input": [
                        {"role": "user", "content": [{"type": "input_text", "text": "看看我这项目怎么样了？"}]},
                        {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "请在本机窗桥里选中项目，用 PROJECT_V2 发起只读检查。\nWB_CHILD_V1\nbridge_reply",
                                }
                            ],
                        },
                        {"role": "user", "content": [{"type": "input_text", "text": "你不能查看项目文件吗？"}]},
                    ],
                },
                cfg,
                CallJournal(),
                "owner-scope",
                desktop=True,
                allowed_models={MODEL, "gpt-6.2-astra"},
            )
            lines = call.agent_prompt.split("\n")
            self.assertEqual(len(lines), 2)
            self.assertFalse(lines[0].startswith(("WB_CHILD_V1", "PROJECT_V2")))
            self.assertIn("PROJECT_V2", lines[1])
            self.assertIn("dotwindow.agent.proposal.v3", lines[0])

        # Secret egress guard and NUL rejection remain strictly active in prepare_agent.
        with self.assertRaises(Invalid) as sec_ctx:
            prepare_agent(
                {
                    "model": "gpt-6.2-astra",
                    "store": False,
                    "input": [{"role": "user", "content": "leak sk-" + "proj-" + "A" * 28}],
                },
                cfg,
                CallJournal(),
                "owner-scope",
                desktop=True,
            )
        self.assertEqual((sec_ctx.exception.status, sec_ctx.exception.code), (403, "egress_denied"))

        # End-to-end HTTP replay of the exact Turn 2 screenshot scenario returns 200.
        profile = Profile.codex_desktop(cfg)
        srv, pending, stop = self._start(profile=profile, full_parity=True)
        pending.log_agent_meta = True
        port = srv.server_port

        def responder(call):
            _, _, cat = call.agent_turn
            ref = cat.entries[0].ref
            prop = json.dumps(
                {
                    "type": "dotwindow.agent.proposal.v3",
                    "request_id": call.id,
                    "catalog_id": cat.catalog_id,
                    "actions": [{"tool_ref": ref, "kind": "function", "arguments": {"input": "text('ok')"}}],
                }
            )
            call.finish(200, finish_agent(call, prop))

        _auto_dispatch(pending, responder, stop_event=stop)
        st, _, raw = self._req(
            port,
            "POST",
            "/v1/responses",
            {
                "model": "gpt-6.2-astra",
                "store": False,
                "stream": True,
                "reasoning": {"effort": "max", "context": "all_turns"},
                "tool_choice": "auto",
                "tools": [
                    {
                        "type": "function",
                        "name": "exec",
                        "parameters": {"type": "object", "properties": {"input": {"type": "string"}}},
                    }
                ],
                "input": [
                    {"role": "user", "content": [{"type": "input_text", "text": "看看我这项目怎么样了？"}]},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "这次还没看到项目文件或测试结果。请在本机窗桥里选中项目，用 PROJECT_V2 发起只读检查。",
                            }
                        ],
                    },
                    {"role": "user", "content": [{"type": "input_text", "text": "你不能查看项目文件吗？"}]},
                ],
            },
        )
        self.assertEqual(st, 200, raw)
        self.assertIn("function_call", raw.decode("utf-8"))

    def test_desktop_child_compacts_stock_codex_boilerplate_without_changing_digests(self):
        """Desktop child prompts drop giant stock Codex boilerplate so WB_CHILD_V1 fits reliably."""
        from windowbridge.api.agent_history import CallJournal
        from windowbridge.api.agent_turn import AgentConfig, prepare_agent

        big_base = "You are a coding agent running in the Codex CLI. " + ("boilerplate prose " * 1500)
        big_perms = "<permissions instructions>\nFilesystem sandboxing " + ("policy line\n" * 200) + "</permissions instructions>"
        big_skills = "<skills_instructions>\n" + ("skill line\n" * 400) + "</skills_instructions>"
        big_multi = "<multi_agent_role>You are /root " + ("agent text " * 200) + "</multi_agent_role>"
        custom_dev = "Project rule: always preserve GPL-3.0-only."
        big_exec_desc = (
            "Run JavaScript code with await tools.exec_command(...).\n"
            + ("filler doc line\n" * 600)
            + "### `apply_patch`\nfreeform\n### `exec_command`\nshell\n### `write_stdin`\nstdin\n"
        )
        big_cua_desc = (
            "Control native apps or browsers on the user's computer by reading or operating UI. "
            + ("Verbose API cookbook paragraph. " * 250)
            + "TAIL_ONLY_MARKER_SHOULD_BE_DROPPED"
        )
        cfg = AgentConfig(allowed=frozenset({"exec", "wait", "mcp__cua_repl__js"}))
        body = {
            "model": "gpt-6.2-astra",
            "store": False,
            "tool_choice": "auto",
            "tools": [
                {
                    "type": "function",
                    "name": "exec",
                    "description": big_exec_desc,
                    "parameters": {
                        "type": "object",
                        "properties": {"input": {"type": "string"}},
                        "required": ["input"],
                        "additionalProperties": False,
                    },
                },
                {
                    "type": "function",
                    "name": "mcp__cua_repl__js",
                    "description": big_cua_desc,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "code": {"type": "string", "description": "JS code to run. " + ("extra doc " * 40)},
                        },
                        "required": ["code"],
                        "additionalProperties": False,
                    },
                },
            ],
            "input": [
                {"role": "developer", "content": [{"type": "input_text", "text": big_base}]},
                {"role": "developer", "content": [{"type": "input_text", "text": big_skills}, {"type": "input_text", "text": big_perms}]},
                {"role": "developer", "content": [{"type": "input_text", "text": big_multi}]},
                {"role": "developer", "content": [{"type": "input_text", "text": custom_dev}]},
                {"role": "user", "content": [{"type": "input_text", "text": "看看我这项目里有什么？"}]},
            ],
        }
        compact_call = prepare_agent(body, cfg, CallJournal(), "owner", desktop=True)
        full_call = prepare_agent(
            {**body, "prompt_cache_key": "non-desktop"}, cfg, CallJournal(), "owner", desktop=False
        )
        # History and catalog cryptographic identities stay identical.
        self.assertEqual(compact_call.agent_turn[1].digest, full_call.agent_turn[1].digest)
        self.assertEqual(compact_call.agent_turn[2].catalog_id, full_call.agent_turn[2].catalog_id)
        # Prompt shrinks dramatically (<6 KB vs >50 KB) while retaining custom dev rule, user ask, and schemas.
        self.assertGreater(len(full_call.agent_prompt.encode("utf-8")), 50000)
        self.assertLess(len(compact_call.agent_prompt.encode("utf-8")), 6000)
        self.assertNotIn("<permissions instructions>", compact_call.agent_prompt)
        self.assertNotIn("TAIL_ONLY_MARKER_SHOULD_BE_DROPPED", compact_call.agent_prompt)
        self.assertIn("Control native apps or browsers", compact_call.agent_prompt)
        self.assertIn('"required":["code"]', compact_call.agent_prompt)
        self.assertIn(custom_dev, compact_call.agent_prompt)
        self.assertIn("看看我这项目里有什么？", compact_call.agent_prompt)
        self.assertIn("apply_patch", compact_call.agent_prompt)
        self.assertIn("exec_command", compact_call.agent_prompt)
        self.assertIn(compact_call.id, compact_call.agent_prompt)
        self.assertIn(compact_call.agent_turn[2].catalog_id, compact_call.agent_prompt)
        self.assertIn("ALL_TOOLS", compact_call.agent_prompt)

    def test_magpie_flattened_tools_allowed_while_encrypted_still_rejected(self):
        """Plaintext Magpie-flattened Codex tools validate; any encrypted:true schema fails closed."""
        from windowbridge.api.tool_catalog import build_catalog
        from windowbridge.responses_protocol import Invalid

        allow = frozenset({
            "exec", "wait", "list_agent_models", "send_message_to_user_async",
            "clock__sleep", "collaboration__list_agents", "collaboration__wait_agent",
            "collaboration__interrupt_agent", "collaboration__spawn_agent",
            "collaboration__send_message", "collaboration__followup_task", "web_search",
            "mcp__cua_repl__js", "mcp__cua_repl__js_reset",
        })
        plain_tools = [
            {"type": "function", "name": "exec", "strict": False, "parameters": {"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"], "additionalProperties": False}},
            {"type": "function", "name": "wait", "strict": False, "parameters": {"type": "object", "properties": {"cell_id": {"type": "string"}}, "required": ["cell_id"], "additionalProperties": False}},
            {"type": "function", "name": "list_agent_models", "strict": False, "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
            {"type": "function", "name": "collaboration__list_agents", "strict": False, "parameters": {"type": "object", "properties": {"path_prefix": {"type": "string"}}, "additionalProperties": False}},
            {"type": "function", "name": "collaboration__wait_agent", "strict": False, "parameters": {"type": "object", "properties": {"timeout_ms": {"type": "number"}}, "additionalProperties": False}},
            {"type": "function", "name": "collaboration__interrupt_agent", "strict": False, "parameters": {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"], "additionalProperties": False}},
            {"type": "function", "name": "collaboration__spawn_agent", "strict": False, "parameters": {"type": "object", "properties": {"task_name": {"type": "string"}, "message": {"type": "string"}}, "required": ["task_name", "message"], "additionalProperties": False}},
            {"type": "function", "name": "collaboration__send_message", "strict": False, "parameters": {"type": "object", "properties": {"target": {"type": "string"}, "message": {"type": "string"}}, "required": ["target", "message"], "additionalProperties": False}},
            {"type": "function", "name": "collaboration__followup_task", "strict": False, "parameters": {"type": "object", "properties": {"target": {"type": "string"}, "message": {"type": "string"}}, "required": ["target", "message"], "additionalProperties": False}},
            {"type": "function", "name": "web_search", "strict": False, "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
            {"type": "function", "name": "mcp__cua_repl__js", "strict": False, "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}},
            {"type": "function", "name": "mcp__cua_repl__js_reset", "strict": False, "parameters": {"type": "object", "properties": {}}},
        ]
        cat = build_catalog({"tools": plain_tools, "tool_choice": "auto"}, allowed=allow)
        self.assertEqual(len(cat.entries), 12)
        self.assertEqual(cat.excluded, ())

        # Even if allowlisted, any schema carrying encrypted:true MUST still fail closed.
        enc_tool = {
            "type": "function",
            "name": "collaboration__spawn_agent",
            "strict": False,
            "parameters": {
                "type": "object",
                "properties": {"task_name": {"type": "string"}, "message": {"type": "string", "encrypted": True}},
                "required": ["task_name", "message"],
                "additionalProperties": False,
            },
        }
        with self.assertRaises(Invalid) as ctx:
            build_catalog({"tools": [enc_tool], "tool_choice": "auto"}, allowed=allow)
        self.assertEqual(ctx.exception.code, "unsupported_protected_tool_schema")


if __name__ == "__main__":
    unittest.main()
