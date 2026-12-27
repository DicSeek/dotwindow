"""Optional original OpenAI SDK: lose the first reply AFTER local commit; SDK retries normally.

No model, paid API or remote network. The fault proxy and native HTTP server
both bind only to ephemeral loopback; one synthetic dispatcher returns text.
"""

import http.client
import json
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from windowbridge.api.bridge import complete
from windowbridge.api.http import start_native

try:
    import openai
except ImportError:
    openai = None


@unittest.skipIf(openai is None, "Optional original openai SDK not installed.")
class RealSDKRetry(unittest.TestCase):
    def test_default_sdk_retries_dropped_first_reply_without_second_dispatch(self):
        token = "test-local-credential-" + "z" * 48
        with tempfile.TemporaryDirectory() as td:
            native, pending = start_native(
                0,
                token,
                resource_path=Path(td) / "store.db",
                scheduler_path=Path(td) / "jobs.db",
            )
            stop = threading.Event()
            attempts = []
            sends = []
            faults = []

            def dispatcher():
                try:
                    while not stop.wait(0.003):
                        pair = pending.get_for({"A": "gen-fixture"})
                        if pair:
                            call, lane = pair
                            if not pending.dispatch(call):
                                continue
                            sends.append(call.native_lease.mid)
                            pending.sent(call)
                            call.route = (lane, "gen-fixture", call.native_lease.mid)
                            call.finish(200, complete(call, "retry fixture"))
                            pending.acknowledge(call)
                except Exception as exc:  # noqa: BLE001 -- captured in the main assertion
                    faults.append(repr(exc))

            worker = threading.Thread(target=dispatcher, daemon=True)
            worker.start()

            class Proxy(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_POST(self):
                    body = self.rfile.read(int(self.headers["Content-Length"]))
                    cn = http.client.HTTPConnection(
                        "127.0.0.1", native.server_port, timeout=5
                    )
                    try:
                        cn.request(
                            "POST",
                            self.path,
                            body,
                            headers={
                                "Authorization": "Bearer " + token,
                                "Content-Type": "application/json",
                                "Idempotency-Key": self.headers.get(
                                    "Idempotency-Key", ""
                                ),
                            },
                        )
                        resp = cn.getresponse()
                        raw = resp.read()
                        attempts.append(
                            (
                                self.headers.get("Idempotency-Key"),
                                resp.status,
                                json.loads(raw).get("id"),
                            )
                        )
                        if len(attempts) == 1:
                            # First write/commit already succeeded; simulate a real lost reply.
                            self.connection.shutdown(socket.SHUT_RDWR)
                            self.close_connection = True
                            return
                        self.send_response(resp.status)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                    finally:
                        cn.close()

            proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
            thread = threading.Thread(target=proxy.serve_forever, daemon=True)
            thread.start()
            try:
                with openai.OpenAI(
                    api_key=token,
                    base_url=f"http://127.0.0.1:{proxy.server_port}/v1",
                    http_client=openai.DefaultHttpxClient(trust_env=False),
                    timeout=6,
                ) as client:
                    # Intentionally DO NOT set max_retries: verify the library's defaults.
                    self.assertGreater(client.max_retries, 0)
                    reply = client.responses.create(
                        model="dot-window",
                        input="only a synthetic message",
                        store=True,
                        extra_headers={"Idempotency-Key": "stable-sdk-example"},
                    )
                    self.assertEqual(reply.output_text, "retry fixture")
                self.assertFalse(faults)
                self.assertEqual(len(sends), 1)
                self.assertEqual(attempts, [("stable-sdk-example", 200, reply.id)] * 2)
            finally:
                proxy.shutdown()
                proxy.server_close()
                stop.set()
                worker.join(2)
                native.shutdown()
                native.server_close()


if __name__ == "__main__":
    unittest.main()
