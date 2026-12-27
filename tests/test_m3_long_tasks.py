"""M3 acceptance: 10 independent 20+ turn long tasks, restart recovery, forks, and honest local summaries."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from windowbridge.api.agent_history import CallJournal, normalize_history
from windowbridge.api.agent_turn import AgentConfig, DesktopContinuations
from windowbridge.api.bridge import complete
from windowbridge.api.history_summary import (
    FORBIDDEN_OFFICIAL_TYPES,
    SUMMARY_KIND,
    SummaryError,
    summarize_history,
)
from windowbridge.api.http import start_native
from windowbridge.api.profiles import Profile
from windowbridge.api.tool_catalog import MARKER


TOOLS = [{
    "type": "namespace",
    "name": "workspace",
    "tools": [{
        "type": "function",
        "name": "read_step",
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {"step": {"type": "integer"}},
            "required": ["step"],
            "additionalProperties": False,
        },
    }],
}]


class M3LongTaskAndSummaryTests(unittest.TestCase):
    def test_ten_independent_twenty_turn_long_tasks_with_restart_and_fork_isolation(self):
        """10 independent sessions x 20 tool rounds + final answer (210 HTTP turns) over loopback SQLite.

        Each task restarts the HTTP gateway mid-session (after round 10), resumes its
        durable child handle via DPAPI Ledger without duplicate tool execution, and
        verifies that a branch fork invalidates continuation reuse and is recorded in SessionLedger.
        """
        token = secrets.token_urlsafe(32)
        profile = Profile.codex_desktop(
            AgentConfig(frozenset({"workspace.read_step"})),
            models=("gpt-6.2-astra",),
        )
        with TemporaryDirectory(prefix="dw-m3-long-") as tmp:
            root = Path(tmp)
            res_db = root / "resources.sqlite"
            sched_db = root / "scheduler.sqlite"
            total_resumes = 0
            total_dispatches = 0

            def start_gateway():
                srv, rt = start_native(
                    0,
                    token,
                    lanes=("A",),
                    native_timeout=60,
                    resource_path=res_db,
                    scheduler_path=sched_db,
                    profile=profile,
                )
                rt.desktop_priority = True
                rt.verified_generations = {"A": "gen-m3"}
                cont = DesktopContinuations(ledger=rt.session_ledger.ledger)
                return srv, rt, cont

            def post(port, body):
                req = Request(
                    f"http://127.0.0.1:{port}/v1/responses",
                    data=json.dumps(body).encode("utf-8"),
                    headers={
                        "Authorization": "Bearer " + token,
                        "Content-Type": "application/json",
                    },
                )
                with urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read())

            def exchange(pool, srv, rt, cont, body, *, step, task_idx, expected_resumed):
                nonlocal total_resumes, total_dispatches
                future = pool.submit(post, srv.server_port, body)
                worker_err = []
                while not future.done():
                    work = rt.get_for({"A": "gen-m3"})
                    if work is None:
                        threading.Event().wait(0.002)
                        continue
                    call, lane = work
                    try:
                        delta = cont.claim(call, time.time())
                        if expected_resumed:
                            self.assertIsNotNone(delta, f"task={task_idx} step={step}")
                            total_resumes += 1
                        else:
                            self.assertIsNone(delta, f"task={task_idx} step={step}")
                        self.assertTrue(rt.dispatch(call))
                        call.route = (lane, "gen-m3", call.native_lease.mid)
                        rt.sent(call)
                        rt.taken(call)
                        total_dispatches += 1
                        _, history, catalog = call.agent_turn
                        if step < 20:
                            reply = json.dumps({
                                "type": MARKER,
                                "request_id": call.id,
                                "catalog_id": catalog.catalog_id,
                                "actions": [{
                                    "tool_ref": catalog.entries[0].ref,
                                    "kind": "function",
                                    "arguments": {"step": step},
                                }],
                            })
                        else:
                            reply = f"TASK_{task_idx}_DONE_20_TURNS"
                        child = call.astra_child
                        wrapped = json.dumps({
                            "mid": call.native_lease.mid,
                            "alias": child["alias"],
                            "ok": True,
                            "handle": f"m3-handle-{task_idx}",
                            "model": child["model"],
                            "reasoning_effort": child["effort"],
                            "reply": reply,
                        })
                        result = complete(call, wrapped)
                        actions = [i for i in result["output"] if i["type"] == "function_call"]
                        self.assertTrue(call.finish(200, result))
                        cont.remember(call, actions, time.time())
                        rt.acknowledge(call)
                    except Exception as exc:  # noqa: BLE001
                        worker_err.append(exc)
                        call.finish(500, {"error": {"code": "m3_err", "message": str(exc)}})
                if worker_err:
                    raise worker_err[0]
                return future.result(timeout=10)

            srv, rt, cont = start_gateway()
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    for task_idx in range(10):
                        branch_key = f"m3-long-task-{task_idx:02d}"
                        body = {
                            "model": "gpt-6.2-astra",
                            "store": False,
                            "prompt_cache_key": branch_key,
                            "input": [
                                {"role": "user", "content": f"Execute 20 synthetic steps for task {task_idx}."},
                                {"type": "additional_tools", "role": "developer", "tools": TOOLS},
                            ],
                        }
                        seen_calls = set()
                        fork_snapshot = None
                        for step in range(21):
                            if step == 10:
                                # Simulate gateway process restart mid-task!
                                srv.shutdown()
                                srv.server_close()
                                srv, rt, cont = start_gateway()
                            status, resp = exchange(
                                pool, srv, rt, cont, body,
                                step=step, task_idx=task_idx,
                                expected_resumed=(step > 0),
                            )
                            self.assertEqual(status, 200)
                            if step < 20:
                                item = resp["output"][0]
                                self.assertNotIn(item["call_id"], seen_calls)
                                seen_calls.add(item["call_id"])
                                if step == 5:
                                    fork_snapshot = list(body["input"])
                                body["input"].extend([
                                    item,
                                    {
                                        "type": "function_call_output",
                                        "call_id": item["call_id"],
                                        "output": f"OBS_T{task_idx}_S{step}",
                                    },
                                ])
                            else:
                                self.assertEqual(
                                    resp["output"][0]["content"][0]["text"],
                                    f"TASK_{task_idx}_DONE_20_TURNS",
                                )
                        # Verify a forked follow-up on the same session cannot reuse the closed handle
                        # and is cleanly tracked in SessionLedger without polluting prior turns.
                        if task_idx == 0 and fork_snapshot is not None:
                            fork_body = {
                                **body,
                                "input": [
                                    *fork_snapshot,
                                    {"role": "user", "content": "Forked branch question after step 5."},
                                ],
                            }
                            status, resp = exchange(
                                pool, srv, rt, cont, fork_body,
                                step=20, task_idx=99,
                                expected_resumed=False,
                            )
                            self.assertEqual(status, 200)
                            summary = rt.session_ledger.summary(rt.owner_scope)
                            self.assertEqual(summary["active"], 0)
                            self.assertGreaterEqual(summary["turns"], 22)
                            with rt.session_ledger.ledger.transaction() as db:
                                rids = rt.session_ledger.ledger.keys(
                                    db, rt.owner_scope, "codex-desktop-turn-v1"
                                )
                            turns = [rt.session_ledger.get(rt.owner_scope, r) for r in rids]
                            self.assertTrue(any(t.parent_response_id is not None for t in turns))
                            self.assertTrue(any(t.forked_from is not None for t in turns))

                self.assertEqual(total_dispatches, 10 * 21 + 1)
                self.assertEqual(total_resumes, 10 * 20)
                final_summary = rt.session_ledger.summary(rt.owner_scope)
                self.assertEqual(final_summary["sessions"], 10)
                self.assertEqual(final_summary["active"], 0)
                self.assertEqual(final_summary["terminals"]["completed"], 211)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_honest_local_summary_safety_gates_recall_and_no_official_spoofing(self):
        journal = CallJournal()
        scope = ("owner", "m3-summary", "gpt-6.2-astra", "medium", "pol")
        marker = "RANDOM_FACT_" + secrets.token_hex(8)
        constraint = "CONSTRAINT: never modify test_measure.py; keep UTF-8 without BOM."
        items = [
            {"role": "developer", "content": constraint},
            {"role": "user", "content": f"Remember {marker} and check the module."},
        ]
        h = normalize_history({"instructions": "Follow all project rules.", "input": items})
        for step in range(4):
            action = {
                "type": "function_call",
                "id": f"fc_{step}",
                "call_id": f"call_{step}",
                "name": "read_step",
                "namespace": "workspace",
                "status": "completed",
                "arguments": json.dumps({"step": step}),
            }
            journal.record(scope, h, [action])
            items.extend([
                action,
                {
                    "type": "function_call_output",
                    "call_id": f"call_{step}",
                    "output": f"TOOL_OUTPUT_{step}_OK",
                },
            ])
            h = normalize_history(
                {"instructions": "Follow all project rules.", "input": items},
                lookup=lambda cid: journal.lookup(scope, cid),
            )
            journal.admit(scope, h)
        latest_instruction = "FINAL_INSTRUCTION: return the verified summary now."
        items.append({"role": "user", "content": latest_instruction})
        full = normalize_history(
            {"instructions": "Follow all project rules.", "input": items},
            lookup=lambda cid: journal.lookup(scope, cid),
        )

        # Safety gates must fail closed!
        with self.assertRaises(SummaryError) as err_official:
            summarize_history(full, official_format=True)
        self.assertEqual(err_official.exception.code, "official_compaction_unsupported")

        with self.assertRaises(SummaryError) as err_pending:
            summarize_history(full, pending_call_ids=("call_open",))
        self.assertEqual(err_pending.exception.code, "pending_tool_calls")

        with self.assertRaises(SummaryError) as err_writes:
            summarize_history(full, unresolved_writes=True)
        self.assertEqual(err_writes.exception.code, "unresolved_side_effects")

        with self.assertRaises(SummaryError) as err_question:
            summarize_history(full, pending_user_questions=True)
        self.assertEqual(err_question.exception.code, "pending_user_question")

        with self.assertRaises(SummaryError) as err_budget:
            summarize_history(full, max_summary_bytes=100)
        self.assertEqual(err_budget.exception.code, "summary_budget_exceeded")

        # Safe summarization preserves random facts, constraints, tool outputs, latest instruction,
        # never splits a call/output pair, and never emits official compaction/reasoning items.
        summary = summarize_history(full, keep_tail=3)
        self.assertEqual(summary.kind, SUMMARY_KIND)
        self.assertFalse(summary.official_compaction)
        self.assertEqual(summary.pending_actions, ())
        self.assertEqual(summary.source_history_digest, full.digest)
        # Tail keeps call+output pairs intact (never orphaned output).
        tail_calls = {i["call_id"] for i in summary.preserved_tail if i.get("type") == "function_call"}
        tail_outs = {i["call_id"] for i in summary.preserved_tail if i.get("type") == "function_call_output"}
        self.assertEqual(tail_calls, tail_outs)
        # Recall checks:
        self.assertIn(marker, summary.text)
        self.assertIn(constraint, summary.text)
        self.assertIn("TOOL_OUTPUT_0_OK", summary.text)
        self.assertIn(latest_instruction, summary.text)
        msg = summary.to_adapter_message()
        self.assertNotIn(msg["type"], FORBIDDEN_OFFICIAL_TYPES)
        self.assertEqual(msg["role"], "developer")
        self.assertNotIn('"type":"compaction"', summary.text)
        self.assertNotIn("encrypted_content", summary.text)


if __name__ == "__main__":
    unittest.main()
