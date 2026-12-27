import http.client
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from windowbridge.responses_api import start
from windowbridge.responses_protocol import Invalid


class AdvancedAdmission(unittest.TestCase):
    def test_authenticated_decoder_is_serial_and_releases_on_rejection(self):
        token = "a" * 43
        server, _ = start(0, token, sdk=True, advanced=True)
        attempted, release = Event(), Event()
        calls = []

        def decoder(obj, *, chat=False):
            calls.append((obj, chat))
            attempted.set()
            release.wait(2)
            raise Invalid("intentional rejection")

        def post():
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                conn.request("POST", "/v1/responses", json.dumps({"model": "dot-window", "input": "hi"}),
                             {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                resp = conn.getresponse()
                resp.read()
                return resp.status
            finally:
                conn.close()

        try:
            with (patch("windowbridge.responses_images.extract_images", side_effect=decoder),
                  ThreadPoolExecutor(max_workers=1) as pool):
                first = pool.submit(post)
                self.assertTrue(attempted.wait(2))
                self.assertEqual(post(), 429)
                self.assertEqual(len(calls), 1)
                release.set()
                self.assertEqual(first.result(3), 400)
                self.assertEqual(post(), 400)
                self.assertEqual(len(calls), 2)
        finally:
            server.shutdown()
            server.server_close()
