"""Capacity boundaries across send, Dot single-turn budget, and local receipt read."""

from __future__ import annotations

import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from windowbridge.api.agent_history import CallJournal
from windowbridge.api.agent_turn import AgentConfig, prepare_agent
from windowbridge.api.capacity import (
    CapacityError,
    LaneCapacity,
    MAX_CHANNEL_READ_BYTES,
    parse_dot_message_budget,
)
from windowbridge.api.project_route import envelope, prepare
from windowbridge.api.runtime import NativeRuntime
from windowbridge.api.workspace_controller import NativeController
from windowbridge.children import choices
from windowbridge.conversations import Channel
from windowbridge.responses_protocol import ADVANCED_TEXT_MAX, LEGACY_TEXT_MAX

TOOLS = [{
    "type": "namespace",
    "name": "functions",
    "tools": [{"type": "custom", "name": "exec"}],
}]


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self._pos = 0
        self.status = status
        self.will_close = True
        self.length = len(body)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, n=-1):
        if n < 0:
            chunk = self._body[self._pos :]
        else:
            chunk = self._body[self._pos : self._pos + n]
        self._pos += len(chunk)
        self.length = max(0, len(self._body) - self._pos)
        return chunk

    def isclosed(self):
        return self._pos >= len(self._body)


class CapacityTests(unittest.TestCase):
    def test_three_capacity_segments_are_distinct(self):
        legacy = LaneCapacity.from_state({"stage": "idle"})
        self.assertFalse(legacy.advanced_text)
        self.assertEqual(legacy.send_text_max, LEGACY_TEXT_MAX)
        self.assertEqual(legacy.dot_message_max, LEGACY_TEXT_MAX)
        self.assertEqual(legacy.reply_max, LEGACY_TEXT_MAX)
        self.assertEqual(legacy.reply_instruction(), "")

        advanced = LaneCapacity.from_state(
            {
                "apiTextVersion": 1,
                "apiTextMaxBytes": ADVANCED_TEXT_MAX,
                "apiEnvelopeMaxBytes": 732_032,
                "imageVersion": 1,
                "replyPartsVersion": 1,
                "maxPartBytes": 16_384,
                "maxReplyBytes": 262_144,
            },
            reply_parts=True,
            dot_message_max=64_000,
        )
        self.assertTrue(advanced.advanced_text)
        self.assertEqual(advanced.send_text_max, ADVANCED_TEXT_MAX)
        self.assertEqual(advanced.dot_message_max, 64_000)
        self.assertTrue(advanced.reply_parts)
        self.assertEqual(advanced.reply_single_max, 12_000)
        self.assertEqual(advanced.reply_part_max, 16_384)
        self.assertEqual(advanced.reply_max, 262_144)
        self.assertIn("bridge_reply_part", advanced.reply_instruction())

        with self.assertRaises(CapacityError) as dot_err:
            advanced.check_outbound("x" * 64_001)
        self.assertEqual(dot_err.exception.code, "dot_message_budget_exceeded")

        with self.assertRaises(CapacityError) as lane_err:
            legacy.check_outbound("x" * 12_001)
        self.assertEqual(lane_err.exception.code, "lane_send_limit_exceeded")

        with self.assertRaises(CapacityError) as img_err:
            legacy.check_outbound("ok", photos=("/9j/AAAA",))
        self.assertEqual(img_err.exception.code, "unsupported_capacity")

    def test_parse_dot_message_budget_validates_bounds(self):
        self.assertIsNone(parse_dot_message_budget({}))
        self.assertEqual(parse_dot_message_budget({"DOTWINDOW_API_DOT_MESSAGE_MAX": "48000"}), 48000)
        for bad in ("abc", "11999", "720001", "-1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_dot_message_budget({"DOTWINDOW_API_DOT_MESSAGE_MAX": bad})

    def test_project_route_exceeds_legacy_12kb_on_advanced_lane_but_fails_closed_on_legacy(self):
        journal = CallJournal()
        big_task = "检查并修复以下大段上下文：\n" + ("行内容测试 " * 1200)
        self.assertGreater(len(big_task.encode("utf-8")), 12_000)

        def make_call():
            call = prepare_agent(
                {
                    "model": "gpt-6.2-astra",
                    "input": big_task,
                    "store": False,
                    "prompt_cache_key": "cap-project",
                    "tools": TOOLS,
                },
                AgentConfig(frozenset({"functions.exec"})),
                journal,
                "owner",
                candidates=(("A", "gen"),),
            )
            call.astra_child = {
                "alias": "fixture",
                "model": "gpt-6.2-astra",
                "effort": choices("gpt-6.2-astra")[0],
            }
            return prepare(call)

        # Direct envelope() uses ADVANCED_TEXT_MAX by default instead of 12000.
        direct_call = make_call()
        wrapped = envelope(direct_call, "mid-1")
        self.assertGreater(len(wrapped.encode("utf-8")), 12_000)

        # NativeController drives PROJECT_V2 cleanly on advanced lane and sends apiTextVersion=1.
        sent = []

        def fake_task(lane, kind, fn):
            sent.append((lane, kind, fn))

        adv_state = {
            "stage": "idle",
            "generation": "gen",
            "apiTextVersion": 1,
            "apiTextMaxBytes": ADVANCED_TEXT_MAX,
            "apiEnvelopeMaxBytes": 732_032,
            "replyPartsVersion": 1,
            "maxPartBytes": 16_384,
            "maxReplyBytes": 262_144,
        }
        window = SimpleNamespace(
            states={"A": adv_state},
            verified=lambda lane: lane == "A",
            available=lambda lane, native=True: lane == "A",
            task=fake_task,
            busy={},
        )
        rt = NativeRuntime(lanes=("A",))
        self.addCleanup(rt.close)
        ctl = NativeController(window, rt, ("A",), auto_approve=True, reply_parts=True)
        call = make_call()
        rt.admit(call, owner="owner", operation="responses", digest="a" * 64)
        work = rt.get_for({"A": "gen"})
        ctl._drive(*work)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][:2], ("A", "send"))
        self.assertIn("bridge_reply_part", call.text)
        self.assertGreater(len(call.text.encode("utf-8")), 12_000)

        # Legacy 12KB lane fails closed cleanly with HTTP 413 without crashing.
        legacy_window = SimpleNamespace(
            states={"A": {"stage": "idle", "generation": "gen"}},
            verified=lambda lane: lane == "A",
            available=lambda lane, native=True: lane == "A",
            task=Mock(),
            busy={},
        )
        rt2 = NativeRuntime(lanes=("A",))
        self.addCleanup(rt2.close)
        ctl2 = NativeController(legacy_window, rt2, ("A",), auto_approve=True)
        call2 = make_call()
        rt2.admit(call2, owner="owner", operation="responses", digest="b" * 64)
        work2 = rt2.get_for({"A": "gen"})
        ctl2._drive(*work2)
        status, err = call2.reply.result(timeout=1)
        self.assertEqual(status, 413)
        self.assertEqual(err["error"]["code"], "context_length_exceeded")
        legacy_window.task.assert_not_called()

        # Dot single-turn message budget lower than Worker limit fails with dot_message_budget_exceeded.
        rt3 = NativeRuntime(lanes=("A",))
        self.addCleanup(rt3.close)
        ctl3 = NativeController(window, rt3, ("A",), auto_approve=True, dot_message_max=14_000)
        call3 = make_call()
        rt3.admit(call3, owner="owner", operation="responses", digest="c" * 64)
        work3 = rt3.get_for({"A": "gen"})
        ctl3._drive(*work3)
        status3, err3 = call3.reply.result(timeout=1)
        self.assertEqual(status3, 413)
        self.assertEqual(err3["error"]["code"], "dot_message_budget_exceeded")

    def test_channel_receipt_reader_handles_escaped_16kb_fragment_and_bounds_oversize(self):
        channel = Channel("A")
        # 16,384 ASCII control bytes JSON-escape to 98,304 bytes + envelope (~98.5 KB),
        # and a larger 150 KB negotiated status/reply body exceeds the old 100 KB limit.
        large_payload = json.dumps(
            {"lane": "A", "stage": "answered", "answer": "x" * 150_000}
        ).encode("utf-8")
        self.assertGreater(len(large_payload), 100_000)
        self.assertLess(len(large_payload), MAX_CHANNEL_READ_BYTES)

        conn = SimpleNamespace(
            sock=None,
            request=lambda *_a, **_kw: None,
            getresponse=lambda: FakeResponse(large_payload),
        )
        out = channel.exchange(conn, b"{}", {})
        self.assertEqual(len(out["answer"]), 150_000)

        oversize = json.dumps(
            {"lane": "A", "answer": "x" * (MAX_CHANNEL_READ_BYTES + 10)}
        ).encode("utf-8")
        conn_big = SimpleNamespace(
            sock=None,
            request=lambda *_a, **_kw: None,
            getresponse=lambda: FakeResponse(oversize),
        )
        with self.assertRaises(ValueError):
            channel.exchange(conn_big, b"{}", {})


if __name__ == "__main__":
    unittest.main()
