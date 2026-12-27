"""Plan v2 A08/A10: local, synthetic process-death and routing contracts (L0).
No live Dot, account data, external service, or client-side execution is used.
Set DOTWINDOW_QA_CRASH_REPEATS=20 for the release-size process fault matrix.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from windowbridge.api.runtime import NativeRuntime
from windowbridge.api.scheduler import ScheduleError

OWNER = "qa-owner-" + "r" * 40
OTHER = "qa-other-" + "s" * 40
KEY = "qa-idem-" + "k" * 40
CONTENT = b"synthetic-opaque-fixture-keep-out-of-journal"
DIGEST = hashlib.sha256(CONTENT).hexdigest()
LEASES = {"A": "qa-gen-v2"}
STAGES = (
    "queued",
    "reserved",
    "intent",
    "after_send",
    "sent",
    "taken",
    "cancel_intent",
    "committed",
    "acked",
)
# This helper runs ONLY on synthetic inputs in a fresh directory. os._exit is
# intentional: a graceful close cannot demonstrate OS lock release or recovery.
CRASH_WORKER = """
import os, sys
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from windowbridge.api.runtime import NativeRuntime
base, stage, owner, key, digest = sys.argv[1:]
base = Path(base)
rt = NativeRuntime(base / 'state.db')
call = SimpleNamespace(id='fixture', reply=Future(), live=lambda: True)
rid, fresh = rt.admit(call, owner=owner, key=key, operation='responses',
                      digest=digest, lanes=('A',), background=True)
assert fresh
def cutoff(s):
    if stage == s:
        os._exit(57)
cutoff('queued')
assert rt.get_for({'A':'qa-gen-v2'})[0] is call
cutoff('reserved')
assert rt.dispatch(call)
cutoff('intent')
# The observable synthetic side effect is independent of the scheduler journal.
with (base / 'wire-count').open('ab') as f:
    f.write(b'x'); f.flush(); os.fsync(f.fileno())
cutoff('after_send')
assert rt.sent(call)
cutoff('sent')
assert rt.taken(call)
cutoff('taken')
if stage == 'cancel_intent':
    assert rt.cancel(owner, rid)['cancel_requested']
    lease = call.native_lease
    assert rt.next_cancels({'A':(lease.generation, lease.mid)}) == [lease]
    cutoff('cancel_intent')
assert call.finish(200, {'status':'completed'})
cutoff('committed')
assert rt.acknowledge(call)
cutoff('acked')
raise AssertionError(stage)
"""


class Call:
    def __init__(self):
        self.id = uuid4().hex
        self.reply = Future()

    def live(self):
        return not self.reply.done()


def admit(rt, call, owner=OWNER, key=KEY, digest=DIGEST, **kwargs):
    return rt.admit(
        call,
        owner=owner,
        key=key,
        operation="responses",
        digest=digest,
        lanes=("A",),
        background=True,
        **kwargs,
    )


class CodexParityReliability(unittest.TestCase):
    def test_real_child_process_death_replay_and_quarantine(self):
        repeats = int(os.getenv("DOTWINDOW_QA_CRASH_REPEATS", "1"))
        self.assertTrue(1 <= repeats <= 20)
        cases = [(i, stage) for i in range(repeats) for stage in STAGES]
        # Independent workdirs, learner receives no account/user data or live channels.
        with ThreadPoolExecutor(max_workers=3) as pool:
            for _ in pool.map(self._crash_case, cases):
                pass

    def _crash_case(self, case):
        i, stage = case
        label = f"{stage}:{i}"
        with tempfile.TemporaryDirectory(prefix="dotwindow-qa-crash-") as temp:
            base = Path(temp)
            project = Path(__file__).resolve().parents[1]
            child = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    CRASH_WORKER,
                    str(base),
                    stage,
                    OWNER,
                    KEY,
                    DIGEST,
                ],
                cwd=project,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=25,
                check=False,
            )
            self.assertEqual(child.returncode, 57, (label, child.stderr[-1200:]))
            app = NativeRuntime(base / "state.db")
            try:
                rid, fresh = admit(app, Call())
                self.assertFalse(fresh, label)
                got = app.status(OWNER, rid)
                want = {
                    "queued": "failed",
                    "reserved": "failed",
                    "intent": "uncertain",
                    "after_send": "uncertain",
                    "sent": "sent",
                    "taken": "taken",
                    "cancel_intent": "taken",
                    "committed": "completed",
                    "acked": "completed",
                }[stage]
                self.assertEqual(got["stage"], want, label)
                self.assertEqual(rid, "resp_fixture", label)
                lease_held = stage not in ("queued", "reserved", "acked")
                self.assertEqual(got["held"], lease_held, label)
                self.assertIsNone(app.get_for(LEASES), label)
                with self.assertRaises(ScheduleError) as conflict:
                    admit(app, Call(), digest="4" * 64)
                self.assertEqual(conflict.exception.status, 409, label)
                for read in (app.status, app.events, app.cancel):
                    with self.assertRaises(ScheduleError) as e:
                        read(OTHER, rid)
                    self.assertEqual(e.exception.status, 404, label)
                other_call = Call()
                peer_id, inserted = admit(app, other_call, owner=OTHER)
                self.assertTrue(inserted, label)
                self.assertNotEqual(peer_id, rid, label)
                if lease_held:
                    (lease,) = app.scheduler.outstanding()
                    # ACK for an earlier binding must never open the slot.
                    self.assertFalse(
                        app.acknowledge_route("A", "old", lease.mid), label
                    )
                    self.assertFalse(
                        app.acknowledge_route("B", lease.generation, lease.mid), label
                    )
                    self.assertIsNone(app.get_for({"A": "new"}), label)
                    self.assertFalse(app.scheduler.dispatch(lease), label)
                    if stage == "cancel_intent":
                        self.assertEqual(
                            app.next_cancels({"A": (lease.generation, lease.mid)}), []
                        )
                    if stage != "committed":
                        self.assertFalse(
                            app.acknowledge_route("A", lease.generation, lease.mid),
                            label,
                        )
                        self.assertTrue(
                            app.recover_terminal(
                                "A", lease.generation, lease.mid, "incomplete"
                            ),
                            label,
                        )
                    self.assertTrue(
                        app.acknowledge_route("A", lease.generation, lease.mid), label
                    )
                    self.assertFalse(
                        app.acknowledge_route("A", lease.generation, lease.mid), label
                    )
                self.assertEqual(app.get_for(LEASES), (other_call, "A"), label)
            finally:
                app.close()
            written = (
                (base / "wire-count").read_bytes()
                if (base / "wire-count").exists()
                else b""
            )
            self.assertEqual(
                written,
                b"" if stage in ("queued", "reserved", "intent") else b"x",
                label,
            )
            raw = (base / "state.db").read_bytes()
            for hidden in (OWNER.encode(), OTHER.encode(), KEY.encode(), CONTENT):
                self.assertNotIn(hidden, raw, label)

    def test_cancel_evidence_independent_of_late_receipt_and_new_job(self):
        rt = NativeRuntime()
        self.addCleanup(rt.close)
        a, b = Call(), Call()
        rid, _ = admit(rt, a)
        admit(rt, b, key="next")
        rt.get_for(LEASES)
        rt.dispatch(a)
        rt.sent(a)
        rt.taken(a)
        old = a.native_lease
        self.assertTrue(rt.cancel(OWNER, rid)["cancel_requested"])
        self.assertEqual(rt.next_cancels({"A": ("changed", old.mid)}), [])
        observation = {"A": (old.generation, old.mid)}
        self.assertEqual(rt.next_cancels(observation), [old])
        self.assertEqual(rt.next_cancels(observation), [])
        self.assertFalse(
            a.reply.done()
        )  # A *request* is not authoritative cancellation.
        self.assertTrue(
            rt.confirm_cancel(
                "A", old.generation, old.mid, {"id": rid, "status": "cancelled"}
            )
        )
        self.assertEqual(rt.get_for(LEASES), (b, "A"))
        self.assertTrue(rt.dispatch(b))
        self.assertNotEqual(b.native_lease.mid, old.mid)
        self.assertFalse(a.finish(200, {"id": rid, "status": "completed"}))
        self.assertFalse(rt.acknowledge_route("A", old.generation, old.mid))
        self.assertEqual(rt.status(OWNER, rid)["stage"], "cancelled")
        self.assertFalse(b.reply.done())
        self.assertEqual(rt.scheduler.outstanding(), [b.native_lease])


class AgentProtocolRoundTrips(unittest.TestCase):
    def test_thousand_mixed_tool_exchanges_full_replay(self):
        """500 batches, two tied-leaf tools apiece, synthetic model AND client.

        This measures L0 protocol transitions, not live agent competence, desktop
        behavior, HTTP/CLI transport, or native-equivalent success/latency.
        """
        import json

        from windowbridge.api.agent_history import CallJournal
        from windowbridge.api.agent_turn import AgentConfig, finish_agent, prepare_agent
        from windowbridge.api.response_events import response_frames
        from windowbridge.api.tool_catalog import MARKER
        from windowbridge.responses_protocol import Invalid

        names = frozenset({"left.lookup", "right.lookup"})
        config = AgentConfig(names, names)
        j = CallJournal()
        distinct = set()
        for i in range(500):
            body = {
                "model": "dot-window" if i % 2 else "gpt-6.2-astra",
                "prompt_cache_key": f"fixture-{i}",
                "input": [
                    {
                        "role": "user",
                        "content": f"Use both read-only lookups on fixture {i}.",
                    },
                    {
                        "type": "additional_tools",
                        "tools": [
                            {
                                "type": "namespace",
                                "name": "left",
                                "tools": [
                                    {
                                        "type": "function",
                                        "name": "lookup",
                                        "strict": True,
                                        "parameters": {
                                            "type": "object",
                                            "properties": {"n": {"type": "integer"}},
                                            "required": ["n"],
                                            "additionalProperties": False,
                                        },
                                    }
                                ],
                            },
                            {
                                "type": "namespace",
                                "name": "right",
                                "tools": [
                                    {
                                        "type": "custom",
                                        "name": "lookup",
                                        "format": {"type": "text"},
                                    }
                                ],
                            },
                        ],
                    },
                ],
                "parallel_tool_calls": True,
                "tool_choice": "auto",
            }
            turn = prepare_agent(body, config, j, OWNER)
            scope, history, catalog = turn.agent_turn
            entries = {x.qualified_name: x for x in catalog.entries}
            custom = f'line {i}\n路径/{i} "" β'
            proposal = json.dumps(
                {
                    "type": MARKER,
                    "request_id": turn.id,
                    "catalog_id": catalog.catalog_id,
                    "actions": [
                        {
                            "tool_ref": entries["left.lookup"].ref,
                            "kind": "function",
                            "arguments": {"n": i},
                        },
                        {
                            "tool_ref": entries["right.lookup"].ref,
                            "kind": "custom",
                            "input": custom,
                        },
                    ],
                },
                ensure_ascii=False,
            )
            result = finish_agent(turn, proposal)
            self.assertEqual(result["model"], body["model"])
            actions = result["output"]
            self.assertEqual([a["namespace"] for a in actions], ["left", "right"])
            self.assertEqual([a["name"] for a in actions], ["lookup", "lookup"])
            self.assertEqual(
                [a["type"] for a in actions], ["function_call", "custom_tool_call"]
            )
            self.assertEqual(json.loads(actions[0]["arguments"]), {"n": i})
            self.assertEqual(actions[1]["input"], custom)
            j.record(scope, history, actions)
            frames = response_frames(result)
            self.assertEqual(frames[-1][0], "response.completed")
            self.assertEqual(frames[-1][1]["response"], result)
            delta = [
                (typ, payload) for typ, payload in frames if typ.endswith(".delta")
            ]
            self.assertEqual(len(delta), 2)
            for idx, (typ, payload) in enumerate(delta):
                item, key = actions[idx], ("arguments", "input")[idx]
                self.assertEqual(payload["item_id"], item["id"])
                self.assertEqual(payload["output_index"], idx)
                self.assertEqual(payload["delta"], item[key])
                self.assertEqual(
                    typ,
                    (
                        "response.function_call_arguments.delta",
                        "response.custom_tool_call_input.delta",
                    )[idx],
                )
                for identity in (item["id"], item["call_id"]):
                    self.assertNotIn(identity, distinct)
                    distinct.add(identity)
            # Secret independent random result, produced only by the synthetic client
            # after the model's proposals. Client deliberately returns in reverse order.
            evidence = uuid4().hex
            self.assertNotIn(evidence, turn.text)
            outs = [
                {
                    "type": a["type"] + "_output",
                    "call_id": a["call_id"],
                    "output": evidence + "_" + str(idx),
                }
                for idx, a in enumerate(actions)
            ]
            replay = {**body, "input": [*body["input"], *actions, *reversed(outs)]}
            nxt = prepare_agent(replay, config, j, OWNER)
            scope2, history2, _ = nxt.agent_turn
            self.assertEqual(scope, scope2)
            self.assertIn(evidence, nxt.text)
            self.assertEqual(len(history2.result_digests), 2)
            j.admit(scope2, history2)
            # Identical replays are accepted as context; they don't grant a new action.
            j.admit(scope2, prepare_agent(replay, config, j, OWNER).agent_turn[1])
            final = finish_agent(nxt, "Fixture done: " + evidence)
            self.assertEqual(
                final["output"][0]["content"][0]["text"], "Fixture done: " + evidence
            )
            if i % 50 == 0:
                for mutate in (
                    {**replay, "prompt_cache_key": f"other-{i}"},
                    {
                        **replay,
                        "input": [
                            *replay["input"][:-1],
                            {**replay["input"][-1], "output": "changed"},
                        ],
                    },
                ):
                    with self.assertRaises(Invalid):
                        prepare_agent(mutate, config, j, OWNER)
                with self.assertRaises(Invalid):
                    prepare_agent(replay, config, j, OTHER)
        self.assertEqual(len(distinct), 2000)

    def test_default_route_identical_text_without_turn_id_is_not_idempotency(self):
        from windowbridge.api.agent_history import CallJournal
        from windowbridge.api.agent_turn import AgentConfig, prepare_agent

        cfg = AgentConfig(frozenset({"lookup"}))
        body = {
            "model": "dot-window",
            "input": "Repeat the same task.",
            "prompt_cache_key": "same",
        }
        j = CallJournal()
        first, second = (prepare_agent(body, cfg, j, OWNER) for _ in range(2))
        k1, k2 = (getattr(call, "native_codex_key", None) for call in (first, second))
        self.assertTrue((k1 is None and k2 is None) or k1 != k2)

    def test_twenty_one_continuations_across_ten_fresh_branches(self):
        """Local protocol long-task floor. Not a real model or desktop trial."""
        import json

        from windowbridge.api.agent_history import CallJournal
        from windowbridge.api.agent_turn import AgentConfig, finish_agent, prepare_agent
        from windowbridge.api.tool_catalog import MARKER
        from windowbridge.responses_protocol import Invalid

        j = CallJournal()
        cfg = AgentConfig(frozenset({"read_page"}))
        for i in range(10):
            items = [
                {
                    "role": "user",
                    "content": f"Read all 21 synthetic markers for branch {i}.",
                }
            ]
            body = {
                "model": "gpt-6.2-astra",
                "prompt_cache_key": f"long-{i}",
                "input": items,
                "tools": [{"type": "function", "name": "read_page"}],
            }
            seen = set()
            evidence = []
            for n in range(21):
                c = prepare_agent(body, cfg, j, OWNER)
                scope, history, cat = c.agent_turn
                self.assertEqual(len(history.result_digests), n)
                j.admit(scope, history)
                value = uuid4().hex
                self.assertNotIn(value, c.text)
                for old in evidence:
                    self.assertIn(old, c.text)
                proposed = json.dumps(
                    {
                        "type": MARKER,
                        "request_id": c.id,
                        "catalog_id": cat.catalog_id,
                        "actions": [
                            {
                                "kind": "function",
                                "tool_ref": cat.entries[0].ref,
                                "arguments": {},
                            }
                        ],
                    }
                )
                output = finish_agent(c, proposed)["output"]
                j.record(scope, history, output)
                (call,) = output
                self.assertNotIn(call["call_id"], seen)
                seen.add(call["call_id"])
                items.extend(
                    [
                        call,
                        {
                            "type": "function_call_output",
                            "call_id": call["call_id"],
                            "output": value,
                        },
                    ]
                )
                evidence.append(value)
            final = prepare_agent(body, cfg, j, OWNER)
            scope, history, _ = final.agent_turn
            j.admit(scope, history)
            self.assertEqual(len(history.result_digests), 21)
            self.assertTrue(all(value in final.text for value in evidence))
            final_text = "Done: " + evidence[-1]
            self.assertEqual(
                finish_agent(final, final_text)["output"][0]["content"][0]["text"],
                final_text,
            )
            with self.assertRaises(Invalid) as changed:
                prepare_agent(
                    {**body, "input": [*items[:-1], {**items[-1], "output": "wrong"}]},
                    cfg,
                    j,
                    OWNER,
                )
            self.assertEqual(changed.exception.status, 409)

    def test_image_pixels_are_bound_to_the_issued_action(self):
        import base64
        import json
        import struct
        import zlib

        from windowbridge.api.agent_history import CallJournal
        from windowbridge.api.agent_turn import AgentConfig, finish_agent, prepare_agent
        from windowbridge.api.tool_catalog import MARKER
        from windowbridge.responses_protocol import Invalid

        def png(color):
            def chunk(tag, data):
                return (
                    struct.pack(">I", len(data))
                    + tag
                    + data
                    + struct.pack(">I", zlib.crc32(tag + data))
                )

            return (
                "data:image/png;base64,"
                + base64.b64encode(
                    b"\x89PNG\r\n\x1a\n"
                    + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
                    + chunk(b"IDAT", zlib.compress(b"\x00" + color))
                    + chunk(b"IEND", b"")
                ).decode()
            )

        def question(color):
            return {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Inspect these test pixels."},
                    {"type": "input_image", "image_url": png(color)},
                ],
            }

        cfg, j = AgentConfig(frozenset({"probe"})), CallJournal()
        first = question(b"\xff\x00\x00")
        other = question(b"\x00\xff\x00")
        body = {
            "model": "dot-window",
            "prompt_cache_key": "photo",
            "tools": [{"type": "custom", "name": "probe"}],
            "input": [first],
        }
        desktop = dict(body, model="gpt-6.2-astra", reasoning={"effort": "max"})
        del desktop["prompt_cache_key"]
        desktop["input"] = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi"},
            first,
        ]
        photo_turn = prepare_agent(desktop, cfg, j, OWNER, desktop=True)
        self.assertEqual(len(photo_turn.photos), 1)
        self.assertEqual(photo_turn.astra_child["effort"], "max")
        image_part = first["content"][1]
        for detail in ("original", "high", "low", "auto", None):
            image_part["detail"] = detail
            turn = prepare_agent(desktop, cfg, j, OWNER, desktop=True)
            self.assertEqual(turn.photos, photo_turn.photos)
            if detail not in (None, "auto"):
                self.assertIn('"detail_hint":"' + detail + '"', turn.text)
                self.assertNotEqual(turn.agent_turn[1].digest, photo_turn.agent_turn[1].digest)
                with self.assertRaises(Invalid):
                    prepare_agent(body, cfg, j, OWNER)
        image_part["detail"] = "unknown"
        with self.assertRaises(Invalid):
            prepare_agent(desktop, cfg, j, OWNER, desktop=True)
        del image_part["detail"]
        other_turn = prepare_agent(dict(desktop, input=[other]), cfg, j, OWNER, desktop=True)
        self.assertNotEqual(photo_turn.agent_turn[0], other_turn.agent_turn[0])
        for effort in ("max", "ultra", "persistent"):
            astra = dict(body, model="gpt-6.2-astra", reasoning={"effort": effort})
            if effort == "persistent":
                with self.assertRaises(Invalid):
                    prepare_agent(astra, cfg, j, OWNER)
                continue
            turn = prepare_agent(astra, cfg, j, OWNER)
            self.assertEqual(turn.astra_child["effort"], effort)
            self.assertEqual(len(turn.photos), 1)
        c = prepare_agent(body, cfg, j, OWNER)
        scope, h, cat = c.agent_turn
        self.assertEqual(len(c.photos), 1)
        self.assertNotIn("data:image/png", c.text)
        action = finish_agent(
            c,
            json.dumps(
                {
                    "type": MARKER,
                    "request_id": c.id,
                    "catalog_id": cat.catalog_id,
                    "actions": [
                        {
                            "kind": "custom",
                            "tool_ref": cat.entries[0].ref,
                            "input": "read-only probe",
                        }
                    ],
                }
            ),
        )["output"]
        j.record(scope, h, action)
        pair = [
            *action,
            {
                "type": "custom_tool_call_output",
                "call_id": action[0]["call_id"],
                "output": "red",
            },
        ]
        correct = prepare_agent({**body, "input": [first, *pair]}, cfg, j, OWNER)
        self.assertEqual(c.photos, correct.photos)
        with self.assertRaises(Invalid) as mismatch:
            prepare_agent({**body, "input": [other, *pair]}, cfg, j, OWNER)
        self.assertEqual(mismatch.exception.status, 409)


class AgentSDKOverLoopback(unittest.TestCase):
    def test_stock_sdk_stream_mixed_tools_return_actual_client_values(self):
        """Real Python SDK + real HTTP; deterministic local model, no cloud or Codex.

        Set DOTWINDOW_QA_SDK_BATCHES=500 for 1,000 received tool calls.
        """
        import json
        import secrets
        import threading
        from unittest.mock import patch

        try:
            import openai
        except ImportError:
            self.skipTest("Optional original Python SDK not installed.")

        from windowbridge.api.agent_turn import AgentConfig, finish_agent
        from windowbridge.api.http import start_native
        from windowbridge.api.tool_catalog import MARKER

        n = int(os.environ.get("DOTWINDOW_QA_SDK_BATCHES", "1"))
        self.assertTrue(1 <= n <= 500)
        cfg = AgentConfig(
            frozenset({"first.lookup", "second.lookup"}),
            frozenset({"first.lookup", "second.lookup"}),
        )
        token = secrets.token_urlsafe(36)
        with patch.dict(os.environ, {"DOTWINDOW_API_HARNESS_TEXT": "0"}):
            server, runtime = start_native(0, token, lanes=("A",), codex_agent=cfg)
        gen = "sdk-fixture"
        runtime.verified_generations = {"A": gen}
        stop = threading.Event()
        problems, dispatched = [], []

        def worker():
            try:
                while not stop.wait(0.001):
                    pair = runtime.get_for({"A": gen})
                    if not pair:
                        continue
                    call, lane = pair
                    assert runtime.dispatch(call)
                    call.route = (lane, gen, call.native_lease.mid)
                    runtime.sent(call)
                    runtime.taken(call)
                    dispatched.append(call.native_lease.mid)
                    _, h, cat = call.agent_turn
                    outputs = [
                        r["output"]
                        for r in h.items
                        if r.get("type")
                        in ("custom_tool_call_output", "function_call_output")
                    ]
                    if outputs:
                        assert len(outputs) == 2
                        answer = "received: " + "|".join(outputs)
                    else:
                        tools = {e.qualified_name: e for e in cat.entries}
                        answer = json.dumps(
                            {
                                "type": MARKER,
                                "request_id": call.id,
                                "catalog_id": cat.catalog_id,
                                "actions": [
                                    {
                                        "tool_ref": tools["first.lookup"].ref,
                                        "kind": "custom",
                                        "input": "α\nβ",
                                    },
                                    {
                                        "tool_ref": tools["second.lookup"].ref,
                                        "kind": "function",
                                        "arguments": {},
                                    },
                                ],
                            }
                        )
                    result = finish_agent(call, answer)
                    assert call.finish(200, result)
                    assert runtime.acknowledge(call)
            except Exception as exc:  # noqa: BLE001 -- report fixture thread failures to unittest
                problems.append(type(exc).__name__ + ": " + str(exc))

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        ids = set()
        try:
            with openai.OpenAI(
                api_key=token,
                base_url=f"http://127.0.0.1:{server.server_port}/v1",
                http_client=openai.DefaultHttpxClient(trust_env=False),
                max_retries=0,
                timeout=5,
            ) as client:
                for batch in range(n):
                    inp = [
                        {
                            "role": "user",
                            "content": f"Read synthetic values for {batch}.",
                        },
                        {
                            "type": "additional_tools",
                            "tools": [
                                {
                                    "type": "namespace",
                                    "name": "first",
                                    "tools": [{"type": "custom", "name": "lookup"}],
                                },
                                {
                                    "type": "namespace",
                                    "name": "second",
                                    "tools": [{"type": "function", "name": "lookup"}],
                                },
                            ],
                        },
                    ]
                    branch = f"sdk-{batch}"
                    with client.responses.create(
                        model="dot-window",
                        input=inp,
                        stream=True,
                        prompt_cache_key=branch,
                        store=False,
                    ) as stream:
                        received = list(stream)
                    self.assertEqual(received[-1].type, "response.completed")
                    self.assertEqual(
                        [e.sequence_number for e in received],
                        list(range(len(received))),
                    )
                    adds = [
                        e.item
                        for e in received
                        if e.type == "response.output_item.added"
                    ]
                    done = [
                        e.item.model_dump(exclude_none=True)
                        for e in received
                        if e.type == "response.output_item.done"
                    ]
                    self.assertEqual([a.name for a in adds], ["lookup", "lookup"])
                    self.assertEqual([a.namespace for a in adds], ["first", "second"])
                    self.assertEqual(
                        [item["type"] for item in done],
                        ["custom_tool_call", "function_call"],
                    )
                    self.assertEqual(done[0]["input"], "α\nβ")
                    self.assertEqual(json.loads(done[1]["arguments"]), {})
                    self.assertEqual(
                        [a.call_id for a in adds], [d["call_id"] for d in done]
                    )
                    self.assertEqual(
                        done,
                        [
                            a.model_dump(exclude_none=True)
                            for a in received[-1].response.output
                        ],
                    )
                    outs = []
                    for item in reversed(done):
                        # No generic execution: the only actual SDK-client function is
                        # producing a new synthetic value after receiving each validated item.
                        value = uuid4().hex
                        self.assertNotIn(item["call_id"], ids)
                        ids.add(item["call_id"])
                        outs.append(
                            {
                                "type": item["type"] + "_output",
                                "call_id": item["call_id"],
                                "output": value,
                            }
                        )
                    if batch == n - 1:
                        # A rejected HTTP attempt must not pin result digests. The
                        # listener is private to this test and has no live assignments.
                        runtime.accepting = False
                        try:
                            refused = [{**o, "output": "not-admitted"} for o in outs]
                            with self.assertRaises(openai.APIStatusError) as err:
                                client.responses.create(
                                    model="dot-window",
                                    input=[*inp, *done, *refused],
                                    prompt_cache_key=branch,
                                    store=False,
                                )
                            self.assertEqual(err.exception.status_code, 503)
                        finally:
                            runtime.accepting = True

                    final = client.responses.create(
                        model="dot-window",
                        input=[*inp, *done, *outs],
                        prompt_cache_key=branch,
                        store=False,
                    )
                    self.assertEqual(
                        final.output_text,
                        "received: " + "|".join(o["output"] for o in outs),
                    )
                    if batch == n - 1:
                        # Rekeying the server's observation must invalidate old continuation receipts.
                        runtime.verified_generations = {"A": "different-gen"}
                        with self.assertRaises(openai.ConflictError):
                            client.responses.create(
                                model="dot-window",
                                input=[*inp, *done, *outs],
                                prompt_cache_key=branch,
                                store=False,
                            )
            self.assertEqual(problems, [])
            self.assertEqual(len(ids), n * 2)
            self.assertEqual(len(dispatched), n * 2)
            self.assertEqual(len(set(dispatched)), len(dispatched))
        finally:
            stop.set()
            t.join(2)
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
