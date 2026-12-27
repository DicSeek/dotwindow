"""Progressive upstream reply-parts streaming tests across transport, capacity, and controller."""

from __future__ import annotations

import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from windowbridge import conversations
from windowbridge.api.capacity import LaneCapacity, capability_snapshot
from windowbridge.api.runtime import NativeRuntime
from windowbridge.api.workspace_controller import NativeController
from windowbridge.responses_api import Call
from windowbridge.responses_protocol import Request
from windowbridge.workspace import History, QApplication, Window


def _adv_state(lane="A", *, gen="gen-A", mid=None, stage="idle", seen=False, **extra):
    return {
        "lane": lane,
        "generation": gen,
        "stage": stage,
        "sessionBound": True,
        "passes": 2,
        "expires": 1000 * (time.time() + 3600),
        "mid": mid,
        "kind": "send",
        "seen": seen,
        "apiTextVersion": 1,
        "apiTextMaxBytes": 720_000,
        "apiEnvelopeMaxBytes": 732_032,
        "replyPartsVersion": 1,
        "maxPartBytes": 16_384,
        "maxReplyBytes": 262_144,
        **extra,
    }


class PartialTransportTests(unittest.TestCase):
    def setUp(self):
        self.chunks = ["第一段 ", "Second chunk 🚀", " third."]
        self.calls = []

    def _taken_state(self, count):
        return {
            "lane": "Y",
            "stage": "taken",
            "seen": False,
            "replyPartsVersion": 1,
            "generation": "GEN",
            "mid": "MID",
            "replyPartial": True,
            "replyPartCount": count,
            "replyPartialBytes": len("".join(self.chunks[:count]).encode("utf-8")),
        }

    def _backend(self, op, params):
        self.assertEqual(op, "reply_part")
        self.assertEqual(params["partial"], True)
        self.assertEqual((params["generation"], params["mid"]), ("GEN", "MID"))
        index = params["index"]
        self.calls.append(index)
        return {
            "lane": "Y",
            "generation": "GEN",
            "mid": "MID",
            "index": index,
            "final": False,
            "text": self.chunks[index],
        }

    def test_read_partial_parts_incremental_and_noop_cases(self):
        self.assertEqual(
            conversations.read_partial_parts("Y", {"stage": "taken"}, call=self._backend),
            [],
        )
        self.assertEqual(
            conversations.read_partial_parts(
                "Y", {"stage": "answered", "replyPartial": True}, call=self._backend
            ),
            [],
        )
        self.assertEqual(self.calls, [])

        first = conversations.read_partial_parts(
            "Y", self._taken_state(1), start_index=0, call=self._backend
        )
        self.assertEqual(first, [self.chunks[0]])
        self.assertEqual(self.calls, [0])

        # Re-reading at same watermark performs zero RPCs.
        self.assertEqual(
            conversations.read_partial_parts(
                "Y", self._taken_state(1), start_index=1, call=self._backend
            ),
            [],
        )
        self.assertEqual(self.calls, [0])

        # Incremental fetch reads only new parts 1..2 in exact order.
        rest = conversations.read_partial_parts(
            "Y", self._taken_state(3), start_index=1, call=self._backend
        )
        self.assertEqual(rest, [self.chunks[1], self.chunks[2]])
        self.assertEqual(self.calls, [0, 1, 2])

    def test_read_partial_parts_rejects_invalid_manifest_and_tampered_chunks(self):
        valid = self._taken_state(2)
        for bad_start in (-1, 32, True, "0"):
            with self.subTest(bad_start=bad_start), self.assertRaises(ValueError):
                conversations.read_partial_parts(
                    "Y", valid, start_index=bad_start, call=self._backend
                )
        # Regression: start_index > replyPartCount
        with self.assertRaises(ValueError):
            conversations.read_partial_parts(
                "Y", self._taken_state(1), start_index=2, call=self._backend
            )
        # Bad manifest fails before any backend call.
        for field, value in (
            ("replyPartsVersion", 2),
            ("seen", True),
            ("lane", "Z"),
            ("replyPartCount", 0),
            ("replyPartCount", 32),
            ("replyPartCount", True),
            ("replyPartialBytes", 0),
            ("replyPartialBytes", 262_144),
            ("generation", ""),
            ("mid", None),
        ):
            with self.subTest(manifest=field, value=value), self.assertRaises(ValueError):
                conversations.read_partial_parts(
                    "Y", {**valid, field: value}, start_index=0, call=self._backend
                )
        self.assertEqual(self.calls, [])

        # Bad returned fragment fields fail closed.
        for field, value in (
            ("lane", "Z"),
            ("generation", "OTHER"),
            ("mid", "OTHER"),
            ("index", 9),
            ("index", True),
            ("final", True),
            ("final", None),
            ("text", ""),
            ("text", "x" * 16_385),
            ("error", "reply_part_unavailable"),
        ):
            with self.subTest(fragment=field, value=value):
                def tampered(op, params, f=field, v=value):
                    row = self._backend(op, params)
                    return {**row, f: v} if params["index"] == 1 else row

                with self.assertRaises(ValueError):
                    conversations.read_partial_parts(
                        "Y", valid, start_index=0, call=tampered
                    )

        # Total byte count mismatch at start_index=0 fails closed.
        with self.assertRaises(ValueError):
            conversations.read_partial_parts(
                "Y",
                {**valid, "replyPartialBytes": valid["replyPartialBytes"] + 1},
                start_index=0,
                call=self._backend,
            )

    def test_batch_first_part_is_available_before_later_reads_with_exact_prefix_budget(self):
        state = self._taken_state(3)
        inline = self._backend("reply_part", {"generation": "GEN", "mid": "MID", "index": 0, "partial": True})
        state["replyBatch"] = [inline]
        self.calls.clear()
        batches = conversations.partial_batches("Y", state, call=self._backend)
        self.assertEqual(next(batches), self.chunks[:1])
        self.assertEqual(self.calls, [])
        self.assertEqual(list(batches), [[self.chunks[1]], [self.chunks[2]]])
        self.assertEqual(self.calls, [1, 2])
        with self.assertRaises(ValueError):
            list(conversations.partial_batches("Y", self._taken_state(2), start_index=1,
                                              prefix_bytes=2, call=self._backend))
        for bad in ([], [dict(inline, mid="wrong")], [inline, inline], [dict(inline, final=True)]):
            with self.assertRaises(ValueError):
                next(conversations.partial_batches("Y", dict(state, replyBatch=bad), call=self._backend))

    def test_request_status_preserves_taken_partial_and_reassembles_answered(self):
        taken = self._taken_state(1)
        answered = {
            "lane": "Y",
            "stage": "answered",
            "seen": False,
            "replyPartsVersion": 1,
            "generation": "GEN",
            "mid": "MID",
            "replyPartCount": 2,
            "replyTotalBytes": len(b"ab"),
        }

        def fake_call(op, fields):
            if op == "status":
                return state_to_return[0]
            if op == "reply_part":
                idx = fields["index"]
                return {
                    "lane": "Y",
                    "generation": "GEN",
                    "mid": "MID",
                    "index": idx,
                    "final": idx == 1,
                    "text": "ab"[idx],
                }
            raise AssertionError(op)

        channel = conversations._channels["Y"]
        with patch.object(channel, "call", side_effect=fake_call):
            state_to_return = [taken]
            out_taken = conversations.request("Y", "status")
            self.assertEqual(out_taken["stage"], "taken")
            self.assertTrue(out_taken["replyPartial"])
            self.assertNotIn("answer", out_taken)

            state_to_return = [answered]
            out_ans = conversations.request("Y", "status")
            self.assertEqual(out_ans["stage"], "answered")
            self.assertEqual(out_ans["answer"], "ab")

            # Forged non-taken stage without replyPartial=True still fails closed.
            state_to_return = [{**taken, "stage": "idle"}]
            with self.assertRaises(ValueError):
                conversations.request("Y", "status")


class CapacityProgressiveTests(unittest.TestCase):
    def test_capability_snapshot_and_reply_instruction_boundaries(self):
        adv = _adv_state()
        legacy = {"stage": "idle"}

        snap_default = capability_snapshot(adv, reply_parts=True)
        self.assertEqual(snap_default["streaming_mode"], "buffered")
        self.assertEqual(snap_default["upstream_token_streaming"], "unavailable")
        self.assertFalse(snap_default["reply_parts_is_streaming"])

        snap_prog = capability_snapshot(adv, reply_parts=True, progressive_parts=True)
        self.assertEqual(snap_prog["streaming_mode"], "progressive_parts")
        self.assertEqual(snap_prog["upstream_token_streaming"], "unavailable")
        self.assertFalse(snap_prog["reply_parts_is_streaming"])

        # Cannot claim progressive_parts without reply_parts opt-in or lane capability.
        self.assertEqual(
            capability_snapshot(adv, reply_parts=False, progressive_parts=True)["streaming_mode"],
            "buffered",
        )
        self.assertEqual(
            capability_snapshot(legacy, reply_parts=True, progressive_parts=True)["streaming_mode"],
            "buffered",
        )

        cap_adv = LaneCapacity.from_state(adv, reply_parts=True)
        base_instr = cap_adv.reply_instruction()
        prog_instr = cap_adv.reply_instruction(progressive=True)
        self.assertIn("bridge_reply_part", base_instr)
        self.assertIn("bridge_reply_part", prog_instr)
        self.assertNotEqual(base_instr, prog_instr)
        self.assertIn("JSON", prog_instr)
        self.assertEqual(LaneCapacity.from_state(legacy, reply_parts=True).reply_instruction(progressive=True), "")


class NativeControllerProgressiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _make_controller(self, *, progressive_parts=True, reply_parts=False, use_real_window=False):
        rt = NativeRuntime(lanes=("A",))
        self.addCleanup(rt.close)
        if use_real_window:
            history = History(":memory:")
            self.addCleanup(history.db.close)
            w = Window(history, offline=True)
            self.addCleanup(w.close)
            ctl = NativeController(
                w,
                rt,
                ("A",),
                auto_approve=True,
                reply_parts=reply_parts,
                progressive_parts=progressive_parts,
            )
            w.native_api = ctl
            w.apply_state("A", _adv_state("A"))
            return w, rt, ctl
        w = SimpleNamespace(
            states={"A": _adv_state("A")},
            verified=lambda lane: lane == "A",
            available=lambda lane, native=True: lane == "A",
            task=lambda lane, op, fn: fn(),
            busy={},
        )
        ctl = NativeController(
            w,
            rt,
            ("A",),
            auto_approve=True,
            reply_parts=reply_parts,
            progressive_parts=progressive_parts,
        )
        return w, rt, ctl

    def _admit_and_dispatch(self, rt, ctl, call):
        rt.admit(call, owner="owner", operation="responses", digest="d" * 64)
        work = rt.get_for({"A": "gen-A"})
        self.assertIsNotNone(work)
        ctl._drive(*work)
        return call.native_lease.mid

    def test_progressive_plain_text_streams_in_order_and_verifies_prefix_at_completion(self):
        w, rt, ctl = self._make_controller(progressive_parts=True)
        deltas = []
        call = Call("Explain streaming.", request=Request("Explain streaming.", stream=True))
        call.on_text_delta = deltas.append

        sent_sends = []
        parts_store = ["First section.\n", "Second section 🚀.\n", "Third section.\n"]

        def fake_request(lane, op="status", **kw):
            if op == "send":
                sent_sends.append(kw)
                return {"stage": "received", "mid": kw["mid"]}
            if op == "reply_part":
                self.assertTrue(kw.get("partial"))
                idx = kw["index"]
                return {
                    "lane": lane,
                    "generation": kw["generation"],
                    "mid": kw["mid"],
                    "index": idx,
                    "text": parts_store[idx],
                    "final": False,
                }
            if op == "ack":
                return {"ok": True}
            raise AssertionError((op, kw))

        with patch("windowbridge.workspace.request", side_effect=fake_request):
            mid = self._admit_and_dispatch(rt, ctl, call)
            self.assertEqual(len(sent_sends), 1)
            self.assertEqual(sent_sends[0]["apiTextVersion"], 1)
            self.assertEqual(sent_sends[0]["replyPartsVersion"], 1)
            self.assertIn("bridge_reply_part", sent_sends[0]["text"])
            self.assertEqual(call.streamed_part_index, 0)
            self.assertEqual(call.streamed_text, [])

            # Poll 1: 1 part committed -> emits part 0.
            s1 = _adv_state(
                "A",
                mid=mid,
                stage="taken",
                replyPartial=True,
                replyPartCount=1,
                replyPartialBytes=len(parts_store[0].encode("utf-8")),
            )
            w.states["A"] = s1
            ctl.state("A", s1)
            self.assertEqual(deltas, [parts_store[0]])
            self.assertEqual(call.streamed_part_index, 1)
            self.assertEqual(call.streamed_text, [parts_store[0]])

            # Poll 2: same count -> idempotent, zero duplicate deltas.
            ctl.state("A", s1)
            self.assertEqual(deltas, [parts_store[0]])
            self.assertEqual(call.streamed_part_index, 1)

            # Poll 3: count jumps to 3 -> emits parts 1 and 2 in exact order.
            s3 = _adv_state(
                "A",
                mid=mid,
                stage="taken",
                replyPartial=True,
                replyPartCount=3,
                replyPartialBytes=len("".join(parts_store[:3]).encode("utf-8")),
            )
            w.states["A"] = s3
            ctl.state("A", s3)
            self.assertEqual(deltas, parts_store)
            self.assertEqual(call.streamed_part_index, 3)
            self.assertEqual(call.streamed_text, parts_store)

            # Poll 4: answered with full text starting with streamed prefix -> 200, no duplicate delta.
            full_answer = "".join(parts_store) + "Final tail."
            ans = _adv_state("A", mid=mid, stage="answered", seen=False, answer=full_answer)
            w.states["A"] = ans
            ctl.state("A", ans)
            self.assertEqual(deltas, parts_store)
            status, obj = call.reply.result(timeout=1)
            self.assertEqual(status, 200)
            self.assertEqual(obj["output"][0]["content"][0]["text"], full_answer)

    def test_prefix_mismatch_at_answered_fails_closed_with_502(self):
        w, rt, ctl = self._make_controller(progressive_parts=True)
        deltas = []
        call = Call("Check prefix.", request=Request("Check prefix.", stream=True))
        call.on_text_delta = deltas.append

        def fake_request(lane, op="status", **kw):
            if op == "send":
                return {"stage": "received", "mid": kw["mid"]}
            if op == "reply_part":
                return {
                    "lane": lane,
                    "generation": kw["generation"],
                    "mid": kw["mid"],
                    "index": 0,
                    "text": "Trusted prefix ",
                    "final": False,
                }
            if op == "ack":
                return {"ok": True}
            return {}

        with patch("windowbridge.workspace.request", side_effect=fake_request):
            mid = self._admit_and_dispatch(rt, ctl, call)
            s1 = _adv_state(
                "A",
                mid=mid,
                stage="taken",
                replyPartial=True,
                replyPartCount=1,
                replyPartialBytes=len(b"Trusted prefix "),
            )
            w.states["A"] = s1
            ctl.state("A", s1)
            self.assertEqual(deltas, ["Trusted prefix "])

            bad_ans = _adv_state(
                "A", mid=mid, stage="answered", seen=False, answer="ALTERED text!"
            )
            w.states["A"] = bad_ans
            ctl.state("A", bad_ans)
            status, err = call.reply.result(timeout=1)
            self.assertEqual(status, 502)
            self.assertEqual(err["error"]["code"], "invalid_backend_reply")

    def test_non_monotonic_count_regression_fails_closed_with_502(self):
        w, rt, ctl = self._make_controller(progressive_parts=True)
        deltas = []
        call = Call("Monotonic test.", request=Request("Monotonic test.", stream=True))
        call.on_text_delta = deltas.append

        def fake_request(lane, op="status", **kw):
            if op == "send":
                return {"stage": "received", "mid": kw["mid"]}
            if op == "reply_part":
                return {
                    "lane": lane,
                    "generation": kw["generation"],
                    "mid": kw["mid"],
                    "index": kw["index"],
                    "text": f"p{kw['index']}",
                    "final": False,
                }
            return {"ok": True}

        with patch("windowbridge.workspace.request", side_effect=fake_request):
            mid = self._admit_and_dispatch(rt, ctl, call)
            s2 = _adv_state(
                "A", mid=mid, stage="taken", replyPartial=True, replyPartCount=2, replyPartialBytes=4
            )
            w.states["A"] = s2
            ctl.state("A", s2)
            self.assertEqual(deltas, ["p0", "p1"])

            # Count regresses from 2 -> 1 on same route.
            s1 = _adv_state(
                "A", mid=mid, stage="taken", replyPartial=True, replyPartCount=1, replyPartialBytes=2
            )
            w.states["A"] = s1
            ctl.state("A", s1)
            status, err = call.reply.result(timeout=1)
            self.assertEqual(status, 502)
            self.assertEqual(err["error"]["code"], "invalid_backend_reply")

    def test_progressive_disabled_by_default_never_streams_partial_parts(self):
        w, rt, ctl = self._make_controller(progressive_parts=False, reply_parts=True)
        deltas = []
        call = Call("Buffered default.", request=Request("Buffered default.", stream=True))
        call.on_text_delta = deltas.append
        ops = []

        def fake_request(lane, op="status", **kw):
            ops.append(op)
            return {"stage": "received", "mid": kw.get("mid")} if op == "send" else {"ok": True}

        with patch("windowbridge.workspace.request", side_effect=fake_request):
            mid = self._admit_and_dispatch(rt, ctl, call)
            s1 = _adv_state(
                "A", mid=mid, stage="taken", replyPartial=True, replyPartCount=1, replyPartialBytes=5
            )
            w.states["A"] = s1
            ctl.state("A", s1)
            self.assertEqual(deltas, [])
            self.assertNotIn("reply_part", ops)

    def test_ineligible_turns_strictly_stay_buffered_even_with_callback(self):
        cases = [
            ("native_tools", lambda c: setattr(c.request, "native_tools", object())),
            ("agent_turn", lambda c: setattr(c, "agent_turn", ("scope", "hist", "cat"))),
            ("output_schema", lambda c: setattr(c.request, "output_schema", object())),
            ("json_object", lambda c: setattr(c.request, "json_object", True)),
            ("astra_child", lambda c: setattr(c, "astra_child", {"alias": "a", "model": "gpt-6.2-astra", "effort": "low"})),
            ("project_route", lambda c: setattr(c, "project_route", object())),
            ("background", lambda c: setattr(c, "native_background", True)),
            ("non_stream", lambda c: setattr(c.request, "stream", False)),
            ("stop_seq", lambda c: setattr(c, "native_controls", SimpleNamespace(stop=("STOP",)))),
        ]
        for name, mutate in cases:
            with self.subTest(case=name):
                call = Call("hello", request=Request("hello", stream=True))
                call.on_text_delta = lambda _chunk: None
                mutate(call)
                self.assertFalse(NativeController.is_progressive_eligible(call))

        # Also verify runtime state("taken") does not fetch parts for ineligible tool/schema calls.
        w, rt, ctl = self._make_controller(progressive_parts=True, reply_parts=True)
        deltas = []
        req = Request("Return JSON.", stream=True, json_object=True)
        call = Call("Return JSON.", request=req)
        call.on_text_delta = deltas.append
        ops = []

        def fake_request(lane, op="status", **kw):
            ops.append(op)
            return {"stage": "received", "mid": kw.get("mid")} if op == "send" else {"ok": True}

        with patch("windowbridge.workspace.request", side_effect=fake_request):
            mid = self._admit_and_dispatch(rt, ctl, call)
            s1 = _adv_state(
                "A", mid=mid, stage="taken", replyPartial=True, replyPartCount=1, replyPartialBytes=6
            )
            w.states["A"] = s1
            ctl.state("A", s1)
            self.assertEqual(deltas, [])
            self.assertNotIn("reply_part", ops)

    def test_tampered_partial_stops_streaming_without_emitting_and_allows_clean_final(self):
        w, rt, ctl = self._make_controller(progressive_parts=True)
        deltas = []
        call = Call("Tamper test.", request=Request("Tamper test.", stream=True))
        call.on_text_delta = deltas.append
        part_calls = []

        def fake_request(lane, op="status", **kw):
            if op == "send":
                return {"stage": "received", "mid": kw["mid"]}
            if op == "reply_part":
                part_calls.append(kw["index"])
                # Return invalid final=True on a taken partial read.
                return {
                    "lane": lane,
                    "generation": kw["generation"],
                    "mid": kw["mid"],
                    "index": kw["index"],
                    "text": "forged",
                    "final": True,
                }
            return {"ok": True}

        with patch("windowbridge.workspace.request", side_effect=fake_request):
            mid = self._admit_and_dispatch(rt, ctl, call)
            s1 = _adv_state(
                "A", mid=mid, stage="taken", replyPartial=True, replyPartCount=1, replyPartialBytes=6
            )
            w.states["A"] = s1
            ctl.state("A", s1)
            self.assertEqual(deltas, [])
            self.assertEqual(call.streamed_text, [])
            self.assertEqual(part_calls, [0])

            # Repeated taken poll must not spin-loop after failure.
            ctl.state("A", s1)
            self.assertEqual(part_calls, [0])

            # Authoritative answered state still completes cleanly with zero leaked bad text.
            ans = _adv_state("A", mid=mid, stage="answered", seen=False, answer="Clean final")
            w.states["A"] = ans
            ctl.state("A", ans)
            status, obj = call.reply.result(timeout=1)
            self.assertEqual(status, 200)
            self.assertEqual(obj["output"][0]["content"][0]["text"], "Clean final")

    def test_callback_exception_rolls_back_chunk_and_stops_streaming_safely(self):
        w, rt, ctl = self._make_controller(progressive_parts=True)
        seen_chunks = []

        def flaky_cb(chunk):
            seen_chunks.append(chunk)
            if len(seen_chunks) == 2:
                raise RuntimeError("client stream closed")

        call = Call("Callback error.", request=Request("Callback error.", stream=True))
        call.on_text_delta = flaky_cb

        def fake_request(lane, op="status", **kw):
            if op == "send":
                return {"stage": "received", "mid": kw["mid"]}
            if op == "reply_part":
                return {
                    "lane": lane,
                    "generation": kw["generation"],
                    "mid": kw["mid"],
                    "index": kw["index"],
                    "text": ("A", "B")[kw["index"]],
                    "final": False,
                }
            return {"ok": True}

        with patch("windowbridge.workspace.request", side_effect=fake_request):
            mid = self._admit_and_dispatch(rt, ctl, call)
            s2 = _adv_state(
                "A", mid=mid, stage="taken", replyPartial=True, replyPartCount=2, replyPartialBytes=2
            )
            w.states["A"] = s2
            ctl.state("A", s2)
            self.assertEqual(call.streamed_text, ["A"])
            self.assertEqual(call.streamed_part_index, 1)
            ans = _adv_state("A", mid=mid, stage="answered", seen=False, answer="AB!")
            w.states["A"] = ans
            ctl.state("A", ans)
            status, obj = call.reply.result(timeout=1)
            self.assertEqual(status, 200)
            self.assertEqual(obj["output"][0]["content"][0]["text"], "AB!")

    def test_real_qt_window_background_task_streams_without_blocking_ui(self):
        _w, rt, ctl = self._make_controller(progressive_parts=True, use_real_window=True)
        deltas = []
        call = Call("Qt async stream.", request=Request("Qt async stream.", stream=True))
        call.on_text_delta = deltas.append
        mid_box = []
        status_polls = [0]

        def fake_request(lane, op="status", **kw):
            if op == "send":
                mid_box.append(kw["mid"])
                return {"stage": "received", "mid": kw["mid"]}
            if op == "reply_part":
                return {
                    "lane": lane,
                    "generation": kw["generation"],
                    "mid": kw["mid"],
                    "index": 0,
                    "text": "Live chunk ",
                    "final": False,
                }
            if op == "status":
                status_polls[0] += 1
                mid = mid_box[0]
                if status_polls[0] == 1:
                    return _adv_state(
                        lane,
                        mid=mid,
                        stage="taken",
                        replyPartial=True,
                        replyPartCount=1,
                        replyPartialBytes=len(b"Live chunk "),
                    )
                return _adv_state(
                    lane,
                    mid=mid,
                    stage="answered",
                    seen=False,
                    answer="Live chunk done.",
                )
            if op == "ack":
                return _adv_state(lane, mid=kw["mid"], stage="answered", seen=True)
            raise AssertionError((op, kw))

        with patch("windowbridge.workspace.request", side_effect=fake_request):
            mid = self._admit_and_dispatch(rt, ctl, call)
            deadline = time.monotonic() + 3.0
            while not call.reply.done() and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.assertTrue(call.reply.done(), "Real Qt Window background task did not complete")
            status, obj = call.reply.result(timeout=1)
            self.assertEqual(status, 200)
            self.assertEqual(deltas, ["Live chunk "])
            self.assertEqual(call.streamed_text, ["Live chunk "])
            self.assertEqual(call.streamed_part_index, 1)
            self.assertEqual(obj["output"][0]["content"][0]["text"], "Live chunk done.")
            self.assertEqual(mid_box, [mid])


if __name__ == "__main__":
    unittest.main()
