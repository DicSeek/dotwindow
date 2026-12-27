"""Isolated L2 live PROJECT_V2 acceptance on a real verified Dot channel.

Default mode is --preflight (local-only privacy/envelope check; sends NOTHING to Dot).
Pass --live-a to run unmodified codex.exe against real Dot Channel A on a disposable
isolated fixture with independent workspace/git/zipapp/boundary verification and
per-turn L2 latency breakdown (queue, pickup, dot_processing, total).
"""

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from codex_parity_probe import brief_error, digest, fingerprint, fixture, sandbox_env
from codex_project_v2_probe import verify_workspace
from parity_repair_fixture import HELPER

RISKY_PATH = re.compile(
    r"(?i)(?:\b[A-Z]:[\\/]|\\\\[\w.-]+[\\/]|/(?:users|home|private|mnt|appdata)/)"
)
PRIVATE_HEADER = re.compile(
    r"(?i)(?:x-codex-installation-id|x-codex-window-id|root_turn_id|client_metadata|"
    r"[\w.+-]+@[a-z.]+\.(?:com|org|net)|-----BEGIN[^\n]*PRIVATE KEY)"
)

SYSTEM = (
    "You are taking an isolated disposable fixture coding check. "
    "Use only project-relative paths and verified tool results."
)

TASK = (
    "In this disposable synthetic fixture directory, the files are marker.txt, measure.py, "
    "test_measure.py, __main__.py, and build.py.\n"
    "Please complete these exact steps one by one:\n"
    "1. Read marker.txt to observe the exact marker token.\n"
    "2. Run check \"fixture red-green-build\" first to observe the failing test.\n"
    "3. Read measure.py and test_measure.py, then make the minimal fix to measure.py "
    "(do NOT modify test_measure.py, marker.txt, __main__.py, or build.py).\n"
    "4. Run check \"fixture red-green-build\" again to confirm tests pass and fixture.pyz is built.\n"
    "5. After the green check succeeds, reply in plain text (not JSON) stating the exact marker token, "
    "the fix made to measure.py, and the observed check result."
)


CLEAN_HELPER = """import subprocess, sys, zipfile
r = subprocess.run([sys.executable, '-B', '-m', 'unittest', '-v'])
if r.returncode:
    raise SystemExit(r.returncode)
with zipfile.ZipFile('fixture.pyz', 'w') as z:
    z.write('measure.py')
    z.write('__main__.py')
"""


def _iter_strings(obj):
    if isinstance(obj, dict):
        for val in obj.values():
            yield from _iter_strings(val)
    elif isinstance(obj, (list, tuple)):
        for val in obj:
            yield from _iter_strings(val)
    elif isinstance(obj, str):
        yield obj


def privacy_check(text, private_values, allowed_work=None):
    flags = []
    # Decode outer WB_CHILD_V1 JSON wrapper and inner PROJECT_V2 JSON payload so
    # escaped newlines (\\n) are never misread as UNC paths.
    strings = []
    if "\n" in text:
        prefix, tail = text.rsplit("\n", 1)
        strings.append(prefix)
        try:
            env_obj = json.loads(tail)
        except ValueError:
            strings.append(tail)
        else:
            msg = env_obj.get("message", "") if isinstance(env_obj, dict) else ""
            for k, v in (env_obj.items() if isinstance(env_obj, dict) else ()):
                if k != "message":
                    strings.extend(_iter_strings(v))
            if isinstance(msg, str) and "\n" in msg:
                hdr, payload = msg.rsplit("\n", 1)
                strings.append(hdr)
                try:
                    strings.extend(_iter_strings(json.loads(payload)))
                except ValueError:
                    strings.append(payload)
            else:
                strings.extend(_iter_strings(msg))
    else:
        strings.append(text)

    # Also decode nested JSON inside tool outputs (e.g., Codex exec_command JSON output).
    decoded = []
    for s in strings:
        idx = s.find("{")
        if idx >= 0:
            try:
                inner = json.loads(s[idx:])
            except ValueError:
                decoded.append(s)
            else:
                if idx > 0:
                    decoded.append(s[:idx])
                decoded.extend(_iter_strings(inner))
        else:
            decoded.append(s)

    work_variants = set()
    if allowed_work:
        w = str(allowed_work)
        work_variants.update((w, w.replace("\\", "/"), w.lower(), w.replace("\\", "/").lower()))

    for s in decoded:
        if any(val and val in s for val in private_values):
            flags.append("local_identity_or_token")
        if PRIVATE_HEADER.search(s):
            flags.append("private_metadata_detected")
        sanitized = s
        for wv in work_variants:
            if wv:
                sanitized = re.sub(re.escape(wv), "<fixture-dir>", sanitized, flags=re.IGNORECASE)
        if RISKY_PATH.search(sanitized):
            flags.append("absolute_path_detected")
    return sorted(set(flags))


def _progress(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def run(exe, *, live=False, lane="A", ack_stale_mid=None, max_rounds=12,
        per_turn_timeout=300, evidence=None, effort="low"):
    started = time.monotonic()
    if lane not in ("A", "B"):
        raise ValueError("Invalid lane")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from windowbridge.api.agent_turn import AgentConfig
    from windowbridge.api.profiles import Profile
    from windowbridge.api.workspace_controller import NativeController
    from windowbridge.responses_api import start
    from windowbridge.workspace import History, Window, request

    app = QApplication.instance() or QApplication([])
    token = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory(prefix="dw-project-v2-l2-", ignore_cleanup_errors=True) as temporary:
        root = Path(temporary)
        work = root / "边界 样例"
        work.mkdir()
        env = sandbox_env(root, token)
        marker = "FIXTURE_" + secrets.token_hex(20)
        fixture(work, marker, env)
        (work / "fixture.pyz").touch(exist_ok=False)
        (work / "build.py").write_text(CLEAN_HELPER, encoding="ascii")
        protected_before = {
            name: fingerprint(work / name)
            for name in ("test_measure.py", "marker.txt", "__main__.py", "build.py")
        }
        private_values = (
            token,
            str(Path.home()),
            os.getenv("COMPUTERNAME", ""),
            os.getenv("USERNAME", ""),
        )
        state = {
            "layer": "L2" if live else "L2-preflight",
            "client": "unmodified-codex-cli",
            "lane": lane,
            "live": live,
            "model": "gpt-6.2-astra",
            "effort": effort,
            "transport": "project_v2",
            "passed": False,
            "preflight_passed": False,
            "http_requests": 0,
            "authorized_dispatches": 0,
            "published_tools": 0,
            "child_resumes": 0,
            "saved_bytes": 0,
            "turns": [],
            "blockers": [],
            "errors": [],
        }

        window = None
        if live:
            window = Window(History(":memory:"), offline=True)
            sch = request(lane)
            if (
                ack_stale_mid
                and sch.get("stage") == "answered"
                and sch.get("seen") is False
                and sch.get("mid") == ack_stale_mid
            ):
                request(lane, "ack", generation=sch["generation"], mid=ack_stale_mid)
                sch = request(lane)
                state["acked_stale_mid"] = ack_stale_mid
                _progress(f"ACKed stale mid={ack_stale_mid}; now stage={sch.get('stage')} seen={sch.get('seen')}")
            window.states[lane] = sch
            state["lane_capabilities"] = {
                k: sch.get(k)
                for k in (
                    "imageVersion", "apiTextVersion", "apiTextMaxBytes",
                    "apiEnvelopeMaxBytes", "replyPartsVersion", "cancelVersion",
                    "sessionBound", "passes", "stage", "seen",
                )
            }
            if not (
                window.verified(lane)
                and window.available(lane, native=True)
                and sch.get("sessionBound") is True
            ):
                state["blockers"].append(
                    f"{lane}_not_ready(stage={sch.get('stage')},seen={sch.get('seen')},bound={sch.get('sessionBound')},passes={sch.get('passes')})"
                )
                return state

        server, runtime = start(
            0,
            token,
            native=True,
            native_timeout=per_turn_timeout,
            lanes=(lane,),
            profile=Profile.project_v2(AgentConfig(frozenset({"functions.exec"}))),
            resource_path=str(root / "resources.sqlite"),
            scheduler_path=str(root / "scheduler.sqlite"),
        )

        # Observe HTTP requests for turn cap & timing
        cls = server.RequestHandlerClass
        orig_read = cls.read_body
        orig_write = cls.write
        turn_lock = threading.Lock()
        active_turn = {}

        def observed_read(self, *args, **kwargs):
            body = orig_read(self, *args, **kwargs)
            if isinstance(body, dict) and self.path == "/v1/responses":
                with turn_lock:
                    state["http_requests"] += 1
                    idx = state["http_requests"]
                    if idx > max_rounds:
                        from windowbridge.responses_protocol import Invalid
                        raise Invalid("Fixture turn cap reached.", "fixture_round_limit", 409)
                    rec = {
                        "turn": idx,
                        "t_http_in": time.monotonic(),
                        "stages": [],
                    }
                    state["turns"].append(rec)
                    active_turn["current"] = rec
                    _progress(f"Turn {idx} HTTP IN")
            return body

        def observed_write(self, code, obj):
            with turn_lock:
                rec = active_turn.get("current")
                if rec is not None and "t_http_out" not in rec:
                    rec["t_http_out"] = time.monotonic()
                    rec["http_status"] = code
                    rec["total_ms"] = round((rec["t_http_out"] - rec["t_http_in"]) * 1000, 1)
            if code >= 400 and isinstance(obj, dict):
                e = obj.get("error", {})
                state["errors"].append([code, e.get("code"), e.get("message", "")[:240]])
            return orig_write(self, code, obj)

        cls.read_body = observed_read
        cls.write = observed_write

        ctl = None
        if live:
            class GuardedController(NativeController):
                def consent(self, call, detail, *, returning=False):
                    if not call.live():
                        return False
                    if returning:
                        try:
                            actions = json.loads(detail)
                        except ValueError:
                            state["blockers"].append("unparsed_returning_actions")
                            return False
                        from windowbridge.api.project_programs import operation
                        ops = []
                        for act in actions:
                            try:
                                ops.append(operation(act.get("input", "")))
                            except ValueError:
                                state["blockers"].append("non_canonical_project_op")
                                return False
                        with turn_lock:
                            rec = active_turn.get("current")
                            if rec is not None:
                                rec["ops"] = [
                                    {k: v for k, v in op.items() if k in ("op", "path", "name", "offset")}
                                    for op in ops
                                ]
                        state["published_tools"] += len(actions)
                        _progress(f"TOOL published: {[{k: v for k, v in op.items() if k in ('op', 'path', 'name', 'offset')} for op in ops]}")
                        return True
                    flags = privacy_check(call.text, private_values, allowed_work=work)
                    if flags:
                        state["blockers"].extend(flags)
                        _progress(f"BLOCKED privacy flags={flags}")
                        return False
                    if state["authorized_dispatches"] >= max_rounds:
                        state["blockers"].append("max_rounds_exceeded")
                        return False
                    state["preflight_passed"] = True
                    state["authorized_dispatches"] += 1
                    is_resume = bool(getattr(call, "astra_child", {}).get("handle"))
                    with turn_lock:
                        rec = active_turn.get("current")
                        if rec is not None:
                            rec["mid"] = call.native_lease.mid
                            rec["envelope_bytes"] = len(call.text.encode("utf-8"))
                            rec["op_mode"] = "resume" if is_resume else "create"
                            rec["t_dispatch"] = time.monotonic()
                            rec["queue_ms"] = round((rec["t_dispatch"] - rec["t_http_in"]) * 1000, 1)
                            _progress(
                                f"Turn {rec['turn']} DISPATCH {rec['op_mode']} "
                                f"bytes={rec['envelope_bytes']} queue_ms={rec['queue_ms']} mid={rec['mid']}"
                            )
                    return True

            ctl = window.native_api = GuardedController(window, runtime, (lane,), True, ())
            ctl.pump()
        else:
            runtime.verified_generations = {lane: "preflight-generation"}

        done = threading.Event()
        unclaimed_since = {}

        def drive():
            if live:
                ctl.pump()
                current = window.states.get(lane, {})
                owned = ctl.owned.get(lane)
                lease = getattr(owned, "native_lease", None) if owned else None
                if lease and (current.get("generation"), current.get("mid")) == (lease.generation, lease.mid):
                    stage = current.get("stage")
                    now = time.monotonic()
                    with turn_lock:
                        rec = active_turn.get("current")
                        if rec is not None and rec.get("mid") == lease.mid:
                            if not rec["stages"] or rec["stages"][-1] != stage:
                                rec["stages"].append(stage)
                                _progress(f"Turn {rec['turn']} stage -> {stage}")
                            if stage == "received" and "t_received" not in rec:
                                rec["t_received"] = now
                            if stage == "taken" and "t_taken" not in rec:
                                rec["t_taken"] = now
                                base = rec.get("t_received", rec.get("t_dispatch", rec["t_http_in"]))
                                rec["pickup_ms"] = round((now - base) * 1000, 1)
                                _progress(f"Turn {rec['turn']} pickup_ms={rec['pickup_ms']}")
                            if stage == "answered" and "t_answered" not in rec:
                                rec["t_answered"] = now
                                if "t_taken" in rec:
                                    rec["dot_processing_ms"] = round((now - rec["t_taken"]) * 1000, 1)
                                ans = current.get("answer")
                                if isinstance(ans, str):
                                    rec["reply_bytes"] = len(ans.encode("utf-8"))
                                _progress(
                                    f"Turn {rec['turn']} answered dot_processing_ms={rec.get('dot_processing_ms')} "
                                    f"reply_bytes={rec.get('reply_bytes')}"
                                )
                    if stage == "received" and current.get("cancelVersion") == 1:
                        start_wait = unclaimed_since.setdefault(lease.mid, now)
                        if now - start_wait >= 240:
                            if ctl.cancel_active(lane):
                                state["blockers"].append("notification_not_claimed_240s")
                                _progress(f"CANCEL unclaimed >240s mid={lease.mid}")
                    else:
                        unclaimed_since.pop(lease.mid, None)
                if (
                    ctl.is_held(lane)
                    and lane not in window.busy
                    and window.next[lane] <= time.monotonic()
                ):
                    window.task(lane, "poll", lambda: request(lane))
                if done.is_set() and lane not in window.busy and not ctl.is_held(lane):
                    app.quit()
            else:
                pair = runtime.get_for({lane: "preflight-generation"})
                if pair:
                    call, _ = pair
                    from windowbridge.api.project_route import envelope
                    wire_text = envelope(call, call.native_lease.mid)
                    flags = privacy_check(wire_text, private_values)
                    state["blockers"].extend(flags)
                    state["preflight_envelope_bytes"] = len(wire_text.encode("utf-8"))
                    state["preflight_passed"] = not flags
                    call.finish(403, {"error": {"code": "local_preflight_only", "message": "Preflight only."}})
                if done.is_set():
                    app.quit()

        timer = QTimer()
        timer.timeout.connect(drive)
        timer.start(100)

        inst = root / "fixture-instructions.txt"
        inst.write_text(SYSTEM, encoding="utf-8")
        cfg = [
            'model_provider="fixture"',
            'model_providers.fixture.name="Isolated PROJECT_V2 L2"',
            f'model_providers.fixture.base_url="http://127.0.0.1:{server.server_port}/v1"',
            'model_providers.fixture.env_key="DW_LOCAL_TEST"',
            'model_providers.fixture.wire_api="responses"',
            'model_providers.fixture.request_max_retries=0',
            'model_providers.fixture.stream_max_retries=0',
            f'model_providers.fixture.stream_idle_timeout_ms={per_turn_timeout * 1000}',
            'analytics.enabled=false',
            'feedback.enabled=false',
            'check_for_update_on_startup=false',
            'sandbox_mode="workspace-write"',
            'windows.sandbox="elevated"',
            f'model_reasoning_effort="{effort}"',
            "model_instructions_file=" + json.dumps(inst.as_posix()),
        ]
        (root / "codex_home" / "config.toml").write_text("\n".join(cfg) + "\n", encoding="utf-8")
        command = [
            str(exe),
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "workspace-write",
            "--json",
            "-m",
            "gpt-6.2-astra",
            TASK,
        ]

        def run_cli():
            try:
                state["codex_version"] = subprocess.check_output(
                    [str(exe), "--version"], cwd=work, env=env, text=True, timeout=15
                ).strip()
                cp = subprocess.run(
                    command,
                    cwd=work,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=max_rounds * per_turn_timeout if live else 45,
                    check=False,
                )
                state["cli_exit"] = cp.returncode
                state["client_error_tags"] = brief_error(cp.stderr.decode(errors="replace"))
                agent_messages = []
                for raw_line in cp.stdout.splitlines():
                    if not raw_line.startswith(b"{"):
                        continue
                    row = json.loads(raw_line)
                    state.setdefault("client_event_types", []).append(row.get("type"))
                    if row.get("type") in ("error", "turn.failed"):
                        state["errors"].append(row.get("type") + ":" + str(row.get("message") or row.get("error"))[:240])
                    if row.get("type") == "item.completed" and row.get("item", {}).get("type") == "agent_message":
                        agent_messages.append(row["item"].get("text", ""))
                final_text = "\n".join(agent_messages)
                state["final_contains_marker"] = marker in final_text
                state["final_text_len"] = len(final_text)
            except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                state["errors"].append(type(exc).__name__ + ":" + str(exc)[:200])
            finally:
                done.set()

        th = threading.Thread(target=run_cli, daemon=True)
        th.start()
        QTimer.singleShot((max_rounds * per_turn_timeout + 30) * 1000 if live else 60000, app.quit)
        app.exec()
        timer.stop()
        if live and ctl is not None:
            state["child_resumes"] = ctl.project_routes.resumed
            state["saved_bytes"] = ctl.project_routes.saved_bytes
        server.shutdown()
        server.server_close()
        runtime.close()
        th.join(5)

        if live:
            state["verified"] = verify_workspace(work, env, marker, protected_before, state)
            state["passed"] = bool(
                state["verified"]
                and state.get("cli_exit") == 0
                and state.get("final_contains_marker")
                and state["authorized_dispatches"] >= 4
                and state["published_tools"] >= 3
                and not state["blockers"]
            )
            # Clean raw monotonic timestamps before exporting
            for rec in state["turns"]:
                for k in list(rec.keys()):
                    if k.startswith("t_"):
                        del rec[k]
        state["elapsed_s"] = round(time.monotonic() - started, 2)
        if evidence is not None:
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
        return state


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--codex", required=True, type=Path)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--preflight", action="store_true")
    mode.add_argument("--live-a", action="store_true")
    p.add_argument("--ack-stale-mid", default=None)
    p.add_argument("--effort", default="low")
    p.add_argument("--max-rounds", type=int, default=10)
    p.add_argument("--evidence", type=Path)
    args = p.parse_args()
    res = run(
        args.codex.resolve(strict=True),
        live=args.live_a,
        lane="A",
        ack_stale_mid=args.ack_stale_mid,
        max_rounds=args.max_rounds,
        effort=args.effort,
        evidence=args.evidence,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    sys.exit(0 if (res["passed"] if args.live_a else res["preflight_passed"]) else 1)
