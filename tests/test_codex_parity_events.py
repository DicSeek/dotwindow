"""Codec acceptance: SDK events vs exact final response, no live Dot or tools."""

import json
import unittest
from copy import deepcopy
from types import SimpleNamespace

from windowbridge.api.response_events import final_events, response_frames
from windowbridge.responses_protocol import Invalid, response


def call(kind, n, raw, namespace=None, name="lookup"):
    key = "input" if kind == "custom_tool_call" else "arguments"
    item = {
        "type": kind,
        "id": f"item_{n}",
        "call_id": f"call_{n}",
        "status": "completed",
        "name": name,
    }
    item[key] = raw
    if namespace is not None:
        item["namespace"] = namespace
    return item


def envelope(*items, status="completed", err=None):
    request = SimpleNamespace(id="fixture_one", request=None, created_at=12345)
    return response(request, status, list(items), err)


class AgentWire(unittest.TestCase):
    def test_namespaces_multiline_and_batch_indices(self):
        payload = '样例 空格🧰\r\n\n\t"X"\\tail\n'
        raw = '{ "value" : "\\u96ea" }'
        a = call("function_call", 1, raw, "ns_one", "same")
        b = call("custom_tool_call", 2, payload, "ns_two", "same")
        obj = envelope(a, b)
        frames = response_frames(obj)
        labels = [t for t, _ in frames]
        self.assertEqual(
            labels,
            [
                "response.created",
                "response.in_progress",
                "response.output_item.added",
                "response.function_call_arguments.delta",
                "response.function_call_arguments.done",
                "response.output_item.done",
                "response.output_item.added",
                "response.custom_tool_call_input.delta",
                "response.custom_tool_call_input.done",
                "response.output_item.done",
                "response.completed",
            ],
        )
        self.assertEqual(frames[2][1]["item"]["arguments"], "")
        self.assertEqual(frames[6][1]["item"]["input"], "")
        for i, item, field in [(2, a, "arguments"), (6, b, "input")]:
            j = 0 if i == 2 else 1
            self.assertEqual(frames[i][1]["item"]["namespace"], item["namespace"])
            for index in (i + 1, i + 2):
                self.assertEqual(frames[index][1]["item_id"], item["id"])
                self.assertEqual(frames[index][1]["output_index"], j)
            self.assertEqual(frames[i + 1][1]["delta"], item[field])
            self.assertEqual(frames[i + 2][1][field], item[field])
            self.assertEqual(frames[i + 3][1]["item"], item)
        self.assertEqual(frames[-1][1]["response"], obj)
        self.assertEqual(tuple(frames[2:]), final_events(obj))

    def test_raw_text_not_actions_and_caller_mutation(self):
        marker = '{"type":"dotwindow.agent.proposal.v3","actions":[]}'
        part = {
            "type": "output_text",
            "text": marker,
            "annotations": [],
            "logprobs": [],
        }
        item = {
            "id": "msg_i",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [part],
        }
        frames = response_frames(envelope(item))
        frozen = deepcopy(frames)
        part["text"] = "changed"
        self.assertEqual(frozen, frames)
        self.assertEqual(frames[4][1]["delta"], marker)
        self.assertFalse(any("tool_call" in name for name, _ in frames))

    def test_invalid_late_item_no_prefix_even_when_first_is_valid(self):
        first = call("custom_tool_call", 1, "fresh", "a")
        second = call("function_call", 2, '{"a":1}', "b")
        for patch in (
            {"arguments": "[]"},
            {"arguments": '{"a":1,"a":2}'},
            {"id": "item_1"},
            {"call_id": "call_1"},
            {"call_id": "item_1"},
            {"input": "mix"},
            {"namespace": ["n", "s"]},
            {"arguments": "{ NaN }"},
            {"arguments": "\ud800"},
            {"status": "in_progress"},
            {"name": "ns.leaf"},
        ):
            with self.subTest(patch=patch):
                with self.assertRaises(Invalid) as ctx:
                    response_frames(envelope(first, {**second, **patch}))
                self.assertEqual(
                    (ctx.exception.status, ctx.exception.code),
                    (502, "invalid_backend_reply"),
                )

    def test_long_raw_custom_and_empty_input_are_not_trimmed(self):
        for payload in ("", "  \t ", "\n" * 4000 + "尾"):
            obj = envelope(call("custom_tool_call", 1, payload))
            frames = final_events(obj)
            self.assertEqual(frames[0][1]["item"]["input"], "")
            self.assertEqual(frames[1][1]["delta"], payload)
            self.assertEqual(frames[2][1]["input"], payload)
        with self.assertRaises(Invalid):
            final_events(envelope(call("custom_tool_call", 1, "字" * 240001)))

    def test_mutually_exclusive_terminal_and_no_cancelled_tool_output(self):
        for status, term, err in (
            (
                "failed",
                "response.failed",
                {"code": "server_error", "message": "fixture failure"},
            ),
            ("cancelled", "error", None),
            ("incomplete", "response.incomplete", None),
        ):
            with self.subTest(status=status):
                obj = envelope(status=status, err=err)
                frames = response_frames(obj)
                self.assertEqual(
                    [n for n, _ in frames],
                    ["response.created", "response.in_progress", term],
                )
                self.assertIsNone(frames[0][1]["response"]["error"])
                with self.assertRaises(Invalid):
                    final_events(
                        envelope(
                            call("custom_tool_call", 1, "text"), status=status, err=err
                        )
                    )
        with self.assertRaises(Invalid):
            final_events(envelope(status="queued"))
        with self.assertRaises(Invalid):
            final_events(envelope(status="failed"))
        with self.assertRaises(Invalid):
            final_events(envelope(err={"code": "server_error"}))

    def test_sdk_stream_parser_no_network(self):
        try:
            import httpx2 as httpx
            import openai
        except ImportError:
            self.skipTest("Optional pinned OpenAI SDK not installed")
        self.assertEqual(
            openai.__version__, "3.74.1", "Update contract deliberately for a new SDK"
        )
        raw = "字\r\n\t'untouched'\n"
        obj = envelope(
            call("custom_tool_call", 1, raw, "functions", "exec"),
            call("function_call", 2, '{"value":3}', "fixture", "echo"),
        )
        frames = response_frames(obj)
        wire = "".join(
            "event: "
            + kind
            + "\ndata: "
            + json.dumps(
                dict(type=kind, sequence_number=i, **data),
                allow_nan=False,
                ensure_ascii=False,
            )
            + "\n\n"
            for i, (kind, data) in enumerate(frames)
        ).encode()

        def respond(req):
            self.assertEqual(str(req.url), "http://127.0.0.1/v1/responses")
            return httpx.Response(
                200, headers={"Content-Type": "text/event-stream"}, content=wire
            )

        with openai.OpenAI(
            base_url="http://127.0.0.1/v1",
            api_key="fixture",
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(respond)),
        ) as client:
            events = list(
                client.responses.create(
                    model="dot-window", input="fixture", stream=True
                )
            )
        self.assertEqual([e.type for e in events], [n for n, _ in frames])
        self.assertEqual([e.sequence_number for e in events], list(range(len(frames))))
        end = events[-1].response
        self.assertEqual(
            (end.output[0].input, end.output[0].namespace, end.output[0].name),
            (raw, "functions", "exec"),
        )
        self.assertEqual(events[4].input, raw)
        self.assertEqual(end.output[1].arguments, '{"value":3}')
        self.assertEqual(end.output[1].namespace, "fixture")
        self.assertIsNone(end.usage)


if __name__ == "__main__":
    unittest.main()
