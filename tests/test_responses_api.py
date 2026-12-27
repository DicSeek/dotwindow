import http.client
import json
import os
import time
import unittest
from threading import Thread
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from windowbridge.responses_api import Call, MODEL, parse, start
from windowbridge.workspace import QApplication, History, QMessageBox, Window


class ResponsesTest(unittest.TestCase):
    def test_payload_validation(self):
        self.assertEqual(parse({"model": MODEL, "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
        ]}), "hi")
        for rejected in ({"stream": True}, {"tools": []}, {"input": "PROJECT_V2"},
                         {"model": "different"}, {"input": [{"role": "system", "content": "hi"}]}):
            with self.assertRaises(ValueError):
                parse({"model": MODEL, "input": "hi", **rejected})

    def test_http_and_native_confirmation_round_trip(self):
        app = QApplication.instance() or QApplication([])
        history = History(":memory:")
        self.addCleanup(history.db.close)
        window = Window(history, True)
        self.addCleanup(window.close)
        for lane in "AB":
            window.apply_state(lane, {"generation": "g" + lane, "stage": "idle",
                                     "sessionBound": True, "passes": 2,
                                     "expires": time.time() * 1000 + 60000})
        window.select("A")
        window.api_turn = None
        tok = "a" * 43
        server, pending = start(0, tok)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(method, path, obj=None, auth=True):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                headers = {"Content-Type": "application/json"}
                if auth:
                    headers["Authorization"] = "Bearer " + tok
                conn.request(method, path, None if obj is None else json.dumps(obj), headers)
                res = conn.getresponse()
                return res.status, json.loads(res.read())
            finally:
                conn.close()

        self.assertEqual(request("GET", "/v1/models", auth=False)[0], 401)
        self.assertEqual(request("GET", "/v1/models")[1]["data"][0]["id"], MODEL)
        self.assertEqual(request("POST", "/v1/responses", {"model": MODEL, "input": "hi", "stream": True})[0], 400)
        seen = []
        client = Thread(target=lambda: seen.append(request("POST", "/v1/responses", {"model": MODEL, "input": "hello"})))
        client.start()
        with (patch.object(window, "isActiveWindow", return_value=True),
              patch.object(window, "task") as task,
              patch.object(QMessageBox, "exec", return_value=QMessageBox.Yes)):
            end = time.monotonic() + 3
            while pending.empty() and time.monotonic() < end:
                app.processEvents()
                time.sleep(0.01)
            self.assertFalse(pending.empty())
            window.review_response_request(pending, "A")
            self.assertEqual(task.call_args.args[:2], ("A", "send"))
            lane, gen, mid, call = window.api_turn
            self.assertEqual((lane, gen), ("A", "gA"))
            self.assertFalse(call.reply.done())
            window.complete_api_turn("B", gen, mid, answer="wrong")
            self.assertFalse(call.reply.done())
            answer = {"generation": gen, "mid": mid, "stage": "answered",
                      "kind": "send", "answer": "mock backend reply", "seen": False}
            window.apply_state("A", answer)
            self.assertEqual(task.call_args.args[:2], ("A", "ack"))
        client.join(5)
        self.assertFalse(client.is_alive())
        self.assertEqual(seen[0][0], 200)
        self.assertEqual(seen[0][1]["output"][0]["content"][0]["text"], "mock backend reply")

        declined = Call("do not send")
        pending.put(declined)
        window.states["A"].update(
            stage="idle", seen=True, sessionBound=True, passes=2,
            expires=time.time() * 1000 + 60000,
        )
        window.busy.pop("A", None)
        window.select("A")
        with (patch.object(window, "isActiveWindow", return_value=True),
              patch.object(window, "task") as task,
              patch.object(QMessageBox, "exec", return_value=QMessageBox.No)):
            window.review_response_request(pending, "A")
            task.assert_not_called()
        self.assertEqual(declined.reply.result()[0], 403, declined.reply.result())
