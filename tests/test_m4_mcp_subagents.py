"""M4 contracts: dynamic MCP discovery/revocation, same-name isolation, async/subagent lifecycles."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import secrets
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from windowbridge.api.agent_history import CallJournal
from windowbridge.api.agent_turn import AgentConfig, DesktopContinuations, prepare_agent
from windowbridge.api.bridge import complete
from windowbridge.api.http import start_native
from windowbridge.api.profiles import Profile
from windowbridge.api.tool_catalog import MARKER, build_catalog, parse_proposal
from windowbridge.responses_protocol import Invalid, MODEL


def _mcp_ns(ns, name="lookup", *, deferred=False, async_tool=False):
    tool = {
        "type": "function",
        "name": name,
        "description": f"Read-only tool {ns}.{name}",
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
            "additionalProperties": False,
        },
    }
    if deferred:
        tool["defer_loading"] = True
    if async_tool:
        tool["async"] = True
    return {"type": "namespace", "name": ns, "description": f"MCP server {ns}", "tools": [tool]}


class M4McpAndSubagentTests(unittest.TestCase):
    def test_dynamic_mcp_discovery_update_revocation_and_continuation_invalidation(self):
        cfg = AgentConfig(
            frozenset({"mcp__alpha.lookup", "mcp__beta.lookup"}),
            frozenset({"mcp__alpha.lookup", "mcp__beta.lookup"}),
        )
        # Stage 1: mcp__alpha.lookup is deferred -> not callable or forceable before discovery.
        body_deferred = {
            "model": "gpt-6.2-astra",
            "input": [
                {"role": "user", "content": "Discover and call lookup."},
                {"type": "additional_tools", "role": "developer", "tools": [_mcp_ns("mcp__alpha", deferred=True)]},
            ],
        }
        cat1 = build_catalog(body_deferred, allowed=cfg.allowed, parallel_safe=cfg.parallel_safe)
        self.assertEqual(cat1.public(), [])
        with self.assertRaises(Invalid) as forced_err:
            build_catalog(
                {**body_deferred, "tool_choice": {"type": "function", "namespace": "mcp__alpha", "name": "lookup"}},
                allowed=cfg.allowed,
            )
        self.assertEqual(forced_err.exception.status, 403)

        # Stage 2: Discovery snapshot activates mcp__alpha.lookup and mcp__beta.lookup.
        body_discovered = {
            "model": "gpt-6.2-astra",
            "input": [
                {"role": "user", "content": "Discover and call lookup."},
                {"type": "additional_tools", "role": "developer", "tools": [_mcp_ns("mcp__alpha", deferred=True)]},
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [_mcp_ns("mcp__alpha"), _mcp_ns("mcp__beta")],
                },
            ],
        }
        cat2 = build_catalog(body_discovered, allowed=cfg.allowed, parallel_safe=cfg.parallel_safe)
        self.assertNotEqual(cat1.catalog_id, cat2.catalog_id)
        self.assertEqual([e.qualified_name for e in cat2.entries], ["mcp__alpha.lookup", "mcp__beta.lookup"])
        refs = {e.qualified_name: e.ref for e in cat2.entries}

        # Parallel same-name calls across two MCP namespaces succeed cleanly.
        proposal = json.dumps({
            "type": MARKER,
            "request_id": "req_m4",
            "catalog_id": cat2.catalog_id,
            "actions": [
                {"tool_ref": refs["mcp__alpha.lookup"], "kind": "function", "arguments": {"key": "A"}},
                {"tool_ref": refs["mcp__beta.lookup"], "kind": "function", "arguments": {"key": "B"}},
            ],
        })
        actions = parse_proposal(proposal, request_id="req_m4", catalog=cat2)
        self.assertEqual([(a["namespace"], a["name"]) for a in actions], [(("mcp__alpha",), "lookup"), (("mcp__beta",), "lookup")])

        # Stage 3: Revocation snapshot removes mcp__beta.lookup -> cannot call or reuse old catalog_id.
        body_revoked = {
            "model": "gpt-6.2-astra",
            "input": [
                *body_discovered["input"],
                {"type": "additional_tools", "role": "developer", "tools": [_mcp_ns("mcp__alpha")]},
            ],
        }
        cat3 = build_catalog(body_revoked, allowed=cfg.allowed, parallel_safe=cfg.parallel_safe)
        self.assertNotEqual(cat2.catalog_id, cat3.catalog_id)
        self.assertEqual([e.qualified_name for e in cat3.entries], ["mcp__alpha.lookup"])
        with self.assertRaises(Invalid) as stale_err:
            parse_proposal(proposal, request_id="req_m4", catalog=cat3)
        self.assertEqual(stale_err.exception.status, 502)

        # Catalog change also invalidates DesktopContinuations resume_contract.
        journal = CallJournal()
        cont = DesktopContinuations()
        call_a = prepare_agent(
            {**body_discovered, "store": False, "prompt_cache_key": "mcp-dyn"},
            cfg, journal, "owner", candidates=(("A", "gen"),), desktop=True,
        )
        call_a.agent_turn = ((*call_a.agent_turn[0], "A", "gen"), call_a.agent_turn[1], call_a.agent_turn[2])
        call_a.verified_child_handle = "handle-mcp"
        wire_item = {
            "type": "function_call", "id": "fc_1", "call_id": "call_1",
            "name": "lookup", "namespace": "mcp__alpha", "status": "completed",
            "arguments": '{"key":"A"}',
        }
        journal.record(call_a.agent_turn[0], call_a.agent_turn[1], [wire_item])
        cont.remember(call_a, [wire_item], now=10.0)
        # Next request revokes mcp__beta -> resume_contract changes -> continuation must NOT be reused!
        call_b = prepare_agent(
            {
                "model": "gpt-6.2-astra",
                "store": False,
                "prompt_cache_key": "mcp-dyn",
                "input": [
                    *body_discovered["input"],
                    wire_item,
                    {"type": "function_call_output", "call_id": "call_1", "output": "alpha-val"},
                    {"type": "additional_tools", "role": "developer", "tools": [_mcp_ns("mcp__alpha")]},
                ],
            },
            cfg, journal, "owner", candidates=(("A", "gen"),), desktop=True,
        )
        self.assertIsNone(cont.claim(call_b, now=11.0))

    def test_subagent_parallel_message_wait_interrupt_and_aggregation_over_http(self):
        """Exercise parallel subagent spawn/send/wait/interrupt/close + interactive async tools over HTTP."""
        token = secrets.token_urlsafe(32)
        subagent_tools = [
            {
                "type": "namespace",
                "name": "multi_agent_v1",
                "description": "Client-local subagent coordination.",
                "tools": [
                    {
                        "type": "function",
                        "name": "spawn_agent",
                        "strict": True,
                        "parameters": {
                            "type": "object",
                            "properties": {"task": {"type": "string"}},
                            "required": ["task"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "type": "function",
                        "name": "send_input",
                        "strict": True,
                        "parameters": {
                            "type": "object",
                            "properties": {"agent_id": {"type": "string"}, "message": {"type": "string"}},
                            "required": ["agent_id", "message"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "type": "function",
                        "name": "wait_agent",
                        "async": True,
                        "strict": True,
                        "parameters": {
                            "type": "object",
                            "properties": {"agent_ids": {"type": "array", "items": {"type": "string"}}},
                            "required": ["agent_ids"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "type": "function",
                        "name": "close_agent",
                        "strict": True,
                        "parameters": {
                            "type": "object",
                            "properties": {"agent_id": {"type": "string"}},
                            "required": ["agent_id"],
                            "additionalProperties": False,
                        },
                    },
                ],
            },
            {
                "type": "namespace",
                "name": "functions",
                "description": "Interactive client tools.",
                "tools": [
                    {
                        "type": "function",
                        "name": "request_user_input_async",
                        "async": True,
                        "strict": True,
                        "parameters": {
                            "type": "object",
                            "properties": {"question": {"type": "string"}},
                            "required": ["question"],
                            "additionalProperties": False,
                        },
                    },
                ],
            },
        ]
        allowed = frozenset({
            "multi_agent_v1.spawn_agent",
            "multi_agent_v1.send_input",
            "multi_agent_v1.wait_agent",
            "multi_agent_v1.close_agent",
            "functions.request_user_input_async",
        })
        parallel_safe = frozenset({"multi_agent_v1.spawn_agent", "multi_agent_v1.wait_agent"})
        profile = Profile.codex_desktop(
            AgentConfig(allowed, parallel_safe), models=(MODEL, "gpt-6.2-astra")
        )
        server, rt = start_native(0, token, lanes=("A",), native_timeout=30, profile=profile)
        rt.verified_generations = {"A": "gen-m4"}
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        # Round plan:
        # 0: spawn 2 parallel subagents
        # 1: send_input to agent_2
        # 2: wait_agent for both
        # 3: close_agent (interrupt/close agent_2)
        # 4: request_user_input_async
        # 5: final aggregated summary
        round_no = [0]

        def post(body):
            req = Request(
                f"http://127.0.0.1:{server.server_port}/v1/responses",
                data=json.dumps(body).encode("utf-8"),
                headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            )
            with urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())

        def exchange(pool, body):
            fut = pool.submit(post, body)
            err = []
            while not fut.done():
                work = rt.get_for({"A": "gen-m4"})
                if work is None:
                    threading.Event().wait(0.002)
                    continue
                call, lane = work
                try:
                    self.assertTrue(rt.dispatch(call))
                    call.route = (lane, "gen-m4", call.native_lease.mid)
                    rt.sent(call)
                    rt.taken(call)
                    _, history, cat = call.agent_turn
                    refs = {e.qualified_name: e.ref for e in cat.entries}
                    idx = round_no[0]
                    round_no[0] += 1
                    if idx == 0:
                        actions = [
                            {"tool_ref": refs["multi_agent_v1.spawn_agent"], "kind": "function", "arguments": {"task": "check file A"}},
                            {"tool_ref": refs["multi_agent_v1.spawn_agent"], "kind": "function", "arguments": {"task": "check file B"}},
                        ]
                    elif idx == 1:
                        actions = [
                            {"tool_ref": refs["multi_agent_v1.send_input"], "kind": "function", "arguments": {"agent_id": "ag_2", "message": "also check footer"}},
                        ]
                    elif idx == 2:
                        actions = [
                            {"tool_ref": refs["multi_agent_v1.wait_agent"], "kind": "function", "arguments": {"agent_ids": ["ag_1", "ag_2"]}},
                        ]
                    elif idx == 3:
                        actions = [
                            {"tool_ref": refs["multi_agent_v1.close_agent"], "kind": "function", "arguments": {"agent_id": "ag_2"}},
                        ]
                    elif idx == 4:
                        actions = [
                            {"tool_ref": refs["functions.request_user_input_async"], "kind": "function", "arguments": {"question": "Confirm summary scope?"}},
                        ]
                    else:
                        self.assertIn("ALPHA_RESULT", history.text)
                        self.assertIn("BETA_CANCELLED", history.text)
                        self.assertIn("USER_CONFIRMED", history.text)
                        actions = None
                    answer = (
                        json.dumps({
                            "type": MARKER,
                            "request_id": call.id,
                            "catalog_id": cat.catalog_id,
                            "actions": actions,
                        })
                        if actions
                        else "AGGREGATED: ALPHA_RESULT + BETA_CANCELLED + USER_CONFIRMED"
                    )
                    res = complete(call, answer)
                    self.assertTrue(call.finish(200, res))
                    rt.acknowledge(call)
                except Exception as exc:  # noqa: BLE001
                    err.append(exc)
                    call.finish(500, {"error": {"code": "m4_err", "message": str(exc)}})
            if err:
                raise err[0]
            return fut.result(timeout=10)

        body = {
            "model": MODEL,
            "store": False,
            "prompt_cache_key": "m4-subagents",
            "tools": subagent_tools,
            "input": [{"role": "user", "content": "Run two parallel subagents, coordinate, and aggregate."}],
        }
        with ThreadPoolExecutor(max_workers=1) as pool:
            # Round 0: parallel spawn -> 2 calls
            _, r0 = exchange(pool, body)
            self.assertEqual(len(r0["output"]), 2)
            # Parent cannot skip one of the parallel outputs (fails with 409).
            incomplete_body = {
                **body,
                "input": [
                    *body["input"],
                    *r0["output"],
                    {"type": "function_call_output", "call_id": r0["output"][0]["call_id"], "output": '{"agent_id":"ag_1"}'},
                ],
            }
            with self.assertRaises(HTTPError) as conflict:
                post(incomplete_body)
            self.assertEqual(conflict.exception.code, 409)

            # Submit both outputs out of order (reversed).
            body["input"].extend([
                *r0["output"],
                {"type": "function_call_output", "call_id": r0["output"][1]["call_id"], "output": '{"agent_id":"ag_2"}'},
                {"type": "function_call_output", "call_id": r0["output"][0]["call_id"], "output": '{"agent_id":"ag_1"}'},
            ])
            # Round 1: send_input
            _, r1 = exchange(pool, body)
            body["input"].extend([
                r1["output"][0],
                {"type": "function_call_output", "call_id": r1["output"][0]["call_id"], "output": "delivered"},
            ])
            # Round 2: wait_agent
            _, r2 = exchange(pool, body)
            body["input"].extend([
                r2["output"][0],
                {"type": "function_call_output", "call_id": r2["output"][0]["call_id"], "output": "ag_1=ALPHA_RESULT; ag_2=running"},
            ])
            # Round 3: close_agent
            _, r3 = exchange(pool, body)
            body["input"].extend([
                r3["output"][0],
                {"type": "function_call_output", "call_id": r3["output"][0]["call_id"], "output": "ag_2=BETA_CANCELLED"},
            ])
            # Round 4: request_user_input_async
            _, r4 = exchange(pool, body)
            body["input"].extend([
                r4["output"][0],
                {"type": "function_call_output", "call_id": r4["output"][0]["call_id"], "output": "USER_CONFIRMED"},
            ])
            # Round 5: final aggregated answer
            _, r5 = exchange(pool, body)
            self.assertEqual(
                r5["output"][0]["content"][0]["text"],
                "AGGREGATED: ALPHA_RESULT + BETA_CANCELLED + USER_CONFIRMED",
            )
            summary = rt.session_ledger.summary(rt.owner_scope)
            self.assertEqual(summary["turns"], 6)
            self.assertEqual(summary["active"], 0)

    def test_protected_encrypted_collaboration_tools_remain_fail_closed(self):
        protected_tool = {
            "type": "namespace",
            "name": "collaboration",
            "tools": [{
                "type": "function",
                "name": "spawn_agent",
                "parameters": {
                    "type": "object",
                    "properties": {"prompt": {"type": "string", "encrypted": True}},
                    "required": ["prompt"],
                    "additionalProperties": False,
                },
            }],
        }
        with self.assertRaises(Invalid) as err:
            build_catalog({"tools": [protected_tool]}, allowed=["collaboration.spawn_agent"])
        self.assertEqual(err.exception.code, "unsupported_protected_tool_schema")


if __name__ == "__main__":
    unittest.main()
