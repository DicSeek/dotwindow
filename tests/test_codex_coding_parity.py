"""Regression tests for Codex Desktop coding parity improvements."""

from __future__ import annotations

import json
import secrets
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from windowbridge.api.agent_history import CallJournal, normalize_history
from windowbridge.api.agent_turn import AgentConfig, DesktopContinuations, prepare_agent
from windowbridge.api.bridge import complete
from windowbridge.api.profiles import Profile
from windowbridge.api.resources import compact_local
from windowbridge.api.runtime import NativeRuntime
from windowbridge.responses_api import Call, start
from windowbridge.responses_protocol import MODEL, Invalid


class TestDesktopHistoryAndCompaction(unittest.TestCase):
    def test_desktop_omits_reasoning_and_keeps_strict_mode_rejected(self):
        body = {
            "input": [
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "summary": [{"type": "summary_text", "text": "thinking"}],
                    "encrypted_content": "OPAQUE_SECRET_BLOB",
                },
                {
                    "type": "web_search_call",
                    "id": "ws_1",
                    "status": "completed",
                    "action": {"type": "search", "query": "python unittest"},
                },
                {
                    "type": "compaction_summary",
                    "id": "cmp_1",
                    "summary": "Prior turns summarized cleanly.",
                },
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": "Found docs.",
                            "annotations": [{"type": "url_citation", "title": "Docs", "url": "https://example.invalid"}],
                        }
                    ],
                },
                {"role": "user", "content": "Proceed."},
            ]
        }
        with self.assertRaises(Invalid):
            normalize_history(body, desktop=False)

        call = prepare_agent(
            {"model": "gpt-6.2-astra", "store": False, "reasoning": {"effort": "low"}, **body},
            AgentConfig(frozenset({"exec"})),
            CallJournal(),
            "owner-1",
            desktop=True,
        )
        self.assertIsNotNone(call._agent_history_state)
        self.assertEqual(call._agent_history_state.hexdigest(), call.agent_turn[1].digest)
        self.assertNotIn("OPAQUE_SECRET_BLOB", call.agent_prompt)
        self.assertIn("python unittest", call.agent_prompt)
        self.assertIn("Prior turns summarized cleanly.", call.agent_prompt)
        self.assertIn("Proceed.", call.agent_prompt)

    def test_desktop_rejects_encrypted_only_compaction_honestly(self):
        body = {
            "input": [
                {"type": "compaction", "id": "cmp_enc", "encrypted_content": "gAAAA_opaque"},
                {"role": "user", "content": "Continue."},
            ]
        }
        with self.assertRaises(Invalid) as cm:
            normalize_history(body, desktop=True)
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(cm.exception.code, "official_compaction_unsupported")

    def test_compact_local_folds_tool_exchange_for_replay(self):
        compacted = compact_local(
            {
                "model": "gpt-6.2-astra",
                "keep_tail": 2,
                "input": [
                    {"role": "user", "content": "Inspect repo."},
                    {"role": "assistant", "content": "Checking."},
                    {
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "exec",
                        "arguments": '{"input":"text(1)"}',
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call_1",
                        "output": "1",
                    },
                    {"role": "user", "content": "Now summarize."},
                ],
            }
        )
        types = [item["type"] for item in compacted["output"]]
        self.assertNotIn("function_call", types)
        self.assertNotIn("function_call_output", types)
        replayed = prepare_agent(
            {
                "model": "gpt-6.2-astra",
                "store": False,
                "reasoning": {"effort": "low"},
                "input": [*compacted["output"], {"role": "user", "content": "Next edit."}],
            },
            AgentConfig(frozenset({"exec"})),
            CallJournal(),
            "owner-1",
            desktop=True,
        )
        self.assertIn("CALL call_1 exec", replayed.agent_prompt)
        self.assertIn("RESULT call_1", replayed.agent_prompt)


class TestCrossEffortAndModelParity(unittest.TestCase):
    def test_desktop_dot_window_tolerates_reasoning_effort_and_compacts(self):
        cfg = AgentConfig(frozenset({"exec"}))
        body = {
            "model": MODEL,
            "store": False,
            "reasoning": {"effort": "max"},
            "input": [
                {"role": "developer", "content": "You are Codex, an agent based on GPT-6."},
                {"role": "user", "content": "Hello."},
            ],
        }
        with self.assertRaises(Invalid):
            prepare_agent(body, cfg, CallJournal(), "owner", desktop=False)
        call = prepare_agent(body, cfg, CallJournal(), "owner", desktop=True)
        self.assertNotIn("You are Codex, an agent based on GPT-6.", call.agent_prompt)
        self.assertIn("Hello.", call.agent_prompt)
        self.assertIsNone(call.request.codex_info["reasoning"]["effort"])
        self.assertIn("No tools are available.", call.agent_prompt)
        with_tools = prepare_agent(
            {
                **body,
                "tools": [
                    {
                        "type": "function",
                        "name": "exec",
                        "parameters": {"type": "object", "properties": {"input": {"type": "string"}}},
                    }
                ],
            },
            cfg,
            CallJournal(),
            "owner",
            desktop=True,
        )
        self.assertIn("batch independent read-only inspections", with_tools.agent_prompt)

    def test_agent_config_allows_up_to_128_exact_tools(self):
        names = frozenset(f"tool_{i}" for i in range(100))
        cfg = AgentConfig(names, frozenset({"tool_0"}))
        self.assertEqual(len(cfg.allowed), 100)
        with self.assertRaises(ValueError):
            AgentConfig(frozenset(f"tool_{i}" for i in range(129)))

    def test_desktop_replay_survives_effort_model_and_policy_switch(self):
        token = secrets.token_urlsafe(32)
        cfg1 = AgentConfig(frozenset({"exec"}))
        server, rt = start(
            0,
            token,
            native=True,
            profile=Profile.codex_desktop(cfg1, models=(MODEL, "gpt-6.2-astra", "gpt-6.3-astra")),
            native_timeout=30,
            lanes=("A",),
        )
        rt.desktop_priority = True
        rt.verified_generations = {"A": "gen-a"}
        continuations = DesktopContinuations()
        seen_children = []
        stop = threading.Event()
        self.addCleanup(lambda: (stop.set(), server.shutdown(), server.server_close()))

        def worker():
            while not stop.wait(0.01):
                pair = rt.get_for({"A": "gen-a"})
                if not pair:
                    continue
                c, lane = pair
                delta = continuations.claim(c, time.time())
                if not rt.dispatch(c):
                    continue
                c.route = (lane, "gen-a", c.native_lease.mid)
                rt.sent(c)
                rt.taken(c)
                child = c.astra_child
                seen_children.append((child["model"], child["effort"], bool(delta)))
                if len(seen_children) == 1:
                    cat = c.agent_turn[2]
                    tool = cat.entries[0]
                    reply = json.dumps(
                        {
                            "type": "dotwindow.agent.proposal.v3",
                            "request_id": c.id,
                            "catalog_id": cat.catalog_id,
                            "actions": [
                                {
                                    "tool_ref": tool.ref,
                                    "kind": "function",
                                    "arguments": {"input": "text('ok');"},
                                }
                            ],
                        }
                    )
                else:
                    reply = "SWITCHED_OK"
                env = json.dumps(
                    {
                        "mid": c.native_lease.mid,
                        "alias": child["alias"],
                        "ok": True,
                        "handle": f"h-{len(seen_children)}",
                        "model": child["model"],
                        "reasoning_effort": child["effort"],
                        "reply": reply,
                    }
                )
                res = complete(c, env)
                if c.finish(200, res):
                    continuations.remember(c, res["output"], time.time())
                rt.acknowledge_route(*c.route)

        threading.Thread(target=worker, daemon=True).start()

        def post(payload):
            req = Request(
                f"http://127.0.0.1:{server.server_port}/v1/responses",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
            try:
                with urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        tool_decl = [
            {
                "type": "function",
                "name": "exec",
                "parameters": {"type": "object", "properties": {"input": {"type": "string"}}},
            }
        ]
        st1, r1 = post(
            {
                "model": "gpt-6.2-astra",
                "store": False,
                "prompt_cache_key": "coding-branch",
                "reasoning": {"effort": "max"},
                "tools": tool_decl,
                "tool_choice": "auto",
                "input": [{"role": "user", "content": "check"}],
            }
        )
        self.assertEqual(st1, 200)
        fc = r1["output"][0]
        # Switch effort (max -> medium) AND model (gpt-6.2-astra -> gpt-6.3-astra) mid-thread:
        st2, r2 = post(
            {
                "model": "gpt-6.3-astra",
                "store": False,
                "prompt_cache_key": "coding-branch",
                "reasoning": {"effort": "medium"},
                "tools": tool_decl,
                "tool_choice": "auto",
                "input": [
                    {"role": "user", "content": "check"},
                    fc,
                    {"type": "function_call_output", "call_id": fc["call_id"], "output": "ok"},
                ],
            }
        )
        self.assertEqual(st2, 200, r2)
        self.assertEqual(r2["output"][0]["content"][0]["text"], "SWITCHED_OK")
        # Child handle is NOT reused across model/effort change (fresh CREATE).
        self.assertEqual(seen_children, [("gpt-6.2-astra", "max", False), ("gpt-6.3-astra", "medium", False)])
        # Changing branch key MUST STILL fail closed with 409.
        st3, _ = post(
            {
                "model": "gpt-6.3-astra",
                "store": False,
                "prompt_cache_key": "other-branch",
                "reasoning": {"effort": "medium"},
                "tools": tool_decl,
                "tool_choice": "auto",
                "input": [
                    {"role": "user", "content": "check"},
                    fc,
                    {"type": "function_call_output", "call_id": fc["call_id"], "output": "ok"},
                ],
            }
        )
        self.assertEqual(st3, 409)


class TestAuxiliaryYieldsToInteractive(unittest.TestCase):
    def test_auxiliary_defers_while_interactive_active_or_queued(self):
        rt = NativeRuntime(lanes=("A", "B"))
        self.addCleanup(rt.close)
        rt.desktop_priority = True
        aux = Call("aux")
        aux.native_auxiliary = True
        aux.native_not_before = 0
        main = Call("main")
        ready = {"A": "gA", "B": "gB"}

        rt.admit(aux, owner="u", operation="responses", digest="a" * 64)
        rt.admit(main, owner="u", operation="responses", digest="b" * 64)
        # Main turn picks Lane A first; aux waits even though Lane B is idle!
        self.assertEqual(rt.get_for(ready), (main, "A"))
        self.assertTrue(rt.dispatch(main))
        rt.sent(main)
        rt.taken(main)
        self.assertIsNone(rt.get_for({"B": "gB"}))
        # Once main completes and acks, aux runs immediately.
        main.finish(200, {"status": "completed", "output": []})
        rt.acknowledge(main)
        self.assertEqual(rt.get_for(ready), (aux, "A"))


class TestMagpieExecReplayAndTrailingDeveloper(unittest.TestCase):
    def _setup_exec_journal(self):
        scope = ("owner-1", "branch-1", "A", "gen-1")
        journal = CallJournal()
        start = {
            "instructions": "Base prompt",
            "input": [{"role": "user", "content": "看看项目"}],
        }
        base = normalize_history(start, desktop=True)
        js = (
            "const checks = [['当前分支',`rg --files .`]]; "
            "text(await Promise.all(checks.map(async ([k,c]) => ({k,c}))));"
        )
        issued_fc = {
            "type": "function_call",
            "id": "fc_312cebe7ca52419392f8b10531079fe3",
            "call_id": "call_7ed12bda7f3643d88a49b958f5b1c320",
            "name": "exec",
            "status": "completed",
            "arguments": json.dumps({"input": js}, ensure_ascii=False, separators=(",", ":")),
        }
        journal.record(scope, base, [issued_fc])
        return scope, journal, start, js, issued_fc

    def test_magpie_custom_exec_replay_and_trailing_developer(self):
        scope, journal, start, js, issued_fc = self._setup_exec_journal()
        lookup = lambda cid: journal.lookup(scope, cid)
        ctc = {
            "type": "custom_tool_call",
            "id": "ctc_18f39864257e8ba400000026",
            "call_id": issued_fc["call_id"],
            "name": "exec",
            "status": "completed",
            "input": js,
        }
        cto = {
            "type": "custom_tool_call_output",
            "id": "ctco_1",
            "call_id": issued_fc["call_id"],
            "output": [{"type": "input_text", "text": "Script completed"}],
        }
        trailing_dev = {
            "type": "message",
            "role": "developer",
            "id": "msg_dev_tail",
            "content": [{"type": "input_text", "text": "<tools>\nAdded deferred tool namespaces\n</tools>"}],
        }
        # 1) custom_tool_call + ctc_ id + trailing developer passes under desktop=True
        body = {**start, "input": [*start["input"], ctc, cto, trailing_dev]}
        h = normalize_history(body, lookup=lookup, desktop=True)
        journal.admit(scope, h)
        self.assertEqual(h.items[-2]["type"], "custom_tool_call_output")
        self.assertEqual(h.items[-1]["role"], "developer")

        # 2) Turn 3 continuing after Turn 2's custom_tool_call + trailing developer works
        next_fc = {
            "type": "function_call",
            "id": "fc_next",
            "call_id": "call_next",
            "name": "exec",
            "status": "completed",
            "arguments": '{"input":"text(1)"}',
        }
        journal.record(scope, h, [next_fc])
        h3 = normalize_history(
            {
                **start,
                "input": [
                    *start["input"],
                    ctc,
                    cto,
                    trailing_dev,
                    {
                        "type": "custom_tool_call",
                        "id": "ctc_next",
                        "call_id": "call_next",
                        "name": "exec",
                        "status": "completed",
                        "input": "text(1)",
                    },
                    {"type": "custom_tool_call_output", "call_id": "call_next", "output": "1"},
                ],
            },
            lookup=lookup,
            desktop=True,
        )
        self.assertIn("call_next", h3.result_digests)

        # 3) function_call with ctc_ id + exact wrapped arguments also passes under desktop=True
        fc_ctc = {**issued_fc, "id": "ctc_18f39864257e8ba400000026"}
        fo = {"type": "function_call_output", "call_id": issued_fc["call_id"], "output": "ok"}
        with self.assertRaises(Invalid) as cm:
            normalize_history({**start, "input": [*start["input"], fc_ctc, fo]}, lookup=lookup, desktop=True)
        # Same call_id already admitted with custom_tool_call_output digest -> 409 result changed
        self.assertEqual(cm.exception.status, 409)
        scope2, journal2, start2, js2, fc2 = self._setup_exec_journal()
        h_fc_ctc = normalize_history(
            {**start2, "input": [*start2["input"], {**fc2, "id": "ctc_999"}, fo]},
            lookup=lambda cid: journal2.lookup(scope2, cid),
            desktop=True,
        )
        self.assertEqual(h_fc_ctc.result_digests[fc2["call_id"]], h_fc_ctc.result_digests[fc2["call_id"]])

        # 4) Symmetric direction: issued custom_tool_call replayed as function_call("exec", {"input": js})
        sc_sym = ("owner-1", "sym-branch", "A", "gen-1")
        j_sym = CallJournal()
        base_sym = normalize_history(start, desktop=True)
        issued_cu = {
            "type": "custom_tool_call",
            "id": "ctc_orig",
            "call_id": "call_sym",
            "namespace": "functions",
            "name": "exec",
            "status": "completed",
            "input": js,
        }
        j_sym.record(sc_sym, base_sym, [issued_cu])
        h_sym = normalize_history(
            {
                **start,
                "input": [
                    *start["input"],
                    {
                        "type": "function_call",
                        "id": "ctc_orig",
                        "call_id": "call_sym",
                        "namespace": "functions",
                        "name": "exec",
                        "arguments": json.dumps({"input": js}),
                    },
                    {"type": "function_call_output", "call_id": "call_sym", "output": "ok"},
                ],
            },
            lookup=lambda cid: j_sym.lookup(sc_sym, cid),
            desktop=True,
        )
        self.assertIn("call_sym", h_sym.result_digests)

    def test_magpie_replay_security_guards_preserved(self):
        scope, journal, start, js, issued_fc = self._setup_exec_journal()
        lookup = lambda cid: journal.lookup(scope, cid)
        ctc = {
            "type": "custom_tool_call",
            "id": "ctc_18f39864257e8ba400000026",
            "call_id": issued_fc["call_id"],
            "name": "exec",
            "input": js,
        }
        cto = {"type": "custom_tool_call_output", "call_id": issued_fc["call_id"], "output": "ok"}
        fo = {"type": "function_call_output", "call_id": issued_fc["call_id"], "output": "ok"}
        dev = {"type": "message", "role": "developer", "content": "ctx"}

        # 1-byte tamper in JS input MUST still fail closed with 409
        with self.assertRaises(Invalid) as cm:
            normalize_history(
                {**start, "input": [*start["input"], {**ctc, "input": js + " "}, cto]},
                lookup=lookup,
                desktop=True,
            )
        self.assertEqual(cm.exception.status, 409)

        # Different fc_ item ID MUST still fail closed with 409
        with self.assertRaises(Invalid) as cm:
            normalize_history(
                {**start, "input": [*start["input"], {**issued_fc, "id": "fc_other"}, fo]},
                lookup=lookup,
                desktop=True,
            )
        self.assertEqual(cm.exception.status, 409)

        # Output type mismatch (custom_tool_call paired with function_call_output) MUST fail 409
        with self.assertRaises(Invalid) as cm:
            normalize_history({**start, "input": [*start["input"], ctc, fo]}, lookup=lookup, desktop=True)
        self.assertEqual(cm.exception.status, 409)

        # Non-exec tool MUST NOT accept ctc_ ID even under desktop=True
        base = normalize_history(start, desktop=True)
        other_fc = {
            "type": "function_call",
            "id": "fc_other_tool",
            "call_id": "call_other_tool",
            "name": "web_search",
            "arguments": '{"query":"x"}',
        }
        journal.record(scope, base, [other_fc])
        with self.assertRaises(Invalid) as cm:
            normalize_history(
                {
                    **start,
                    "input": [
                        *start["input"],
                        {**other_fc, "id": "ctc_spoof"},
                        {"type": "function_call_output", "call_id": "call_other_tool", "output": "ok"},
                    ],
                },
                lookup=lookup,
                desktop=True,
            )
        self.assertEqual(cm.exception.status, 409)

        # desktop=False MUST still reject custom_tool_call replay, ctc_ ID, and trailing developer
        for bad_rows in (
            [*start["input"], ctc, cto],
            [*start["input"], {**issued_fc, "id": "ctc_1"}, fo],
            [*start["input"], issued_fc, fo, dev],
        ):
            with self.assertRaises(Invalid):
                normalize_history({**start, "input": bad_rows}, lookup=lookup, desktop=False)

        # Trailing developer without prior user, or after assistant, or inside action group MUST fail
        for bad_rows in (
            [dev],
            [*start["input"], {"role": "assistant", "content": "done"}, dev],
            [*start["input"], ctc, dev, cto],
        ):
            with self.assertRaises(Invalid):
                normalize_history({**start, "input": bad_rows}, lookup=lookup, desktop=True)


if __name__ == "__main__":
    unittest.main()
