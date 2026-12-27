"""Acceptance at the local HTTP + desktop boundary; never contacts a Dot or runs client tools."""

import copy
import http.client
import json
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from windowbridge.responses_api import MODEL, start
from windowbridge.workspace import History, QApplication, QMessageBox, Window

TOKEN = "T" * 48  # Synthetic bearer used by this ephemeral listener only.
SESSION = "1" * 32
FIXTURE = {
    "type": "function",
    "name": "dotwindow_fixture",
    "strict": True,
    "parameters": {
        "type": "object",
        "properties": {"value": {"type": "string", "enum": ["fixture"]}},
        "required": ["value"],
        "additionalProperties": False,
    },
}


def fixture_request():
    return {
        "model": MODEL,
        "input": "Use the inert test fixture.",
        "tools": [copy.deepcopy(FIXTURE)],
        "tool_choice": {"type": "function", "name": FIXTURE["name"]},
        "parallel_tool_calls": False,
    }


def fixture_reply(call, value="fixture"):
    return json.dumps(
        {
            "type": "dotwindow.fixture_call.v1",
            "request_id": call.id,
            "name": FIXTURE["name"],
            "arguments": {"value": value},
        }
    )


def continuation(response):
    return {
        "model": MODEL,
        "previous_response_id": response["id"],
        "input": [
            {
                "type": "function_call_output",
                "call_id": response["output"][0]["call_id"],
                "output": "fixture-ok",
            }
        ],
    }


def events(raw):
    result = []
    for frame in raw.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(
            line[5:].lstrip(" ")
            for line in frame.splitlines()
            if line.startswith("data:")
        )
        if data and data != "[DONE]":
            event = json.loads(data)
            names = [
                line[6:].strip()
                for line in frame.splitlines()
                if line.startswith("event:")
            ]
            if names and names != [event["type"]]:
                raise AssertionError(
                    f"SSE event line and JSON type differ: {names}, {event['type']}"
                )
            result.append(event)
    return result


class ProposalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        history = History(":memory:")
        self.addCleanup(history.db.close)
        self.window = Window(history, offline=True)
        self.addCleanup(self.window.close)
        self.window.api_turn = None
        for lane in "AB":
            self.window.apply_state(lane, self.ready(lane))
        self.window.select("A")

        # Execute only the transport callback, whose request function is replaced
        # with a recorder. This checks exactly what would have left the desktop.
        self.transport = self.enterContext(patch("windowbridge.workspace.request"))
        self.enterContext(
            patch.object(self.window, "task", side_effect=lambda lane, op, fn: fn())
        )
        self.enterContext(
            patch.object(self.window, "isActiveWindow", return_value=True)
        )
        self.review = Mock(return_value=QMessageBox.Yes)

        def review_dialog(dialog):
            return self.review(
                dialog.detailedText(),
                dialog.defaultButton() == dialog.button(QMessageBox.No),
            )

        self.enterContext(patch.object(QMessageBox, "exec", new=review_dialog))
        self.project = self.enterContext(
            patch(
                "windowbridge.agents.project",
                side_effect=AssertionError("unexpected project tool"),
            )
        )
        self.addCleanup(self.project.assert_not_called)

        self.server, self.pending = start(0, TOKEN, compat=True)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.worker.shutdown)

    @staticmethod
    def ready(lane):
        return {
            "generation": "g" + lane,
            "stage": "idle",
            "sessionBound": True,
            "passes": 2,
            "expires": time.time() * 1000 + 60000,
        }

    def post(self, body, session=SESSION):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=4
        )
        try:
            headers = {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + TOKEN,
            }
            if session is not None:
                headers["X-DotWindow-Session"] = session
            conn.request("POST", "/v1/responses", json.dumps(body), headers)
            res = conn.getresponse()
            value = res.read().decode("utf-8")
            media = res.getheader("Content-Type", "").split(";")[0]
            return (
                res.status,
                media,
                events(value) if media == "text/event-stream" else json.loads(value),
            )
        finally:
            conn.close()

    def begin(self, body):
        job = self.worker.submit(self.post, body)
        end = time.monotonic() + 2
        while self.pending.empty() and not job.done() and time.monotonic() < end:
            time.sleep(0.005)
        self.assertFalse(
            self.pending.empty(), job.result() if job.done() else "never queued"
        )
        return job

    def approve(self, body):
        job = self.begin(body)
        before = self.review.call_count
        self.window.review_response_request(self.pending, "A")
        self.assertEqual(self.review.call_count, before + 1)
        turn = self.window.api_turn
        self.assertIsNotNone(turn)
        self.assertEqual(turn[:2], ("A", "gA"))
        sent = self.transport.call_args
        self.assertEqual(self.review.call_args.args, (sent.kwargs["text"], True))
        self.assertEqual(sent.args, ("A", "send"))
        self.assertEqual((sent.kwargs["generation"], sent.kwargs["mid"]), turn[1:3])
        return job, turn

    def answer(self, turn, text, *, acknowledge=True):
        lane, gen, mid, _ = turn
        receipt = {
            **self.ready(lane),
            "generation": gen,
            "mid": mid,
            "stage": "answered",
            "kind": "send",
            "answer": text,
            "seen": False,
        }
        self.window.apply_state(lane, receipt)
        self.assertEqual(self.transport.call_args.args, (lane, "ack"))
        # Mimic the mock bridge's ack readback, keeping its last generation/mid.
        if acknowledge:
            self.window.apply_state(lane, {**receipt, "seen": True})

    def reject_before_queue(self, body, session=SESSION):
        before = self.transport.call_count
        status, media, data = self.post(body, session)
        self.assertTrue(400 <= status < 500, (status, data))
        self.assertEqual(media, "application/json")
        self.assertTrue(data["error"]["code"])
        self.assertTrue(self.pending.empty())
        self.assertEqual(self.transport.call_count, before)

    def assert_stream(self, result, terminal):
        status, media, stream = result
        self.assertEqual((status, media), (200, "text/event-stream"))
        names = [e["type"] for e in stream]
        self.assertEqual(names[0], "response.created")
        self.assertEqual(names[-1], "response." + terminal)
        self.assertEqual(
            sum(
                n in ("response.completed", "response.failed", "response.incomplete")
                for n in names
            ),
            1,
        )
        self.assertEqual(stream[0]["response"]["id"], stream[-1]["response"]["id"])
        self.assertEqual(stream[0]["response"]["status"], "in_progress")
        self.assertEqual(stream[-1]["response"]["status"], terminal)
        sequence = [e["sequence_number"] for e in stream]
        self.assertEqual(sequence, sorted(set(sequence)))
        return stream

    def test_direct_text_correlates_lane_generation_and_message(self):
        job, turn = self.approve({"model": MODEL, "input": "A simple question."})
        lane, gen, mid, call = turn
        for other in (("B", gen, mid), (lane, "other", mid), (lane, gen, "other")):
            self.window.complete_api_turn(*other, answer="unrelated answer")
            self.assertFalse(call.reply.done())
        # Plain text that happens to be JSON is never implicitly promoted.
        text = fixture_reply(call)
        self.answer(turn, text)
        status, _, result = job.result(5)
        self.assertEqual(status, 200)
        self.assertEqual(result["output"][0]["type"], "message")
        self.assertEqual(result["output"][0]["content"][0]["text"], text)

    def test_text_stream_with_one_whole_dot_reply(self):
        job, turn = self.approve(
            {"model": MODEL, "input": "One answer.", "stream": True}
        )
        text = "This arrived together.\nSecond line."
        self.answer(turn, text)
        stream = self.assert_stream(job.result(5), "completed")
        names = [e["type"] for e in stream]
        self.assertLess(
            names.index("response.output_item.added"),
            names.index("response.output_item.done"),
        )
        self.assertLess(
            names.index("response.output_item.done"), names.index("response.completed")
        )
        deltas = [
            e["delta"] for e in stream if e["type"] == "response.output_text.delta"
        ]
        self.assertIn(deltas, ([], [text]))
        final = stream[-1]["response"]["output"][0]
        done = stream[names.index("response.output_item.done")]["item"]
        self.assertEqual((done["id"], done["content"]), (final["id"], final["content"]))
        self.assertEqual(final["content"][0]["text"], text)

    def open_stream(self, body):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=4
        )
        self.addCleanup(conn.close)
        conn.request(
            "POST",
            "/v1/responses",
            json.dumps(body),
            {"Content-Type": "application/json", "Authorization": "Bearer " + TOKEN},
        )
        res = conn.getresponse()
        self.addCleanup(res.close)
        self.assertEqual(
            (res.status, res.getheader("Content-Type").split(";")[0]),
            (200, "text/event-stream"),
        )
        # This must arrive while the desktop is still waiting for consent.
        head = []
        while True:
            line = res.readline()
            self.assertTrue(line, "premature EOF before first event")
            head.append(line)
            if not line.strip() and events(b"".join(head).decode("utf-8")):
                break
        first = events(b"".join(head).decode("utf-8"))
        self.assertEqual([e["type"] for e in first], ["response.created"])
        return conn, res, first

    def test_sse_decline_never_forwards(self):
        self.review.return_value = QMessageBox.No
        _, res, first = self.open_stream(
            {"model": MODEL, "input": "Declined.", "stream": True}
        )
        # Creating the stream didn't grant approval.
        self.review.assert_not_called()
        self.transport.assert_not_called()
        end = time.monotonic() + 2
        while self.pending.empty() and time.monotonic() < end:
            time.sleep(0.005)
        self.window.review_response_request(self.pending, "A")
        self.review.assert_called_once()
        self.transport.assert_not_called()
        all_events = first + events(res.read().decode("utf-8"))
        stream = self.assert_stream((200, "text/event-stream", all_events), "failed")
        err = stream[-1]["response"]["error"]
        self.assertEqual(err["code"], "server_error")
        self.assertIn("approval_declined", err["message"])
        self.assertFalse(any(e["type"].startswith("response.output") for e in stream))

    def test_disconnected_client_loses_pending_consent(self):
        conn, res, _ = self.open_stream(
            {"model": MODEL, "input": "Client left.", "stream": True}
        )
        call = self.pending.get(timeout=2)
        res.close()
        conn.close()
        end = time.monotonic() + 2
        while call.live() and time.monotonic() < end:
            time.sleep(0.005)
        self.assertFalse(call.live())
        self.pending.put_nowait(call)
        self.window.review_response_request(self.pending, "A")
        self.review.assert_not_called()
        self.transport.assert_not_called()

    def test_pending_stream_deadline_never_forwards(self):
        job = self.begin({"model": MODEL, "input": "Expired.", "stream": True})
        # Advance only this request's deadline; don't sleep through the production budget.
        call = self.pending.get_nowait()
        call.deadline = time.monotonic() - 1
        self.pending.put_nowait(call)
        self.window.review_response_request(self.pending, "A")
        stream = self.assert_stream(job.result(5), "failed")
        self.assertTrue(stream[-1]["response"]["error"]["code"])
        self.review.assert_not_called()
        self.transport.assert_not_called()

    def test_bridge_ending_is_not_a_successful_answer(self):
        job, turn = self.approve(
            {"model": MODEL, "input": "Interrupted.", "stream": True}
        )
        lane, gen, mid, _ = turn
        self.window.apply_state(
            lane,
            {
                **self.ready(lane),
                "generation": gen,
                "mid": mid,
                "stage": "timed_out",
                "kind": "send",
            },
        )
        self.assert_stream(job.result(5), "failed")
        self.assertEqual(
            sum(c.args == ("A", "send") for c in self.transport.call_args_list), 1
        )

    def test_background_auto_approval_round_trip(self):
        self.window.api_auto_approve = True
        self.window.isActiveWindow.return_value = False
        job = self.begin(fixture_request())
        self.window.review_response_request(self.pending, "A")
        turn = self.window.api_turn
        self.answer(turn, fixture_reply(turn[-1]))
        status, _, first = job.result(5)
        self.assertEqual(status, 200)
        job = self.begin(continuation(first))
        self.window.review_response_request(self.pending, "A")
        self.answer(self.window.api_turn, "ok")
        self.assertEqual(job.result(5)[0], 200)
        self.review.assert_not_called()

    def test_fixture_call_and_approved_claim_once(self):
        job, turn = self.approve({**fixture_request(), "stream": True})
        self.answer(turn, fixture_reply(turn[-1]))
        stream = self.assert_stream(job.result(5), "completed")
        names = [e["type"] for e in stream]
        a, d = (
            names.index("response.output_item.added"),
            names.index("response.output_item.done"),
        )
        self.assertLess(a, d)
        self.assertNotIn("response.output_text.delta", names)
        first = stream[-1]["response"]
        self.assertEqual(stream[d]["item"], first["output"][0])
        self.assertEqual(stream[a]["item"]["id"], stream[d]["item"]["id"])
        self.assertEqual(len(first["output"]), 1)
        item = first["output"][0]
        self.assertEqual(
            (item["type"], item["name"]), ("function_call", "dotwindow_fixture")
        )
        self.assertEqual(json.loads(item["arguments"]), {"value": "fixture"})
        self.assertTrue(item["call_id"])
        result = continuation(first)
        other = item["call_id"][:-1] + ("0" if item["call_id"][-1] != "0" else "1")
        for changed in ({"call_id": other}, {"output": "not-fixture-ok"}):
            wrong = copy.deepcopy(result)
            wrong["input"][0].update(changed)
            self.reject_before_queue(wrong)
        self.reject_before_queue({**result, "previous_response_id": "resp_" + "0" * 32})
        self.reject_before_queue(result, session="2" * 32)
        # The client supplies a literal fixture value; neither side executes a tool.
        second_job, second_turn = self.approve(result)
        self.assertEqual(self.review.call_count, 2)
        self.answer(second_turn, "The client supplied fixture-ok.")
        status, _, final = second_job.result(5)
        self.assertEqual(status, 200)
        self.assertEqual(
            final["output"][0]["content"][0]["text"], "The client supplied fixture-ok."
        )
        self.reject_before_queue(result)
        self.assertEqual(
            sum(c.args == ("A", "send") for c in self.transport.call_args_list), 2
        )

    def test_immediate_fixture_result_waits_for_its_parent_ack(self):
        first_job, turn = self.approve(fixture_request())
        self.answer(turn, fixture_reply(turn[-1]), acknowledge=False)
        status, _, first = first_job.result(5)
        self.assertEqual(status, 200)
        job = self.begin(continuation(first))
        before = self.transport.call_count

        # A client needn't know that the desktop's acknowledgment is still pending.
        self.window.review_response_request(self.pending, "A")
        self.assertEqual(self.pending.qsize(), 1)
        self.window.busy["A"] = "ack"
        self.window.apply_state("A", {**self.window.states["A"], "seen": True})
        self.window.review_response_request(self.pending, "A")
        self.assertEqual(self.pending.qsize(), 1)
        self.assertEqual(self.review.call_count, 1)
        self.assertEqual(self.transport.call_count, before)

        self.window.busy.pop("A")
        self.window.review_response_request(self.pending, "A")
        self.assertTrue(self.pending.empty())
        self.assertEqual(self.review.call_count, 2)
        self.assertEqual(self.transport.call_count, before + 1)
        self.assertEqual(self.transport.call_args.args, ("A", "send"))
        self.answer(self.window.api_turn, "Accepted the one fixture result.")
        status, _, final = job.result(5)
        self.assertEqual(status, 200)
        self.assertEqual(
            final["output"][0]["content"][0]["text"], "Accepted the one fixture result."
        )

    def test_fixture_continuation_decline_never_forwards(self):
        job, turn = self.approve(fixture_request())
        self.answer(turn, fixture_reply(turn[-1]))
        status, _, first = job.result(5)
        self.assertEqual(status, 200)
        self.review.return_value = QMessageBox.No
        job = self.begin(continuation(first))
        before = self.transport.call_count
        self.window.review_response_request(self.pending, "A")
        status, _, result = job.result(5)
        self.assertEqual((status, result["error"]["code"]), (403, "approval_declined"))
        self.assertEqual(self.review.call_count, 2)
        self.assertEqual(self.transport.call_count, before)

    def test_expired_continuation_never_reaches_desktop(self):
        job, turn = self.approve(fixture_request())
        self.answer(turn, fixture_reply(turn[-1]))
        status, _, first = job.result(5)
        self.assertEqual(status, 200)
        # Advance only the ephemeral ledger clock, not Qt, sockets, or call deadlines.
        with patch("windowbridge.responses_protocol.time") as clock:
            clock.monotonic.return_value = time.monotonic() + 301
            self.reject_before_queue(continuation(first))
        self.assertEqual(self.review.call_count, 1)

    def test_rebound_lane_cannot_continue_an_old_fixture(self):
        self.assert_route_change_rejected({"generation": "rebound"})

    def test_different_parent_message_cannot_continue_an_old_fixture(self):
        self.assert_route_change_rejected({"mid": "another-parent-message"})

    def assert_route_change_rejected(self, change):
        job, turn = self.approve(fixture_request())
        self.answer(turn, fixture_reply(turn[-1]))
        status, _, first = job.result(5)
        self.assertEqual(status, 200)
        self.window.apply_state("A", {**self.ready("A"), **change})
        before = self.transport.call_count
        job = self.worker.submit(self.post, continuation(first))
        end = time.monotonic() + 2
        while self.pending.empty() and not job.done() and time.monotonic() < end:
            time.sleep(0.005)
        if not self.pending.empty():
            self.window.review_response_request(self.pending, "A")
        status, _, result = job.result(5)
        self.assertTrue(400 <= status < 500, result)
        self.assertEqual(self.transport.call_count, before)

    def test_fixture_schema_and_ticket_are_explicit(self):
        wrong_schema = fixture_request()
        wrong_schema["tools"][0]["parameters"]["additionalProperties"] = True
        self.reject_before_queue(wrong_schema)
        extra = fixture_request()
        extra["tools"].append({**copy.deepcopy(FIXTURE), "name": "other_fixture"})
        self.reject_before_queue(extra)
        self.reject_before_queue(fixture_request(), session=None)
        self.review.assert_not_called()
        self.transport.assert_not_called()

    def test_stock_like_role_and_tool_profile_is_not_silently_forwarded(self):
        # Synthetic shape only: this is not a Codex CLI integration test.
        request = {
            "model": MODEL,
            "stream": True,
            "tool_choice": "auto",
            "input": [
                {
                    "role": role,
                    "content": [{"type": "input_text", "text": "fixture context"}],
                }
                for role in ("developer", "developer", "user", "user")
            ],
            "tools": [
                {"type": "namespace", "name": "message_user", "tools": []},
                {
                    "type": "function",
                    "name": "view_image",
                    "parameters": {"type": "object"},
                },
            ],
        }
        self.reject_before_queue(request)
        self.review.assert_not_called()
        self.transport.assert_not_called()

    def test_invalid_dot_arguments_are_not_promoted(self):
        job, turn = self.approve(fixture_request())
        self.answer(turn, fixture_reply(turn[-1], value="other"))
        status, _, result = job.result(5)
        self.assertGreaterEqual(status, 400)
        self.assertIn("error", result)
        self.assertNotIn("output", result)


if __name__ == "__main__":
    unittest.main()
