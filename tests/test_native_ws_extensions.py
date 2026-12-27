"""Tests for pure-stdlib RFC 6455 WebSocket Mode and LocalExtensions / loopback adapters."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from windowbridge.api.extensions import (
    ExtensionError,
    LocalAdapterConfig,
    LocalExtensions,
)
from windowbridge.api.files import Files
from windowbridge.api.ledger import Ledger, ResourceError
from windowbridge.api.ws import (
    WS_GUID,
    compute_accept_key,
    handle_responses_ws,
    is_websocket_upgrade,
)


def _multipart_single(name: str, filename: str, data: bytes, ctype: str = "application/octet-stream"):
    boundary = "----dwexttest9876"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return body, f"multipart/form-data; boundary={boundary}"


def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes, *, masked: bool = True, fin: bool = True):
    b0 = (0x80 if fin else 0x00) | opcode
    length = len(payload)
    mask_bit = 0x80 if masked else 0x00
    header = bytearray([b0])
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))
    if masked:
        mask = b"\x37\xfa\x21\x3d"
        header.extend(mask)
        masked_payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        sock.sendall(bytes(header) + masked_payload)
    else:
        sock.sendall(bytes(header) + payload)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("Socket closed early")
        buf.extend(chunk)
    return bytes(buf)


def _ws_recv_frame(sock: socket.socket) -> tuple[bool, int, bytes]:
    b0, b1 = _recv_exact(sock, 2)
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    if b1 & 0x80:
        raise AssertionError("Server frame must not be masked")
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
    payload = _recv_exact(sock, length) if length else b""
    return fin, opcode, payload


def _ws_handshake(port: int, path: str = "/v1/responses", extra_headers: dict[str, str] | None = None):
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    headers = {
        "Host": f"127.0.0.1:{port}",
        "Upgrade": "websocket",
        "Connection": "Upgrade",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": key,
    }
    if extra_headers:
        headers.update(extra_headers)
    raw_req = f"GET {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(raw_req.encode("ascii"))
    resp = bytearray()
    while b"\r\n\r\n" not in resp:
        chunk = sock.recv(4096)
        if not chunk:
            break
        resp.extend(chunk)
    head, _rest = bytes(resp).split(b"\r\n\r\n", 1)
    return sock, head.decode("ascii"), key


class NativeWebSocketLifecycleTests(unittest.TestCase):
    def setUp(self):
        from windowbridge.api.http import start_native

        token = "test-only-" + "N" * 40
        srv, self.pending = start_native(0, token, websocket=True, progressive_parts=True)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.sock, head, _ = _ws_handshake(srv.server_port, extra_headers={"Authorization": "Bearer " + token})
        self.addCleanup(self.sock.close)
        self.assertIn("101 Switching Protocols", head)
        _ws_send_frame(self.sock, 1, json.dumps({
            "type": "response.create", "model": "dot-window", "input": "fixture",
        }).encode())
        events = [self.receive() for _ in range(4)]
        self.rid = events[0]["response"]["id"]
        self.assertEqual(events[-1]["type"], "response.content_part.added")

    def receive(self):
        return json.loads(_ws_recv_frame(self.sock)[2])

    def test_close_while_waiting_never_dispatches(self):
        self.assertEqual(self.pending.queue_snapshot()["queued_total"], 1)
        _ws_send_frame(self.sock, 8, b"")
        self.assertEqual(_ws_recv_frame(self.sock)[1], 8)
        end = time.monotonic() + 2
        while self.pending.queue_snapshot()["queued_total"] and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(self.pending.queue_snapshot()["queued_total"], 0)
        self.assertIsNone(self.pending.get_for({"A": "g"}))
        self.assertEqual(self.pending.status(self.pending.owner_scope, self.rid)["stage"], "cancelled")

    def test_active_cancel_requires_current_response_and_keeps_route_until_confirmed(self):
        call, _ = self.pending.get_for({"A": "g"})
        self.pending.dispatch(call)
        call.route = ("A", "g", call.native_lease.mid)
        self.pending.taken(call)
        for rid, code in (("resp_unrelated", "not_found"), (self.rid, "response_cancel_requested")):
            _ws_send_frame(self.sock, 1, json.dumps({"type": "response.cancel", "response_id": rid}).encode())
            self.assertEqual(self.receive()["error"]["code"], code)
        self.assertTrue(call.cancel_requested)
        self.assertTrue(self.pending.held_leases())
        self.assertTrue(self.pending.confirm_cancel(*call.route))
        self.assertFalse(self.pending.held_leases())
        self.assertEqual(self.pending.status(self.pending.owner_scope, self.rid)["stage"], "cancelled")
        terminal = self.receive()
        self.assertEqual((terminal["type"], terminal["code"]), ("error", "response_cancelled"))


class ResponsesWebSocketTests(unittest.TestCase):
    def _start_ws_server(self, *, max_frame_bytes=16384):
        cancelled = []

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            request_id = "req_ws_test"

            def log_message(self, *_args):
                pass

            def do_GET(self):
                def on_create(payload, send_event):
                    model = payload.get("model", "dot-window")
                    send_event({"type": "response.created", "model": model})
                    send_event({"type": "response.completed", "model": model, "echo": payload.get("input")})

                def on_cancel(response_id):
                    cancelled.append(response_id)
                    return {"type": "error", "error": {"code": "response_cancelled", "message": response_id}}

                handle_responses_ws(
                    self,
                    on_create=on_create,
                    on_cancel=on_cancel,
                    max_frame_bytes=max_frame_bytes,
                )

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return srv.server_port, cancelled

    def test_header_helpers_and_rejections(self):
        self.assertTrue(is_websocket_upgrade({"Upgrade": "websocket", "Connection": "keep-alive, Upgrade"}))
        self.assertFalse(is_websocket_upgrade({"Upgrade": "h2c", "Connection": "Upgrade"}))
        port, _cancelled = self._start_ws_server()

        # Origin rejected 403.
        sock, head, _ = _ws_handshake(port, extra_headers={"Origin": "https://evil.example"})
        sock.close()
        self.assertIn("403", head.splitlines()[0])

        # Wrong Sec-WebSocket-Version rejected 426.
        sock, head, _ = _ws_handshake(port, extra_headers={"Sec-WebSocket-Version": "12"})
        sock.close()
        self.assertIn("426", head.splitlines()[0])

    def test_multiturn_create_cancel_ping_fragment_and_invalid_json(self):
        port, cancelled = self._start_ws_server()
        sock, head, key = _ws_handshake(port)
        self.addCleanup(sock.close)
        self.assertIn("101 Switching Protocols", head.splitlines()[0])
        expected_accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        self.assertEqual(compute_accept_key(key), expected_accept)
        self.assertIn(f"Sec-WebSocket-Accept: {expected_accept}", head)

        # Ping -> Pong.
        _ws_send_frame(sock, 0x9, b"ping!")
        fin, op, payload = _ws_recv_frame(sock)
        self.assertTrue(fin)
        self.assertEqual(op, 0xA)
        self.assertEqual(payload, b"ping!")

        # Invalid JSON emits error frame and keeps socket alive.
        _ws_send_frame(sock, 0x1, b"{not-json")
        _, op, payload = _ws_recv_frame(sock)
        self.assertEqual(op, 0x1)
        self.assertEqual(json.loads(payload)["type"], "error")

        # Turn 1: nested response.create.
        _ws_send_frame(sock, 0x1, json.dumps({"type": "response.create", "response": {"input": "t1"}}).encode())
        e1 = json.loads(_ws_recv_frame(sock)[2])
        e2 = json.loads(_ws_recv_frame(sock)[2])
        self.assertEqual((e1["type"], e2["type"], e2["echo"]), ("response.created", "response.completed", "t1"))

        # Turn 2: fragmented flat response.create.
        msg = json.dumps({"type": "response.create", "input": "t2"}).encode()
        mid = len(msg) // 2
        _ws_send_frame(sock, 0x1, msg[:mid], fin=False)
        _ws_send_frame(sock, 0x0, msg[mid:], fin=True)
        e3 = json.loads(_ws_recv_frame(sock)[2])
        e4 = json.loads(_ws_recv_frame(sock)[2])
        self.assertEqual((e3["type"], e4["echo"]), ("response.created", "t2"))

        # response.cancel.
        _ws_send_frame(sock, 0x1, json.dumps({"type": "response.cancel", "response_id": "resp_123"}).encode())
        ec = json.loads(_ws_recv_frame(sock)[2])
        self.assertEqual(ec["error"]["code"], "response_cancelled")
        self.assertEqual(cancelled, ["resp_123"])

        # Clean close.
        _ws_send_frame(sock, 0x8, struct.pack("!H", 1000))
        _, op, payload = _ws_recv_frame(sock)
        self.assertEqual(op, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1000)

    def test_unmasked_binary_and_oversize_rejected_with_rfc_close_codes(self):
        port, _ = self._start_ws_server(max_frame_bytes=64)

        s1, _, _ = _ws_handshake(port)
        _ws_send_frame(s1, 0x1, b"{}", masked=False)
        _, op, payload = _ws_recv_frame(s1)
        s1.close()
        self.assertEqual(op, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1002)

        s2, _, _ = _ws_handshake(port)
        _ws_send_frame(s2, 0x2, b"\x01\x02", masked=True)
        _, op, payload = _ws_recv_frame(s2)
        s2.close()
        self.assertEqual(op, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1003)

        s3, _, _ = _ws_handshake(port)
        _ws_send_frame(s3, 0x1, b"a" * 100, masked=True)
        _, op, payload = _ws_recv_frame(s3)
        s3.close()
        self.assertEqual(op, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1009)


class LocalExtensionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Ledger(Path(self.tmp.name) / "ledger.sqlite3")
        self.files = Files(Path(self.tmp.name) / "files.sqlite3")
        self.ext = None

    def tearDown(self):
        if self.ext is not None:
            self.ext.close(wait=True)

    def run_batch(self, inputs, runner):
        self.ext = LocalExtensions(self.ledger, self.files, run_generation=runner)
        raw = "\r\n".join(json.dumps({
            "custom_id": str(i), "method": "POST", "url": "/v1/responses", "body": {"input": text}
        }, ensure_ascii=False) for i, text in enumerate(inputs))
        batch_file = self.files.create("owner", "in.jsonl", "user_data", raw.encode())
        _, batch, _ = self.ext.dispatch("owner", "POST", "/v1/batches", {
            "input_file_id": batch_file["id"], "endpoint": "/v1/responses", "completion_window": "24h",
        })
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            _, current, _ = self.ext.dispatch("owner", "GET", "/v1/batches/" + batch["id"])
            if current["status"] in {"completed", "failed", "cancelled"}:
                return current
            time.sleep(0.01)
        self.fail("batch never reached a terminal status")

    def test_jsonl_keeps_unicode_line_separators_inside_strings(self):
        values = ["甲\u2028乙\u2029丙\u0085end", "another line"]
        runner = Mock(side_effect=lambda _owner, _endpoint, body: {"text": body["input"]})
        result = self.run_batch(values, runner)
        self.assertEqual(result["request_counts"], {"total": 2, "completed": 2, "failed": 0})
        rows = self.files.contents("owner", result["output_file_id"]).splitlines()
        self.assertEqual([json.loads(line)["response"]["body"]["text"] for line in rows], values)

    def test_batch_stops_at_file_limit_and_preserves_earlier_rows(self):
        runner = Mock(return_value={"text": "答" * 200})
        with patch("windowbridge.api.extensions.MAX_FILE", 1024):
            result = self.run_batch(["one", "two", "three"], runner)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errors"]["data"][0]["code"], "output_storage_error")
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(result["request_counts"], {"total": 3, "completed": 1, "failed": 1})
        first = self.files.contents("owner", result["output_file_id"])
        self.assertLessEqual(len(first), 1024)
        self.assertEqual(json.loads(first)["custom_id"], "0")

    def test_batch_invalid_generation_output_and_unexpected_errors_are_isolated(self):
        runner = Mock(side_effect=[{"invalid": float("nan")}, RuntimeError("private canary"), {"ok": True}])
        result = self.run_batch(["one", "two", "three"], runner)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["request_counts"], {"total": 3, "completed": 1, "failed": 2})
        errors = self.files.contents("owner", result["error_file_id"])
        self.assertNotIn(b"private canary", errors)
        self.assertEqual([json.loads(row)["error"]["code"] for row in errors.splitlines()],
                         ["invalid_backend_reply", "batch_execution_error"])
        self.assertTrue(json.loads(self.files.contents("owner", result["output_file_id"]))["response"]["body"]["ok"])

    def _start_upload(self, owner="owner"):
        _, upload, _ = self.ext.dispatch(owner, "POST", "/v1/uploads", {
            "filename": "hello.txt", "purpose": "user_data", "bytes": 5, "mime_type": "text/plain",
        })
        base = f"/v1/uploads/{upload['id']}"
        raw, ct = _multipart_single("data", "part", b"hello")
        _, part, _ = self.ext.dispatch(owner, "POST", base + "/parts", raw, ct)
        return base, upload, {"part_ids": [part["id"]]}

    def test_expired_upload_commits_cleanup_even_when_a_write_is_rejected(self):
        now = [1000000]
        self.ledger.clock = lambda: now[0]
        self.ext = LocalExtensions(self.ledger, self.files, clock=self.ledger.clock)
        for action in ("parts", "cancel", "complete"):
            with self.subTest(action=action):
                base, upload, parts = self._start_upload()
                raw, ct = _multipart_single("data", "part", b"hello")
                with self.ledger.transaction() as db:
                    expiry = db.execute("SELECT expires FROM records WHERE kind='upload_part_v1'").fetchone()[0]
                    self.assertEqual(expiry, upload["expires_at"])
                    # Also exercise cleanup of chunks left by a pre-upgrade upload.
                    db.execute("UPDATE records SET expires=expires+1000 WHERE kind='upload_part_v1'")
                now[0] = upload["expires_at"]
                with self.assertRaises(ExtensionError) as refused:
                    body = {"cancel": {}, "parts": raw, "complete": parts}[action]
                    self.ext.dispatch("owner", "POST", base + "/" + action, body, ct)
                self.assertEqual(refused.exception.code, "upload_expired")
                with self.ledger.transaction() as db:
                    doc = self.ledger.get(db, "owner", "upload_v1", upload["id"])
                    self.assertEqual((doc["status"], doc["parts"]), ("expired", {}))
                    self.assertFalse(self.ledger.keys(db, "owner", "upload_part_v1"))
                self.assertEqual(self.ext.dispatch("owner", "GET", base)[1]["status"], "expired")

    def test_failed_upload_commit_rolls_back_only_its_new_file_and_can_retry(self):
        self.ext = LocalExtensions(self.ledger, self.files)
        before = self.files.create("owner", "before.txt", "user_data", b"keep")
        base, _, parts = self._start_upload()
        with patch.object(self.ledger, "put", side_effect=ResourceError(507, "storage_full", "full")):
            with self.assertRaises(ResourceError):
                self.ext.dispatch("owner", "POST", base + "/complete", parts)
        self.assertEqual([r["id"] for r in self.files.list("owner")["data"]], [before["id"]])
        result = self.ext.dispatch("owner", "POST", base + "/complete", parts)[1]
        self.assertEqual(self.files.contents("owner", result["file"]["id"]), b"hello")

    def test_automatic_chunking_indexes_the_tail_or_rejects_explicit_overflow(self):
        self.ext = LocalExtensions(self.ledger, self.files)
        data = b"sample " * 145000 + b"finalmarker"
        fid = self.files.create("owner", "long.txt", "user_data", data)["id"]
        path = "/v1/vector_stores"
        _, store, _ = self.ext.dispatch("owner", "POST", path, {"file_ids": [fid]})
        _, hits, _ = self.ext.dispatch("owner", "POST", f"{path}/{store['id']}/search", {"query": "finalmarker"})
        self.assertTrue(hits["data"])
        self.assertTrue(hits["data"][0]["content"][0]["text"].endswith("finalmarker"))
        with self.assertRaises(ExtensionError) as refused:
            self.ext.dispatch("owner", "POST", path, {
                "file_ids": [fid],
                "chunking_strategy": {"type": "static", "static": {
                    "max_chunk_size_tokens": 100, "chunk_overlap_tokens": 0,
                }},
            })
        self.assertEqual((refused.exception.status, refused.exception.code), (413, "too_many_chunks"))
        self.assertEqual(len(self.ext.dispatch("owner", "GET", path)[1]["data"]), 1)

    def test_local_store_expiry_tracks_search_and_reclaims_only_its_own_chunks(self):
        now = [1000000]
        self.ledger.clock = lambda: now[0]
        self.ext = LocalExtensions(self.ledger, self.files, clock=self.ledger.clock)
        fid = self.files.create("owner", "notes.txt", "user_data", b"topic words")["id"]
        path = "/v1/vector_stores"
        expiry = {"anchor": "last_active_at", "days": 1}
        _, store, _ = self.ext.dispatch("owner", "POST", path, {"expires_after": expiry, "file_ids": [fid]})
        other = self.ext.dispatch("owner", "POST", path, {"file_ids": [fid]})[1]
        base = f"{path}/{store['id']}"
        now[0] += 60
        _, hits, _ = self.ext.dispatch("owner", "POST", base + "/search", {"query": "topic"})
        self.assertTrue(hits["data"])
        latest = self.ext.dispatch("owner", "GET", base)[1]
        self.assertEqual((latest["last_active_at"], latest["expires_at"]), (now[0], now[0] + 86400))
        now[0] = store["expires_at"]
        self.assertTrue(self.ext.dispatch("owner", "GET", base + "/files")[1]["data"])
        now[0] = latest["expires_at"]
        with self.assertRaises(ResourceError) as expired:
            self.ext.dispatch("owner", "POST", base + "/search", {"query": "topic"})
        self.assertEqual(expired.exception.status, 404)
        self.assertEqual([d["id"] for d in self.ext.dispatch("owner", "GET", path)[1]["data"]], [other["id"]])
        with self.ledger.transaction() as db:
            self.assertEqual(self.ledger.keys(db, "owner", "vector_store_file_v1"), [f"{other['id']}:{fid}"])
        self.assertEqual(self.files.contents("owner", fid), b"topic words")

    def test_files_and_vector_store_share_the_local_retention_ceiling(self):
        now = [1000000]
        self.ledger.clock = lambda: now[0]
        self.ext = LocalExtensions(self.ledger, self.files, clock=self.ledger.clock)
        path = "/v1/vector_stores"
        _, store, _ = self.ext.dispatch("owner", "POST", path, {
            "expires_after": {"anchor": "last_active_at", "days": 365},
        })
        self.assertEqual(store["expires_at"], now[0] + self.ledger.ttl)
        now[0] += 600
        fid = self.files.create("owner", "sample.txt", "user_data", b"sample")["id"]
        self.ext.dispatch("owner", "POST", f"{path}/{store['id']}/files", {"file_id": fid})
        self.ext.dispatch("owner", "POST", f"{path}/{store['id']}", {"metadata": {"tag": "updated"}})
        self.assertEqual(self.ext.dispatch("owner", "GET", f"{path}/{store['id']}")[1]["expires_at"],
                         store["expires_at"])
        now[0] = store["expires_at"]
        with self.ledger.transaction() as db:
            self.assertFalse(self.ledger.keys(db, "owner", "vector_store_file_v1"))

    def test_vector_expiry_repaired_on_reopen_and_changed_only_for_current_owner(self):
        now = [1000000]
        self.ledger.clock = lambda: now[0]
        self.ext = LocalExtensions(self.ledger, self.files, clock=self.ledger.clock)
        path = "/v1/vector_stores"
        fid = self.files.create("owner", "hello.txt", "user_data", b"hello")['id']
        store = self.ext.dispatch("owner", "POST", path, {"file_ids": [fid]})[1]
        base = f"{path}/{store['id']}"
        policy = {"expires_after": {"anchor": "last_active_at", "days": 1}}
        old = self.ext.dispatch("owner", "POST", base, policy)[1]
        self.ext.close()
        with self.ledger.transaction() as db:
            # Older builds only saved expires_at inside the protected document.
            db.execute("UPDATE records SET expires=? WHERE owner='owner'", (now[0] + self.ledger.ttl,))
            self.ledger.put(db, "second", "vector_store_file_v1", f"{store['id']}:{fid}", {"keep": True})
        now[0] = old["expires_at"]
        self.ext = LocalExtensions(self.ledger, self.files, clock=self.ledger.clock)
        self.assertEqual(self.ext.dispatch("owner", "GET", path)[1]["data"], [])
        with self.ledger.transaction() as db:
            self.assertEqual(self.ledger.keys(db, "owner", "vector_store_file_v1"), [])
            self.assertTrue(self.ledger.get(db, "second", "vector_store_file_v1", f"{store['id']}:{fid}")["keep"])

    def test_invalid_file_identifiers_and_large_numeric_filters_are_client_errors(self):
        self.ext = LocalExtensions(self.ledger, self.files)
        path = "/v1/vector_stores"
        store = self.ext.dispatch("owner", "POST", path, {})[1]
        base = f"{path}/{store['id']}"
        for route, body in ((path, {"file_ids": [{}]}),
                            (base + "/search", {"query": "test", "ranking_options": {"score_threshold": 10**500}}),
                            (base + "/search", {"query": "test", "filters": {"key": "size", "type": "gt", "value": 10**500}}),
                            (base + "/files", {"attributes": {"number": 10**500}})):
            with self.subTest(route=route, fields=list(body)):
                with self.assertRaises(ExtensionError) as error:
                    self.ext.dispatch("owner", "POST", route, body)
                self.assertEqual(error.exception.status, 400)

    def test_uploads_batches_and_vector_stores_with_owner_isolation(self):
        def fake_gen(owner, endpoint, body):
            return 200, {"id": "resp_ok", "endpoint": endpoint, "input": body.get("input"), "owner": owner}

        self.ext = LocalExtensions(self.ledger, self.files, run_generation=fake_gen)

        # Uploads lifecycle.
        raw_content = b"hello world! " * 20
        st, up, _ = self.ext.dispatch(
            "owner-a",
            "POST",
            "/v1/uploads",
            {"filename": "notes.txt", "purpose": "user_data", "bytes": len(raw_content), "mime_type": "text/plain"},
        )
        self.assertEqual(st, 200)
        uid = up["id"]

        half = len(raw_content) // 2
        p1_body, p1_ct = _multipart_single("data", "part1", raw_content[:half])
        st, p1, _ = self.ext.dispatch("owner-a", "POST", f"/v1/uploads/{uid}/parts", p1_body, p1_ct)
        self.assertEqual(st, 200)
        p2_body, p2_ct = _multipart_single("data", "part2", raw_content[half:])
        st, p2, _ = self.ext.dispatch("owner-a", "POST", f"/v1/uploads/{uid}/parts", p2_body, p2_ct)
        self.assertEqual(st, 200)

        # Wrong MD5 rejected.
        with self.assertRaises(ExtensionError):
            self.ext.dispatch(
                "owner-a",
                "POST",
                f"/v1/uploads/{uid}/complete",
                {"part_ids": [p1["id"], p2["id"]], "md5": "0" * 32},
            )

        good_md5 = hashlib.md5(raw_content).hexdigest()
        st, done_up, _ = self.ext.dispatch(
            "owner-a",
            "POST",
            f"/v1/uploads/{uid}/complete",
            {"part_ids": [p1["id"], p2["id"]], "md5": good_md5},
        )
        self.assertEqual(st, 200)
        self.assertEqual(done_up["status"], "completed")
        fid = done_up["file"]["id"]
        self.assertEqual(self.files.contents("owner-a", fid), raw_content)

        # Upload cancel path.
        _, up2, _ = self.ext.dispatch(
            "owner-a",
            "POST",
            "/v1/uploads",
            {"filename": "cancel.txt", "purpose": "user_data", "bytes": 5, "mime_type": "text/plain"},
        )
        st, cancelled_up, _ = self.ext.dispatch("owner-a", "POST", f"/v1/uploads/{up2['id']}/cancel", {})
        self.assertEqual(st, 200)
        self.assertEqual(cancelled_up["status"], "cancelled")

        # Batches JSONL execution.
        jsonl = "\n".join(
            [
                json.dumps({"custom_id": "r1", "method": "POST", "url": "/v1/responses", "body": {"model": "dot-window", "input": "one"}}),
                json.dumps({"custom_id": "r2", "method": "POST", "url": "/v1/responses", "body": {"model": "dot-window", "input": "two"}}),
            ]
        ).encode("utf-8")
        batch_file = self.files.create("owner-a", "in.jsonl", "user_data", jsonl)
        st, batch, _ = self.ext.dispatch(
            "owner-a",
            "POST",
            "/v1/batches",
            {"input_file_id": batch_file["id"], "endpoint": "/v1/responses", "completion_window": "24h"},
        )
        self.assertEqual(st, 200)
        bid = batch["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            _, cur, _ = self.ext.dispatch("owner-a", "GET", f"/v1/batches/{bid}")
            if cur["status"] == "completed":
                break
            time.sleep(0.02)
        self.assertEqual(cur["status"], "completed")
        self.assertEqual(cur["request_counts"]["completed"], 2)
        out_raw = self.files.contents("owner-a", cur["output_file_id"]).decode("utf-8")
        self.assertEqual(len(out_raw.strip().splitlines()), 2)

        # Vector Stores CRUD + BM25 search + cross-owner 404 isolation.
        doc_file = self.files.create(
            "owner-a",
            "guide.txt",
            "user_data",
            b"Quantum entanglement enables nonlocal correlation checks.\nLoopback adapters keep traffic local.",
        )
        st, vs, _ = self.ext.dispatch("owner-a", "POST", "/v1/vector_stores", {"name": "kb"})
        self.assertEqual(st, 200)
        vs_id = vs["id"]
        st, vsf, _ = self.ext.dispatch("owner-a", "POST", f"/v1/vector_stores/{vs_id}/files", {"file_id": doc_file["id"]})
        self.assertEqual(st, 200)
        self.assertEqual(vsf["status"], "completed")
        st, hits, hdrs = self.ext.dispatch(
            "owner-a", "POST", f"/v1/vector_stores/{vs_id}/search", {"query": "loopback traffic"}
        )
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("X-DotWindow-Search"), "local-lexical")
        self.assertGreaterEqual(len(hits["data"]), 1)
        self.assertIn("Loopback", hits["data"][0]["content"][0]["text"])

        # Cross-owner isolation.
        with self.assertRaises(Exception) as ctx:
            self.ext.dispatch("owner-b", "GET", f"/v1/vector_stores/{vs_id}")
        self.assertEqual(ctx.exception.status, 404)

    def test_loopback_adapter_ssrf_guard_forwarding_and_local_moderation(self):
        # Non-loopback URLs MUST be rejected.
        for bad_url in (
            "https://api.openai.com",
            "http://169.254.169.254",
            "http://example.com:8000",
            "file:///etc/passwd",
            "http://user:pass@127.0.0.1:9999",
        ):
            with self.assertRaises(ValueError, msg=bad_url):
                LocalAdapterConfig.from_env({"DOTWINDOW_API_EMBEDDINGS_URL": bad_url})

        # Start ephemeral loopback mock server.
        class _MockAdapter(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length) if length else b""
                if self.path == "/v1/embeddings":
                    payload = json.dumps({"object": "list", "data": [{"object": "embedding", "embedding": [0.1, 0.2], "index": 0}]}).encode()
                    ctype = "application/json"
                elif self.path == "/v1/audio/speech":
                    payload = b"ID3FAKEAUDIO"
                    ctype = "audio/mpeg"
                else:
                    payload = json.dumps({"text": "ok"}).encode()
                    ctype = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockAdapter)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        base = f"http://127.0.0.1:{srv.server_port}"

        cfg = LocalAdapterConfig.from_env(
            {
                "DOTWINDOW_API_EMBEDDINGS_URL": base,
                "DOTWINDOW_API_AUDIO_URL": base,
                "DOTWINDOW_API_LOCAL_MODERATION": "1",
            }
        )
        self.ext = LocalExtensions(self.ledger, self.files, adapters=cfg)

        st, emb, hdrs = self.ext.dispatch("owner-a", "POST", "/v1/embeddings", {"model": "local-emb", "input": "hi"})
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("X-DotWindow-Backend"), "local-adapter")
        self.assertEqual(emb["data"][0]["embedding"], [0.1, 0.2])

        st, audio, hdrs = self.ext.dispatch(
            "owner-a", "POST", "/v1/audio/speech", {"model": "tts-1", "input": "hi", "voice": "alloy"}
        )
        self.assertEqual(st, 200)
        self.assertEqual(audio, b"ID3FAKEAUDIO")
        self.assertEqual(hdrs.get("Content-Type"), "audio/mpeg")
        self.assertEqual(hdrs.get("X-DotWindow-Backend"), "local-adapter")

        st, mod, hdrs = self.ext.dispatch(
            "owner-a", "POST", "/v1/moderations", {"input": "leak " + "sk-" + "1234567890abcdefghij123456"}
        )
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("X-DotWindow-Moderation"), "local-rules")
        self.assertTrue(mod["results"][0]["flagged"])

        # Unconfigured adapter returns honest 501.
        ext_empty = LocalExtensions(self.ledger, self.files)
        self.addCleanup(ext_empty.close)
        st, err, _ = ext_empty.dispatch("owner-a", "POST", "/v1/embeddings", {"model": "x", "input": "hi"})
        self.assertEqual(st, 501)
        self.assertEqual(err["error"]["code"], "adapter_not_configured")


if __name__ == "__main__":
    unittest.main()
