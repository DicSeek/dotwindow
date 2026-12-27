"""Loopback-only tests for the desktop API switch. No live service or profile."""

import http.client
import json
import socket
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tests.test_native_ws_extensions import (
    _ws_handshake,
    _ws_recv_frame,
    _ws_send_frame,
)
from windowbridge.api.bridge import complete
from windowbridge.api.http import _emit_agent_meta, start_native
from windowbridge.responses_protocol import MODEL

TOKEN = "fixture-" + "T" * 40
AUTH = {"Authorization": "Bearer " + TOKEN}


class ApiListenerTests(unittest.TestCase):
    def setUp(self):
        self.server, self.pending = start_native(0, TOKEN, websocket=True)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.address = self.server.server_address

    def connection(self):
        conn = http.client.HTTPConnection(*self.address, timeout=3)
        self.addCleanup(conn.close)
        return conn

    def models(self, conn, expected=200):
        conn.request("GET", "/v1/models", headers=AUTH)
        response = conn.getresponse()
        body = json.loads(response.read())
        self.assertEqual(response.status, expected)
        if expected == 503:
            self.assertEqual(body["error"]["code"], "api_disabled")
            self.assertEqual(response.getheader("x-should-retry"), "false")
        else:
            self.assertIn(MODEL, [model["id"] for model in body["data"]])

    def test_release_port_and_retry_failed_bind_without_resetting_pause(self):
        self.assertTrue(self.server.enabled)
        self.pending.accepting = False
        self.server.set_enabled(False)
        self.server.set_enabled(False)
        with socket.socket() as other:
            other.bind(self.address)
            other.listen()
            with self.assertRaises(OSError):
                self.server.set_enabled(True)
            self.assertFalse(self.server.enabled)
            self.assertFalse(self.pending.closed)
        self.server.set_enabled(True)
        self.server.set_enabled(True)
        self.assertEqual(self.server.server_address, self.address)
        self.assertTrue(self.server.enabled)
        self.assertFalse(self.pending.accepting)
        self.models(self.connection())

    def test_keepalive_cannot_submit_to_retired_listener_even_after_reopen(self):
        first, second = self.connection(), self.connection()
        self.models(first)
        self.models(second)
        self.server.set_enabled(False)
        self.models(first, 503)
        self.server.set_enabled(True)
        self.models(second, 503)
        self.models(self.connection())

    def test_old_websocket_rejects_new_turns_and_cancellations(self):
        ws, head, _ = _ws_handshake(self.server.server_port, extra_headers=AUTH)
        self.addCleanup(ws.close)
        self.assertIn("101 Switching Protocols", head)
        self.server.set_enabled(False)
        for enabled in (False, True):
            self.server.set_enabled(enabled)
            for event in (
                {"type": "response.create", "model": MODEL, "input": "fixture"},
                {"type": "response.cancel", "response_id": "resp_fixture"},
            ):
                _ws_send_frame(ws, 1, json.dumps(event).encode())
                payload = json.loads(_ws_recv_frame(ws)[2])
                self.assertEqual(payload["error"]["code"], "api_disabled")
        self.assertEqual(self.pending.queue_snapshot()["queued_total"], 0)

    def test_request_body_finished_after_disable_is_not_admitted(self):
        body = json.dumps({"model": MODEL, "input": "fixture"}).encode()
        reading = threading.Event()
        handler = self.server.RequestHandlerClass
        read_body = handler.read_body

        def observe(*args, **kwargs):
            reading.set()
            return read_body(*args, **kwargs)

        conn = self.connection()
        with patch.object(handler, "read_body", observe):
            conn.putrequest("POST", "/v1/responses")
            conn.putheader("Authorization", AUTH["Authorization"])
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders()
            self.assertTrue(reading.wait(3))
            self.server.set_enabled(False)
            conn.send(body)
            response = conn.getresponse()
            self.assertEqual(response.status, 503)
            self.assertEqual(json.loads(response.read())["error"]["code"], "api_disabled")
        self.assertEqual(self.pending.queue_snapshot()["queued_total"], 0)

    def test_already_queued_work_completes_and_returns_while_disabled(self):
        admitted = threading.Event()
        self.pending.wake = admitted.set
        conn = self.connection()
        conn.request("POST", "/v1/responses", json.dumps({"model": MODEL, "input": "fixture"}),
                     {**AUTH, "Content-Type": "application/json"})
        self.assertTrue(admitted.wait(3))
        self.server.set_enabled(False)
        call, lane = self.pending.get_for({"A": "gen"})
        self.assertTrue(self.pending.dispatch(call))
        self.pending.sent(call)
        self.pending.taken(call)
        call.route = (lane, "gen", call.native_lease.mid)
        call.finish(200, complete(call, "ok"))
        self.pending.acknowledge(call)
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.read())["output"][0]["content"][0]["text"], "ok")
        self.assertFalse(self.server.enabled)

    def test_exit_while_disabled_closes_runtime_once(self):
        self.server.set_enabled(False)
        self.server.shutdown()
        self.assertFalse(self.pending.closed)
        self.server.server_close()
        self.assertTrue(self.pending.closed)
        with self.assertRaises(OSError):
            self.server.set_enabled(True)
        self.assertFalse(self.server.enabled)

    def test_agent_metadata_still_logged_without_a_console(self):
        with TemporaryDirectory() as root, patch("sys.stderr", None):
            log = self.pending.log_agent_meta_path = Path(root) / "agent.log"
            _emit_agent_meta(self.pending, "fixture\n")
            self.assertEqual(log.read_text(encoding="utf-8"), "fixture\n")
