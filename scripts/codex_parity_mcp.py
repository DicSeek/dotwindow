"""Stock Codex -> production gateway -> inert stdio MCP loop, synthetic Dot only.

No shell tools are eligible. The only eligible per-turn proposal is the fixed
read-only MCP fixture, and the stateless provider never sees real account details.
JSON output contains only contract fields and outcome counters.
"""

import argparse
import json
import secrets
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from codex_parity_probe import brief_error, declarations, sandbox_env, wire

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

TOOL = "dotwindow_fixture"
NAMESPACE = "mcp__dwqa"
ARGS = {"value": "fixture"}
DONE = "FIXTURE_MCP_OBSERVED"
RESULT = "fixture-ok"


def _observe_result(actual):
    # The stock CLI reports one bounded metadata text part followed by the inert
    # stdio MCP server's exact content. CLI completion is independently checked.
    return (
        isinstance(actual, list)
        and len(actual) == 2
        and all(
            isinstance(part, dict) and part.get("type") == "text" for part in actual
        )
        and isinstance(actual[0].get("text"), str)
        and 0 < len(actual[0]["text"]) <= 100
        and actual[1].get("text") == RESULT
    )


def run(exe, *, direct=False, model="gpt-6.2-astra"):
    # Imports are delayed so --help does not require Windows bridge dependencies.
    from windowbridge.api.agent_turn import AgentConfig
    from windowbridge.api.bridge import complete
    from windowbridge.responses_api import start
    from windowbridge.responses_protocol import Invalid

    state = {
        "layer": "L1",
        "backend": "production-agent-gateway-with-synthetic-Dot",
        "sandbox": "read-only",
        "client_model": model,
        "direct_tool_presentation_requested": direct,
        "allowed": [NAMESPACE + "." + TOOL],
        "requests": 0,
        "dispatches": 0,
        "fixture_declarations": [],
        "cli_mcp_completed": [],
        "http_errors": [],
        "result_status": "not_started",
        "passed": False,
    }
    with tempfile.TemporaryDirectory(prefix="dw-mcp-l1-") as d:
        root = Path(d)
        work = root / "synthetic-empty"
        work.mkdir()
        token = secrets.token_urlsafe(32)
        env = sandbox_env(root, token)
        server, rt = start(
            0,
            token,
            native=True,
            lanes=("A",),
            native_timeout=50,
            codex_agent=AgentConfig(frozenset(state["allowed"])),
            resource_path=str(root / "resources.sqlite"),
            scheduler_path=str(root / "scheduler.sqlite"),
        )
        generation = "synthetic-inert-mcp"
        rt.verified_generations = {"A": generation}
        cls = server.RequestHandlerClass
        read, write = cls.read_body, cls.write
        stop = threading.Event()
        emitted = {}

        def observe(self, *args, **kwargs):
            body = read(self, *args, **kwargs)
            if not isinstance(body, dict):
                return body
            state["requests"] += 1
            if state["requests"] > 2:
                raise Invalid(
                    "Only two synthetic requests are expected.",
                    "fixture_round_limit",
                    409,
                )
            if state["requests"] == 1:
                state["tool_declarations_observed"] = declarations(body)
                state["fixture_declarations"] = [
                    row
                    for row in declarations(body)
                    if (TOOL in row[3] or "dwqa" in ".".join(row[1]))
                ]
            else:
                result = [
                    item
                    for item in body.get("input", [])
                    if item.get("type") == "function_call_output"
                ]
                state["raw_result_count"] = len(result)
                if len(result) == 1:
                    state["raw_result_fields"] = sorted(result[0])
                    state["raw_result_output_type"] = type(
                        result[0].get("output")
                    ).__name__
                    state["raw_result_call_matches"] = result[0].get(
                        "call_id"
                    ) == emitted.get("call_id")
            return body

        def observe_error(self, code, obj):
            if (
                code >= 400
                and isinstance(obj, dict)
                and isinstance(obj.get("error"), dict)
            ):
                err = obj["error"]
                state["http_errors"].append([code, err.get("code"), err.get("param")])
            return write(self, code, obj)

        def model_loop():
            while not stop.wait(0.01):
                pair = rt.get_for({"A": generation})
                if not pair:
                    continue
                call, lane = pair
                try:
                    if not rt.dispatch(call):
                        raise RuntimeError("not dispatched")
                    call.route = (lane, generation, call.native_lease.mid)
                    rt.sent(call)
                    rt.taken(call)
                    state["dispatches"] += 1
                    _, hist, cat = call.agent_turn
                    if state["dispatches"] == 1:
                        entries = cat.public()
                        if (
                            len(entries) != 1
                            or entries[0].get("name") != TOOL
                            or entries[0].get("namespace") != [NAMESPACE]
                        ):
                            state["result_status"] = "fixture_declaration_unavailable"
                            answer = "FIXTURE_NOT_DECLARED"
                        else:
                            answer = wire(
                                {
                                    "type": "dotwindow.agent.proposal.v3",
                                    "request_id": call.id,
                                    "catalog_id": cat.catalog_id,
                                    "actions": [
                                        {
                                            "tool_ref": entries[0]["tool_ref"],
                                            "kind": "function",
                                            "arguments": ARGS,
                                        }
                                    ],
                                }
                            )
                    elif state["dispatches"] == 2:
                        results = [
                            i
                            for i in hist.items
                            if i.get("type") == "function_call_output"
                        ]
                        old = [
                            i for i in hist.items if i.get("type") == "function_call"
                        ]
                        state["replay_call_matches"] = len(old) == 1 and all(
                            old[0].get(key) == emitted[key]
                            for key in ("call_id", "name", "namespace")
                        )
                        good = (
                            state["replay_call_matches"]
                            and len(results) == 1
                            and results[0].get("call_id") == emitted.get("call_id")
                            and _observe_result(results[0].get("output"))
                        )
                        state["result_status"] = (
                            "fixture_round_trip"
                            if good
                            else "unverified_fixture_result"
                        )
                        answer = DONE if good else "FIXTURE_FAILED"
                    else:
                        raise RuntimeError("unexpected dispatch")
                    child = getattr(call, "astra_child", None) or {
                        "alias": "fixture",
                        "model": model,
                        "effort": None,
                    }
                    is_child = bool(getattr(call, "astra_child", None))
                    receive = wire(
                        {
                            "mid": call.native_lease.mid,
                            "alias": child["alias"],
                            "ok": True,
                            "model": child["model"],
                            "reasoning_effort": child["effort"],
                            "reply": answer,
                            "handle": "fixture:" + child["alias"],
                        }
                    )
                    response = complete(call, receive if is_child else answer)
                    if state["dispatches"] == 1 and answer != "FIXTURE_NOT_DECLARED":
                        emitted.update(response["output"][0])
                        state["emitted_shape"] = sorted(emitted)
                    call.finish(200, response)
                    rt.acknowledge_route(*call.route)
                except (
                    RuntimeError,
                    ValueError,
                    TypeError,
                    AttributeError,
                    KeyError,
                ) as exc:
                    state["fixture_failure"] = [
                        type(exc).__name__,
                        getattr(exc, "code", None),
                        getattr(exc, "param", None),
                    ]
                    call.finish(
                        502,
                        {
                            "error": {
                                "code": "fixture_failure",
                                "message": "Synthetic fixture failed.",
                            }
                        },
                    )

        cls.read_body, cls.write = observe, observe_error
        thread = threading.Thread(target=model_loop, daemon=True)
        thread.start()
        try:
            fixture = (REPO / "scripts" / "codex_inert_mcp.py").resolve(strict=True)
            config = [
                'model_provider="fixture"',
                'model_providers.fixture.name="Inert MCP fixture"',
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
                "[mcp_servers.dwqa]",
                "command="
                + json.dumps(Path(sys.executable).as_posix(), ensure_ascii=False),
                "args="
                + json.dumps(
                    ["-I", "-S", "-B", fixture.as_posix()], ensure_ascii=False
                ),
            ]
            if direct:
                config[0:0] = [
                    "features.code_mode=false",
                    "features.code_mode_only=false",
                    "features.code_mode_only_strict_3p_tools=false",
                    "features.code_mode_tool_search=false",
                    "features.tool_search=false",
                    "features.tool_search_always_defer_mcp_tools=false",
                ]
            (root / "codex_home" / "config.toml").write_text(
                "\n".join(config) + "\n", encoding="utf-8"
            )
            state["codex_version"] = subprocess.check_output(
                [str(exe), "--version"], cwd=work, env=env, text=True, timeout=15
            ).strip()
            listed = subprocess.run(
                [str(exe), "mcp", "list", "--json"],
                cwd=work,
                env=env,
                capture_output=True,
                check=False,
                timeout=15,
            )
            state["mcp_list_status"] = listed.returncode
            if listed.returncode == 0:
                items = json.loads(listed.stdout)
                state["mcp_list_fixture_enabled"] = (
                    any(
                        row.get("name") == "dwqa" and row.get("enabled") is True
                        for row in items
                    )
                    if isinstance(items, list)
                    else False
                )
            proc = subprocess.run(
                [
                    str(exe),
                    "exec",
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "--sandbox",
                    "read-only",
                    "--json",
                    "-m",
                    model,
                    "Only call the fixed read-only test fixture dotwindow_fixture with value fixture, then confirm its result.",
                ],
                cwd=work,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
                timeout=80,
            )
            state["exit"] = proc.returncode
            stderr = proc.stderr.decode(errors="replace")
            state["cli_stderr_tags"] = brief_error(stderr)
            state["cli_mcp_diagnostics"] = [
                x
                for x in (
                    "MCP",
                    "handshake",
                    "initialize",
                    "startup",
                    "stdio",
                    "disabled",
                    "not found",
                )
                if x.lower() in stderr.lower()
            ]
            state["cli_event_types"] = []
            for line in proc.stdout.splitlines():
                if not line.startswith(b"{"):
                    continue
                row = json.loads(line)
                state["cli_event_types"].append(row.get("type"))
                if row.get("type") in ("error", "warning"):
                    state["cli_stderr_tags"].extend(brief_error(row.get("message", "")))
                if row.get("type") == "item.completed":
                    item = row.get("item", {})
                    if item.get("type") == "mcp_tool_call":
                        state["cli_mcp_completed"].append(
                            {
                                "status": item.get("status"),
                                "fixture_exact": item.get("server") == "dwqa"
                                and item.get("tool") == TOOL,
                                "arguments_exact": item.get("arguments") == ARGS,
                                "no_error": not item.get("error"),
                            }
                        )
                    if item.get("type") == "agent_message" and item.get("text") == DONE:
                        state["cli_terminal_confirmed"] = True
            state["passed"] = (
                proc.returncode == 0
                and state["requests"] == state["dispatches"] == 2
                and state["result_status"] == "fixture_round_trip"
                and state.get("cli_terminal_confirmed", False)
                and state.get("raw_result_call_matches", False)
                and len(state["cli_mcp_completed"]) == 1
                and state["cli_mcp_completed"][0]["status"] == "completed"
                and all(
                    state["cli_mcp_completed"][0][k]
                    for k in ("fixture_exact", "arguments_exact", "no_error")
                )
            )
        except subprocess.TimeoutExpired:
            state["result_status"] = "client_timeout"
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            thread.join(2)
            rt.close()
    return state


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--codex", required=True, type=Path)
    p.add_argument(
        "--direct",
        action="store_true",
        help="Request direct tool presentation only in temp profile",
    )
    p.add_argument(
        "--model", choices=("gpt-6.2-astra", "dot-window"), default="gpt-6.2-astra"
    )
    args = p.parse_args()
    result = run(args.codex.resolve(strict=True), direct=args.direct, model=args.model)
    print(json.dumps(result, indent=2, ensure_ascii=True))
    sys.exit(0 if result["passed"] else 1)
