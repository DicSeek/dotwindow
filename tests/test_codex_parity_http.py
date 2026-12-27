"""HTTP integration with synthetic Dot. Does not execute a proposed client tool."""

import json
import secrets
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from windowbridge.api.agent_turn import AgentConfig
from windowbridge.api.bridge import complete
from windowbridge.responses_api import start


class AgentEndpoint(unittest.TestCase):
    def test_desktop_auxiliary_yields_without_blocking_or_dropping(self):
        from unittest.mock import patch
        from windowbridge.api.runtime import NativeRuntime
        from windowbridge.responses_api import Call

        rt = NativeRuntime()
        self.addCleanup(rt.close)
        aux, chat = Call("aux"), Call("chat")
        aux.native_not_before = 100.55
        with patch("windowbridge.api.runtime.time.monotonic", return_value=100):
            rt.admit(aux, owner="local-user", operation="responses", digest="a" * 64)
            self.assertIsNone(rt.get_for({"A": "verified"}))
            rt.admit(chat, owner="local-user", operation="responses", digest="b" * 64)
            self.assertEqual(rt.get_for({"A": "verified"}), (chat, "A"))
            self.assertTrue(rt.dispatch(chat))
            rt.sent(chat)
            rt.taken(chat)
            chat.finish(200, {"status": "completed", "output": []})
            rt.acknowledge(chat)
            self.assertIsNone(rt.get_for({"A": "verified"}))
        with patch("windowbridge.api.runtime.time.monotonic", return_value=101):
            self.assertEqual(rt.get_for({"A": "verified"}), (aux, "A"))

    def test_large_max_output_tokens_with_tools_does_not_get_demoted_behind_title_gen(self):
        """Regression: Magpie sends max_output_tokens=128000 on real interactive turns."""
        from windowbridge.api.agent_turn import AgentConfig
        from windowbridge.api.profiles import Profile

        token = secrets.token_urlsafe(32)
        cfg = AgentConfig(frozenset({"exec"}))
        server, rt = start(
            0, token, native=True, profile=Profile.codex_desktop(cfg), native_timeout=30, lanes=("A", "F")
        )
        rt.desktop_priority = True
        rt.verified_generations = {"A": "gen-a", "F": "gen-f"}
        admitted = []
        stop = threading.Event()
        self.addCleanup(lambda: (stop.set(), server.shutdown(), server.server_close()))

        def worker():
            import time as _t
            from unittest.mock import patch
            while not stop.wait(0.01):
                with patch("windowbridge.api.runtime.time.monotonic", return_value=_t.monotonic() + 1.0):
                    pair = rt.get_for({"A": "gen-a", "F": "gen-f"})
                if not pair:
                    continue
                c, lane = pair
                if not rt.dispatch(c):
                    continue
                c.route = (lane, "gen-a" if lane == "A" else "gen-f", c.native_lease.mid)
                rt.sent(c)
                rt.taken(c)
                admitted.append((c.native_rid, len(c.agent_turn[2].entries), getattr(c, "native_not_before", 0)))
                c.finish(200, {"id": "resp_" + c.id, "object": "response", "status": "completed", "output": [], "error": None, "model": "gpt-6.2-astra", "created_at": int(_t.time())})
                rt.acknowledge_route(*c.route)

        threading.Thread(target=worker, daemon=True).start()

        def post(payload):
            req = Request(
                f"http://127.0.0.1:{server.server_port}/v1/responses",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
            with urlopen(req, timeout=5) as resp:
                return resp.status

        # 1) Title-gen: tools=[], effort=low -> MUST be delayed (native_not_before > 0)
        self.assertEqual(
            post({
                "model": "gpt-6.2-astra", "store": False, "reasoning": {"effort": "low"},
                "tools": [], "tool_choice": "auto", "max_output_tokens": 128000,
                "input": [{"role": "user", "content": "title"}],
            }),
            200,
        )
        # 2) Interactive main turn: tools=[exec], max_output_tokens=128000 -> MUST NOT be delayed (0)
        self.assertEqual(
            post({
                "model": "gpt-6.2-astra", "store": False, "reasoning": {"effort": "max"},
                "tools": [{"type": "function", "name": "exec", "parameters": {"type": "object", "properties": {"input": {"type": "string"}}}}],
                "tool_choice": "auto", "max_output_tokens": 128000,
                "input": [{"role": "user", "content": "inspect"}],
            }),
            200,
        )
        # 3) Tiny budget auxiliary turn: max_output_tokens=256 -> MUST be delayed (> 0)
        self.assertEqual(
            post({
                "model": "gpt-6.2-astra", "store": False, "reasoning": {"effort": "max"},
                "tools": [{"type": "function", "name": "exec", "parameters": {"type": "object", "properties": {"input": {"type": "string"}}}}],
                "tool_choice": "auto", "max_output_tokens": 256,
                "input": [{"role": "user", "content": "aux"}],
            }),
            200,
        )
        self.assertEqual(len(admitted), 3)
        self.assertGreater(admitted[0][2], 0)
        self.assertEqual(admitted[1][2], 0)
        self.assertGreater(admitted[2][2], 0)

    def test_proven_lane_beats_unproven_fallback_lane_after_single_miss(self):
        """Regression: a proven lane with 1 failure must not lose to an unproven live-cancelled fallback lane."""
        from windowbridge.api.scheduler import Scheduler

        now = [10_000.0]
        sched = Scheduler(clock=lambda: now[0])
        self.addCleanup(sched.close)
        live = {"A": "genA", "C": "genC"}
        # Lane A completes a turn (proven=True), then hits 1 failed turn (missed=True, streak=1).
        sched.submit("u", "responses", "a" * 64, lanes=("A",))
        l1 = sched.reserve(live, prefer_success=True)
        sched.dispatch(l1)
        sched.sent(l1)
        now[0] += 8
        sched.taken(l1)
        sched.finish(l1, "completed")
        sched.acknowledge(l1)

        sched.submit("u", "responses", "b" * 64, lanes=("A",))
        l2 = sched.reserve(live, prefer_success=True)
        sched.dispatch(l2)
        sched.sent(l2)
        now[0] += 10
        sched.taken(l2)
        sched.finish(l2, "failed")
        sched.acknowledge(l2)

        # Lane C is unproven and in fallback (e.g. live site stage='cancelled').
        sched.submit("u", "responses", "c" * 64, lanes=("A", "C"))
        picked = sched.reserve(live, fallback={"C"}, prefer_success=True)
        self.assertIsNotNone(picked)
        self.assertEqual(picked.lane, "A")

    def test_desktop_unclaimed_cancelled_retry_readmitted_while_taken_and_completed_still_409(self):
        """Regression: unclaimed cancelled foreground desktop turn can retry without 409; taken/completed/keyed stay 409."""
        from windowbridge.api.agent_turn import AgentConfig
        from windowbridge.api.profiles import Profile

        token = secrets.token_urlsafe(32)
        cfg = AgentConfig(frozenset({"exec"}))
        server, rt = start(
            0, token, native=True, profile=Profile.codex_desktop(cfg), native_timeout=30, lanes=("A",)
        )
        rt.desktop_priority = True
        rt.verified_generations = {"A": "gen-a"}
        attempt = [0]
        stop = threading.Event()
        self.addCleanup(lambda: (stop.set(), server.shutdown(), server.server_close()))

        def worker():
            while not stop.wait(0.01):
                pair = rt.get_for({"A": "gen-a"})
                if not pair:
                    continue
                c, lane = pair
                if not rt.dispatch(c):
                    continue
                c.route = (lane, "gen-a", c.native_lease.mid)
                rt.sent(c)
                attempt[0] += 1
                if attempt[0] == 1:
                    # Attempt 1: never taken -> confirmed cancelled & released.
                    rt.cancel_active(c)
                    rt.confirm_cancel("A", "gen-a", c.native_lease.mid)
                elif attempt[0] == 2:
                    # Attempt 2: taken & completed cleanly.
                    rt.taken(c)
                    c.finish(200, complete(c, json.dumps({
                        "mid": c.native_lease.mid, "alias": c.astra_child["alias"], "ok": True,
                        "handle": "h1", "model": "gpt-6.2-astra", "reasoning_effort": "max", "reply": "DONE",
                    })))
                    rt.acknowledge_route(*c.route)
                else:
                    # Attempt 3 (new turn): taken, then cancelled -> retry MUST stay 409.
                    rt.taken(c)
                    rt.cancel_active(c)
                    rt.confirm_cancel("A", "gen-a", c.native_lease.mid)

        threading.Thread(target=worker, daemon=True).start()

        def post(payload, extra_headers=None):
            hdrs = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", **(extra_headers or {})}
            req = Request(f"http://127.0.0.1:{server.server_port}/v1/responses", data=json.dumps(payload).encode("utf-8"), headers=hdrs)
            try:
                with urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        body = {
            "model": "gpt-6.2-astra", "store": False, "reasoning": {"effort": "max"},
            "client_metadata": {"session_id": "sess-1", "turn_id": "turn-1"},
            "tools": [{"type": "function", "name": "exec", "parameters": {"type": "object", "properties": {"input": {"type": "string"}}}}],
            "tool_choice": "auto",
            "input": [{"role": "user", "content": "check"}],
        }
        # 1) Unclaimed cancel on attempt 1
        st1, r1 = post(body)
        self.assertEqual((st1, r1["status"]), (200, "cancelled"))
        # 2) Automatic retry of the exact same turn_id MUST succeed (not 409)
        st2, r2 = post(body)
        self.assertEqual((st2, r2["status"]), (200, "completed"))
        self.assertEqual(r2["output"][0]["content"][0]["text"], "DONE")
        # 3) Retrying a completed turn MUST STILL 409
        st3, _ = post(body)
        self.assertEqual(st3, 409)
        # 4) A turn that WAS taken before cancel MUST STILL 409 on retry
        body_taken = {**body, "client_metadata": {"session_id": "sess-1", "turn_id": "turn-2"}}
        st4, r4 = post(body_taken)
        self.assertEqual((st4, r4["status"]), (200, "cancelled"))
        st5, _ = post(body_taken)
        self.assertEqual(st5, 409)

    def test_priority_survives_busy_lane_and_releases_after_one_turn(self):
        from unittest.mock import patch
        from windowbridge.api.runtime import NativeRuntime
        from windowbridge.responses_api import Call

        rt = NativeRuntime()
        self.addCleanup(rt.close)
        rt.desktop_priority = True
        aux, first, second = Call("aux"), Call("first"), Call("second")
        aux.native_not_before = 100.55
        with patch("windowbridge.api.runtime.time.monotonic", return_value=100):
            for c, d in zip((aux, first, second), "abc"):
                rt.admit(c, owner="local-user", operation="responses", digest=d * 64)
                self.assertIsNone(rt.get_for({}))
        with patch("windowbridge.api.runtime.time.monotonic", return_value=102):
            for c in (first, aux, second):
                self.assertEqual(rt.get_for({"A": "verified"}), (c, "A"))
                self.assertTrue(rt.dispatch(c))
                rt.sent(c)
                rt.taken(c)
                c.finish(200, {"status": "completed", "output": []})
                rt.acknowledge(c)

    def test_ordinary_functions_and_custom_full_replay(self):
        for model in ("dot-window", "gpt-6.2-astra"):
            with self.subTest(model=model):
                self.exercise(model)

    def test_desktop_disconnect_cancels_only_the_exact_foreground_lease(self):
        from windowbridge.api.runtime import NativeRuntime
        from windowbridge.responses_api import Call
        rt = NativeRuntime()
        self.addCleanup(rt.close)
        rt.desktop_priority = True
        call = Call("test")
        call.agent_turn = ()
        rt.admit(call, owner="local-user", operation="responses", digest="a" * 64)
        rt.get_for({"A": "gen"})
        self.assertTrue(rt.dispatch(call))
        rt.sent(call)
        rt.taken(call)
        rt.disconnect("local-user", call.native_rid)
        self.assertEqual(rt.next_cancels({"A": ("gen", "different")}), [])
        state = {"A": ("gen", call.native_lease.mid)}
        self.assertEqual(rt.next_cancels(state), [call.native_lease])
        self.assertEqual(rt.next_cancels(state), [])
        self.assertTrue(rt.confirm_cancel("A", *state["A"]))
        self.assertFalse(rt.status("local-user", call.native_rid)["held"])

    def test_explicit_desktop_cancel_suppresses_late_tool_publication(self):
        from windowbridge.api.runtime import NativeRuntime
        from windowbridge.responses_api import Call

        published = []

        def verify_finish(call, status, obj):
            published.append((status, obj))
            return status, obj

        rt = NativeRuntime(on_finish=verify_finish)
        try:
            call = Call("synth")
            rt.admit(call, owner="local-user", operation="responses", digest="a" * 64)
            self.assertEqual(rt.get_for({"A": "verified"}), (call, "A"))
            self.assertTrue(rt.dispatch(call))
            rt.sent(call)
            self.assertFalse(rt.cancel_active(Call("different")))
            self.assertTrue(rt.cancel_active(call))
            self.assertTrue(
                rt.status("local-user", call.native_rid)["cancel_requested"]
            )
            rt.taken(call)
            self.assertTrue(
                call.finish(
                    200, {"status": "completed", "output": [{"fixture": "never"}]}
                )
            )
            status, obj = call.reply.result(timeout=1)
            self.assertEqual(status, 409)
            self.assertEqual(obj["error"]["code"], "cancelled")
            self.assertNotIn("output", published[0][1])
        finally:
            rt.close()

    def test_busy_a_routes_to_b_and_receipts_stay_on_b(self):
        self.exercise("gpt-6.2-astra", "B")

    def test_fallback_still_usable_when_healthy_lane_busy(self):
        from windowbridge.api.runtime import NativeRuntime
        from windowbridge.responses_api import Call
        rt = NativeRuntime(lanes=("A", "B"))
        self.addCleanup(rt.close)
        rt.fallback_lanes = {"A"}
        ready = {"A": "generation_a", "B": "generation_b"}
        for lane, digest in (("B", "a"), ("A", "b")):
            call = Call("test")
            rt.admit(call, owner="local-user", operation="responses", digest=digest * 64)
            self.assertEqual(rt.get_for(ready), (call, lane))
        self.assertIsNone(rt.get_for(ready))

    def test_desktop_omits_disabled_tools_and_deduplicates_namespace_help(self):
        from windowbridge.api.agent_turn import prepare_agent
        from windowbridge.api.agent_history import CallJournal
        description = "namespace contract " * 1000
        cfg = AgentConfig(frozenset({"local.read", "local.list"}))
        body = dict(model="gpt-6.2-astra", input="Synthetic question", tools=[
            dict(type="namespace", name="local", description=description, tools=[
                dict(type="custom", name="read"), dict(type="custom", name="list")
            ])
        ])
        catalog_call = prepare_agent(body, cfg, CallJournal(), "local", desktop=True)
        self.assertEqual(catalog_call.agent_prompt.count(description), 1)
        self.assertEqual(len(catalog_call.agent_turn[2].entries), 2)
        body["tool_choice"] = "none"
        plain = prepare_agent(body, cfg, CallJournal(), "local", desktop=True)
        self.assertNotIn(description, plain.agent_prompt)
        self.assertIn("Synthetic question", plain.agent_prompt)
        self.assertEqual(plain.agent_turn[2].choice, "none")

    def test_desktop_cache_hint_is_optional_for_full_tool_replay(self):
        for hint in (None, "", "desktop/会话 " * 25):
            with self.subTest(hint=hint):
                self.exercise("gpt-6.2-astra", hint=hint)

    def exercise(self, model, selected="A", hint="fixture_branch"):
        token = secrets.token_urlsafe(32)
        cfg = AgentConfig(frozenset({"local.read", "echo"}))
        server, rt = start(0, token, native=True, codex_agent=cfg, native_timeout=30,
                           lanes=("A", "B") if selected == "B" else ("A",))
        verified = {l: "fixture_generation" for l in rt.lanes}
        rt.verified_generations = verified
        observations, errors = [], []
        stop = threading.Event()

        from windowbridge.api.agent_turn import DesktopContinuations
        continuations = DesktopContinuations()

        def model_worker():
            try:
                while not stop.wait(0.02):
                    got = rt.get_for(verified if observations else {selected: "fixture_generation"})
                    if not got:
                        continue
                    call, lane = got
                    self.assertEqual(lane, selected)
                    if hint != "fixture_branch" and observations:
                        from copy import deepcopy
                        from unittest.mock import patch
                        expired = deepcopy(continuations)
                        self.assertIsNone(expired.claim(call, 601))
                        with patch.object(call, "resume_contract", ("changed",)):
                            self.assertIsNone(continuations.claim(call, 1))
                        delta = continuations.claim(call, 1)
                        self.assertIsNotNone(delta)
                        self.assertNotIn("Exercise the test catalog.", delta)
                        self.assertIn(call.id, delta)
                        self.assertIn("RESULT_FIXTURE" if len(observations) == 1 else "ok", delta)
                        self.assertEqual(call.astra_child["handle"], "synthetic_handle")
                        self.assertIsNone(continuations.claim(call, 1))
                    self.assertTrue(rt.dispatch(call))
                    call.route = (lane, "fixture_generation", call.native_lease.mid)
                    rt.sent(call)
                    rt.taken(call)
                    _, history, catalog = call.agent_turn
                    self.assertEqual(call.text, call.agent_prompt)
                    self.assertNotIn("DO_NOT_FORWARD_LOCAL_SENTINEL", call.text)
                    observations.append(call.id)
                    if len(observations) < 3:
                        kind = "custom" if len(observations) == 1 else "function"
                        tool = next(t for t in catalog.entries if t.kind == kind)
                        action = {"tool_ref": tool.ref, "kind": kind}
                        action["input" if kind == "custom" else "arguments"] = (
                            "fixture-only 行\nsecond line"
                            if kind == "custom"
                            else {"value": 1}
                        )
                        text = json.dumps(
                            {
                                "type": "dotwindow.agent.proposal.v3",
                                "request_id": call.id,
                                "catalog_id": catalog.catalog_id,
                                "actions": [action],
                            }
                        )
                    else:
                        self.assertIn("RESULT_FIXTURE", history.text)
                        text = "FINAL_FIXTURE"
                    if model == "gpt-6.2-astra":
                        child = call.astra_child
                        text = json.dumps(
                            {
                                "mid": call.native_lease.mid,
                                "alias": child["alias"],
                                "ok": True,
                                "handle": "synthetic_handle",
                                "model": child["model"],
                                "reasoning_effort": child["effort"],
                                "reply": text,
                            }
                        )
                    result = complete(call, text)
                    self.assertTrue(call.finish(200, result))
                    if len(observations) < 3:
                        continuations.remember(call, result["output"], 0)
                    rt.acknowledge_route(*call.route)
            except (AssertionError, RuntimeError, ValueError, KeyError) as exc:
                errors.append(exc)

        t = threading.Thread(target=model_worker, daemon=True)
        t.start()
        body = {
            "model": model,
            "store": False,
            "prompt_cache_key": "fixture_branch",
            "input": [
                {
                    "role": "user",
                    "content": "<environment_context>DO_NOT_FORWARD_LOCAL_SENTINEL</environment_context>",
                },
                {"role": "user", "content": "Exercise the test catalog."},
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [
                        {
                            "type": "namespace",
                            "name": "local",
                            "description": "fixture",
                            "tools": [
                                {
                                    "name": "read",
                                    "type": "custom",
                                    "description": "fixture",
                                },
                            ],
                        },
                        {
                            "name": "echo",
                            "type": "function",
                            "description": "fixture",
                            "strict": True,
                            "parameters": {
                                "type": "object",
                                "properties": {"value": {"type": "integer"}},
                                "required": ["value"],
                                "additionalProperties": False,
                            },
                        },
                    ],
                },
            ],
        }
        if model == "gpt-6.2-astra":
            body["reasoning"] = {"effort": "high"}
        if hint != "fixture_branch":
            rt.desktop_priority = True
            if hint is None:
                del body["prompt_cache_key"]
            else:
                body["prompt_cache_key"] = hint
        endpoint = f"http://127.0.0.1:{server.server_port}/v1/responses"

        def send(payload, status=200):
            request = Request(
                endpoint,
                data=json.dumps(payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + token,
                },
            )
            try:
                with urlopen(request, timeout=5) as r:
                    raw = r.read().decode()
                    self.assertEqual(r.status, status)
                    self.assertEqual(
                        r.headers["X-DotWindow-Compatibility"], "codex-agent-preview"
                    )
            except HTTPError as e:
                raw = e.read().decode()
                self.assertEqual(e.code, status, raw)
            except TimeoutError:
                if errors:
                    raise errors[0]
                raise
            return raw

        try:
            first = send({**body, "stream": True})
            events = [
                json.loads(line[6:])
                for line in first.splitlines()
                if line.startswith("data: ")
            ]
            self.assertTrue(
                any(
                    e["type"] == "response.custom_tool_call_input.delta" for e in events
                )
            )
            item = events[-1]["response"]["output"][0]
            self.assertEqual(item["namespace"], "local")
            self.assertEqual(item["input"], "fixture-only 行\nsecond line")
            body["input"] += [
                item,
                {
                    "type": "custom_tool_call_output",
                    "call_id": item["call_id"],
                    "output": [{"type": "input_text", "text": "RESULT_FIXTURE"}],
                },
            ]
            different = {**body, "prompt_cache_key": "different"}
            send(different, 409)
            rt.verified_generations = {**verified, selected: "different_generation"}
            send(body, 409)
            rt.verified_generations = verified
            second = json.loads(send(body))
            item = second["output"][0]
            self.assertEqual(item["type"], "function_call")
            body["input"] += [
                item,
                {
                    "type": "function_call_output",
                    "call_id": item["call_id"],
                    "output": "ok",
                },
            ]
            final = json.loads(send(body))
            self.assertEqual(final["output"][0]["content"][0]["text"], "FINAL_FIXTURE")
            self.assertIsNone(final["usage"])
            send(
                body, 409
            )  # store:false cannot retrieve a lost response, never redispatch.
            self.assertEqual(len(observations), 3)
            self.assertFalse(errors)
        finally:
            stop.set()
            t.join(1)
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
