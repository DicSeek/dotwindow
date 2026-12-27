"""Run the production PROJECT_V2 gateway with an unmodified Codex client and synthetic Dot."""

import argparse
import json
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

from codex_parity_probe import brief_error, digest, fingerprint, fixture, sandbox_env
from parity_repair_fixture import HELPER


def scripted_reply(call, step):
    operations = (
        {"op": "read", "path": "marker.txt"},
        {"op": "check", "name": "fixture red-green-build"},
        {"op": "read", "path": "measure.py"},
        {"op": "replace", "path": "measure.py", "old": "0 < n <= 8",
         "new": "0 <= n <= 8"},
        {"op": "check", "name": "fixture red-green-build"},
    )
    if step == len(operations):
        history = call.agent_turn[1].text
        if not all(value in history for value in ("FIXTURE_", "FAILED (failures=1)", "OK")):
            raise ValueError("The model did not receive the actual client evidence.")
        return "Synthetic red-green-build completed from actual client results."
    return json.dumps({"step": call.project_route.step, **operations[step]})


def verify_workspace(work, env, marker, protected_before, state):
    def run_cmd(*args):
        return subprocess.run(args, cwd=work, env=env, capture_output=True, timeout=20, check=False)

    state["marker_sha256"] = digest(marker.encode("ascii"))
    state["baseline"] = run_cmd("git", "rev-parse", "HEAD").stdout.decode().strip()
    state["protected"] = all(fingerprint(work / name) == sha for name, sha in protected_before.items())
    state["fix"] = (work / "measure.py").read_text(encoding="utf-8") == "def in_range(n):\n    return 0 <= n <= 8\n"
    state["diff"] = run_cmd("git", "diff", "--name-only").stdout.decode().strip() == "measure.py"
    if not all(state[k] for k in ("protected", "fix", "diff")):
        return False
    app = work / "fixture.pyz"
    if not zipfile.is_zipfile(app):
        return False
    with zipfile.ZipFile(app) as archive:
        if sorted(archive.namelist()) != ["__main__.py", "measure.py"]:
            return False
        if any(archive.read(name) != (work / name).read_bytes() for name in archive.namelist()):
            return False
    state["unit_exit"] = run_cmd(sys.executable, "-B", "-m", "unittest").returncode
    state["artifact_sha256"] = fingerprint(app)
    state["boundary"] = [
        run_cmd(sys.executable, "-I", str(app), str(n)).stdout.strip() == expected
        for n, expected in ((-1, b"0"), (0, b"1"), (8, b"1"), (9, b"0"))
    ]
    return state["unit_exit"] == 0 and all(state["boundary"])


def run(exe, evidence=None):
    project = str(Path(__file__).resolve().parents[1])
    if project not in sys.path:
        sys.path.insert(0, project)
    from windowbridge.api.agent_turn import AgentConfig
    from windowbridge.api.profiles import Profile
    from windowbridge.api.project_route import ProjectContinuations, envelope, receipt
    from windowbridge.responses_api import start

    token = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory(prefix="dw-project-v2-l1-", ignore_cleanup_errors=True) as temporary:
        root = Path(temporary)
        work = root / "边界 样例"
        work.mkdir()
        env = sandbox_env(root, token)
        marker = "FIXTURE_" + secrets.token_hex(20)
        fixture(work, marker, env)
        (work / "fixture.pyz").touch(exist_ok=False)
        (work / "build.py").write_text(HELPER, encoding="ascii")
        protected_before = {
            name: fingerprint(work / name)
            for name in ("test_measure.py", "marker.txt", "__main__.py", "build.py")
        }
        server, runtime = start(
            0, token, native=True, native_timeout=120, lanes=("A",),
            profile=Profile.project_v2(AgentConfig(frozenset({"functions.exec"}))),
            resource_path=str(root / "resources.sqlite"),
            scheduler_path=str(root / "scheduler.sqlite"),
        )
        runtime.verified_generations = {"A": "synthetic_generation"}
        continuations = ProjectContinuations(ledger=runtime.session_ledger.ledger)
        state = {
            "layer": "L1", "backend": "production-project-v2-with-synthetic-Dot",
            "requests": 0, "dispatches": 0, "published_tools": 0,
            "child_resumes": 0, "envelope_bytes": [], "passed": False,
        }
        stop = threading.Event()
        errors = []
        active = []

        def model():
            try:
                while not stop.wait(0.01):
                    pair = runtime.get_for({"A": "synthetic_generation"})
                    if pair is None:
                        continue
                    call, lane = pair
                    active[:] = [call]
                    if call.project_route is None:
                        raise ValueError("The explicit project profile was not selected.")
                    step = len([item for item in call.agent_turn[1].items
                                if item.get("type") == "custom_tool_call_output"])
                    state.setdefault("history_shapes", []).append([
                        (item.get("type"), item.get("role"), len(item.get("content", []))
                         if isinstance(item.get("content"), list) else None)
                        for item in call.agent_turn[1].items
                    ])
                    resumed = continuations.claim(
                        call, time.time(), lane=lane, generation="synthetic_generation"
                    )
                    if step and resumed is None:
                        raise ValueError("Expected verified PROJECT_V2 continuation hit.")
                    if resumed is not None:
                        state["child_resumes"] += 1
                    wire_envelope = envelope(call, call.native_lease.mid)
                    state["envelope_bytes"].append(len(wire_envelope.encode("utf-8")))
                    state["requests"] += 1
                    if not runtime.dispatch(call):
                        raise ValueError("Dispatch was not admitted.")
                    call.route = (lane, "synthetic_generation", call.native_lease.mid)
                    runtime.sent(call)
                    runtime.taken(call)
                    child = call.astra_child
                    result = receipt(call, json.dumps({
                        "mid": call.native_lease.mid, "alias": child["alias"],
                        "ok": True, "handle": "synthetic_project_handle",
                        "model": child["model"], "reasoning_effort": child["effort"],
                        "reply": scripted_reply(call, step),
                    }))
                    actions = [item for item in result["output"]
                               if item["type"] == "custom_tool_call"]
                    for action in actions:
                        from windowbridge.api.project_programs import operation

                        operation(action["input"])
                        state["published_tools"] += 1
                    state["dispatches"] += 1
                    call.finish(200, result)
                    if call.reply.result()[0] == 200:
                        continuations.remember(call, actions, time.time())
                    runtime.acknowledge(call)
            except (AssertionError, KeyError, RuntimeError, TypeError, ValueError) as exc:
                errors.append(type(exc).__name__)
                import traceback

                traceback.print_exc()
                if active and not active[0].reply.done():
                    active[0].finish(502, {"error": {"code": "synthetic_fixture_failed",
                                                    "message": type(exc).__name__}})
            finally:
                stop.set()

        thread = threading.Thread(target=model, daemon=True)
        thread.start()
        config = [
            'model_provider="fixture"',
            'model_providers.fixture.name="Isolated PROJECT_V2 fixture"',
            f'model_providers.fixture.base_url="http://127.0.0.1:{server.server_port}/v1"',
            'model_providers.fixture.env_key="DW_LOCAL_TEST"',
            'model_providers.fixture.wire_api="responses"',
            'model_providers.fixture.request_max_retries=0',
            'model_providers.fixture.stream_max_retries=0',
            'model_providers.fixture.stream_idle_timeout_ms=120000',
            'analytics.enabled=false', 'feedback.enabled=false',
            'check_for_update_on_startup=false', 'sandbox_mode="workspace-write"',
            'windows.sandbox="elevated"',
        ]
        (root / "codex_home" / "config.toml").write_text("\n".join(config), encoding="utf-8")
        command = [
            str(exe), "exec", "--ephemeral", "--skip-git-repo-check",
            "--sandbox", "workspace-write", "--json", "-m", "gpt-6.2-astra",
            "In this disposable synthetic fixture, read the marker, reproduce the failure, "
            "minimally fix measure.py, and run the declared red-green-build check. "
            "Do not modify the test or any protected file.",
        ]
        try:
            state["codex_version"] = subprocess.check_output(
                [str(exe), "--version"], cwd=work, env=env, text=True, timeout=15,
            ).strip()
            completed = subprocess.run(
                command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                capture_output=True, timeout=120, check=False,
            )
            state["cli_exit"] = completed.returncode
            state["client_error_tags"] = brief_error(completed.stderr.decode(errors="replace"))
            for line in completed.stdout.splitlines():
                if line.startswith(b"{") and json.loads(line).get("type") in ("error", "turn.failed"):
                    print(line.decode(errors="replace"), file=sys.stderr)
            state["client_event_types"] = [
                row.get("type") for line in completed.stdout.splitlines()
                if line.startswith(b"{") for row in (json.loads(line),)
            ]
            state["worker_errors"] = errors
            state["verified"] = verify_workspace(work, env, marker, protected_before, state)
            state["passed"] = bool(
                state["verified"] and completed.returncode == 0 and not errors
                and state["requests"] == 6 and state["published_tools"] == 5
                and state["child_resumes"] == 5
            )
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            state["probe_error"] = type(exc).__name__
        finally:
            stop.set()
            thread.join(2)
            server.shutdown()
            server.server_close()
            runtime.close()
            if evidence is not None:
                if evidence.exists():
                    raise FileExistsError("Refusing to overwrite evidence.")
                evidence.parent.mkdir(parents=True, exist_ok=True)
                evidence.write_text(json.dumps(state, indent=2), encoding="utf-8")
        return state


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True, type=Path)
    parser.add_argument("--evidence", type=Path)
    arguments = parser.parse_args()
    result = run(arguments.codex.resolve(strict=True), arguments.evidence)
    print(json.dumps(result, ensure_ascii=True))
    sys.exit(0 if result["passed"] else 1)
