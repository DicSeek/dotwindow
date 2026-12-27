"""Real unmodified Codex L1 probe: two stdio MCP servers exposing the SAME tool name.

Verifies namespace isolation (mcp__alpha.dotwindow_fixture vs mcp__beta.dotwindow_fixture),
parallel read-only issuance, independent stdio execution returning distinct values,
and exact result pairing through the production DotWindow gateway.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO / "scripts"))

from codex_parity_probe import brief_error, declarations, sandbox_env, wire


def _write_mcp_server(path: Path, tag: str):
    code = f'''"""Inert stdio MCP server returning {tag} only."""
import json, sys
for raw in sys.stdin.buffer:
    try:
        msg = json.loads(raw)
        mid = msg.get("id")
        if mid is None:
            continue
        method = msg.get("method")
        p = msg.get("params", {{}})
        if method == "initialize":
            res = {{"protocolVersion": p["protocolVersion"], "capabilities": {{"tools": {{}}}},
                    "serverInfo": {{"name": "inert-{tag}", "version": "1"}}}}
        elif method == "tools/list":
            res = {{"tools": [{{"name": "dotwindow_fixture", "description": "Inert same-name tool ({tag}).",
                               "inputSchema": {{"type": "object", "properties": {{
                                   "value": {{"type": "string", "enum": ["fixture"]}}}},
                                   "required": ["value"], "additionalProperties": False}},
                               "annotations": {{"readOnlyHint": True}}}}]}}
        elif method == "tools/call" and p.get("name") == "dotwindow_fixture" and p.get("arguments") == {{"value": "fixture"}}:
            res = {{"content": [{{"type": "text", "text": "fixture-{tag}"}}], "isError": False}}
        elif method == "ping":
            res = {{}}
        else:
            print(json.dumps({{"jsonrpc": "2.0", "id": mid, "error": {{"code": -32601, "message": "Unsupported"}}}}), flush=True)
            continue
        print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": res}}), flush=True)
    except Exception:
        continue
'''
    path.write_text(code, encoding="utf-8")


def run(exe: Path, evidence: Path | None = None) -> dict:
    from windowbridge.api.agent_turn import AgentConfig
    from windowbridge.api.bridge import complete
    from windowbridge.api.profiles import Profile
    from windowbridge.responses_api import start
    from windowbridge.responses_protocol import MODEL

    allowed = frozenset({"mcp__alpha.dotwindow_fixture", "mcp__beta.dotwindow_fixture"})
    state = {
        "layer": "L1",
        "backend": "production-agent-gateway-with-synthetic-Dot",
        "client_model": MODEL,
        "allowed": sorted(allowed),
        "requests": 0,
        "dispatches": 0,
        "observed_servers": [],
        "passed": False,
    }
    with tempfile.TemporaryDirectory(prefix="dw-m4-mcp-l1-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        work = root / "mcp-iso"
        work.mkdir()
        srv_a = root / "mcp_alpha.py"
        srv_b = root / "mcp_beta.py"
        _write_mcp_server(srv_a, "alpha")
        _write_mcp_server(srv_b, "beta")
        token = secrets.token_urlsafe(32)
        env = sandbox_env(root, token)
        profile = Profile.codex_desktop(AgentConfig(allowed, allowed), models=(MODEL,))
        server, rt = start(
            0, token, native=True, lanes=("A",), native_timeout=60,
            profile=profile,
            resource_path=str(root / "resources.sqlite"),
            scheduler_path=str(root / "scheduler.sqlite"),
        )
        rt.verified_generations = {"A": "gen-m4-mcp"}
        stop = threading.Event()
        errors = []
        emitted = {}

        def worker():
            try:
                while not stop.wait(0.01):
                    pair = rt.get_for({"A": "gen-m4-mcp"})
                    if not pair:
                        continue
                    call, lane = pair
                    if not rt.dispatch(call):
                        raise RuntimeError("dispatch_failed")
                    call.route = (lane, "gen-m4-mcp", call.native_lease.mid)
                    rt.sent(call)
                    rt.taken(call)
                    state["requests"] += 1
                    state["dispatches"] += 1
                    _, hist, cat = call.agent_turn
                    if state["dispatches"] == 1:
                        by_name = {e.qualified_name: e for e in cat.entries}
                        state["declared_tools"] = sorted(by_name)
                        if set(by_name) != set(allowed):
                            answer = "MISSING_SAME_NAME_MCP"
                        else:
                            answer = wire({
                                "type": "dotwindow.agent.proposal.v3",
                                "request_id": call.id,
                                "catalog_id": cat.catalog_id,
                                "actions": [
                                    {"tool_ref": by_name["mcp__alpha.dotwindow_fixture"].ref,
                                     "kind": "function", "arguments": {"value": "fixture"}},
                                    {"tool_ref": by_name["mcp__beta.dotwindow_fixture"].ref,
                                     "kind": "function", "arguments": {"value": "fixture"}},
                                ],
                            })
                    elif state["dispatches"] == 2:
                        outs = {
                            i["call_id"]: wire(i["output"])
                            for i in hist.items
                            if i.get("type") == "function_call_output"
                        }
                        alpha_ok = "fixture-alpha" in outs.get(emitted.get("mcp__alpha"), "")
                        beta_ok = "fixture-beta" in outs.get(emitted.get("mcp__beta"), "")
                        cross_clean = (
                            "fixture-beta" not in outs.get(emitted.get("mcp__alpha"), "")
                            and "fixture-alpha" not in outs.get(emitted.get("mcp__beta"), "")
                        )
                        state["isolation_verified"] = bool(alpha_ok and beta_ok and cross_clean)
                        answer = "DUAL_MCP_ISOLATION_OK" if state["isolation_verified"] else "ISOLATION_FAILED"
                    else:
                        raise RuntimeError("unexpected_dispatch")
                    res = complete(call, answer)
                    if state["dispatches"] == 1:
                        for item in res["output"]:
                            if item.get("type") == "function_call":
                                emitted[item["namespace"]] = item["call_id"]
                    call.finish(200, res)
                    rt.acknowledge(call)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")

        th = threading.Thread(target=worker, daemon=True)
        th.start()
        try:
            config = [
                "features.code_mode=false",
                "features.code_mode_only=false",
                "features.code_mode_only_strict_3p_tools=false",
                "features.code_mode_tool_search=false",
                "features.tool_search=false",
                "features.tool_search_always_defer_mcp_tools=false",
                'model_provider="fixture"',
                'model_providers.fixture.name="Dual MCP Isolation Fixture"',
                f'model_providers.fixture.base_url="http://127.0.0.1:{server.server_port}/v1"',
                'model_providers.fixture.env_key="DW_LOCAL_TEST"',
                'model_providers.fixture.wire_api="responses"',
                "model_providers.fixture.request_max_retries=0",
                "model_providers.fixture.stream_max_retries=0",
                'web_search="disabled"',
                "analytics.enabled=false",
                "feedback.enabled=false",
                "check_for_update_on_startup=false",
                'sandbox_mode="read-only"',
                "[mcp_servers.alpha]",
                "command=" + json.dumps(Path(sys.executable).as_posix(), ensure_ascii=False),
                "args=" + json.dumps(["-I", "-S", "-B", srv_a.as_posix()], ensure_ascii=False),
                "[mcp_servers.beta]",
                "command=" + json.dumps(Path(sys.executable).as_posix(), ensure_ascii=False),
                "args=" + json.dumps(["-I", "-S", "-B", srv_b.as_posix()], ensure_ascii=False),
            ]
            (root / "codex_home" / "config.toml").write_text("\n".join(config) + "\n", encoding="utf-8")
            state["codex_version"] = subprocess.check_output(
                [str(exe), "--version"], cwd=work, env=env, text=True, timeout=15
            ).strip()
            proc = subprocess.run(
                [
                    str(exe), "exec", "--ephemeral", "--skip-git-repo-check",
                    "--sandbox", "read-only", "--json", "-m", MODEL,
                    "Call both dotwindow_fixture tools on alpha and beta with value fixture.",
                ],
                cwd=work, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, timeout=80, check=False,
            )
            state["exit"] = proc.returncode
            state["worker_errors"] = errors
            state["stderr_tags"] = brief_error(proc.stderr.decode(errors="replace"))
            mcp_done = []
            terminal_ok = False
            for line in proc.stdout.splitlines():
                if not line.startswith(b"{"):
                    continue
                row = json.loads(line)
                if row.get("type") == "item.completed":
                    item = row.get("item", {})
                    if item.get("type") == "mcp_tool_call":
                        mcp_done.append((item.get("server"), item.get("tool"), item.get("status")))
                    if item.get("type") == "agent_message" and item.get("text") == "DUAL_MCP_ISOLATION_OK":
                        terminal_ok = True
            state["mcp_completed"] = sorted(mcp_done)
            state["terminal_confirmed"] = terminal_ok
            state["passed"] = bool(
                proc.returncode == 0
                and not errors
                and state["dispatches"] == 2
                and state.get("isolation_verified")
                and terminal_ok
                and sorted(mcp_done) == [
                    ("alpha", "dotwindow_fixture", "completed"),
                    ("beta", "dotwindow_fixture", "completed"),
                ]
            )
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            th.join(2)
            rt.close()
            if evidence is not None:
                evidence.parent.mkdir(parents=True, exist_ok=True)
                evidence.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return state


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--codex", required=True, type=Path)
    ap.add_argument("--evidence", type=Path)
    args = ap.parse_args()
    out = run(args.codex.resolve(strict=True), args.evidence)
    print(json.dumps(out, indent=2, ensure_ascii=True))
    sys.exit(0 if out["passed"] else 1)
