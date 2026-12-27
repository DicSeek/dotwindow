"""Observe stock Codex talking to the shipped native API with a strictly local synthetic backend.

Usage: run with the checkout virtualenv, passing the exact installed codex.exe.
No account credentials or registered projects are inherited by the test subprocess.
The temporary workspace never receives a tool proposal. Prints only contract metadata.
"""

import argparse
import collections
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from windowbridge.api.bridge import complete
from windowbridge.responses_api import start


def probe(exe, variant, opted_in=False, functions=False):
    with tempfile.TemporaryDirectory(prefix="dw-native-codex-t03-") as tmp:
        root = Path(tmp)
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()
        key = secrets.token_urlsafe(32)
        server, rt = start(
            0,
            key,
            native=True,
            allowed_functions=("list_agent_models",) if functions else (),
            codex_text=opted_in,
            codex_functions=functions,
        )
        shapes, verdicts, dispatch, traces = [], [], [], []
        cls = server.RequestHandlerClass
        original_read, original_write = cls.read_body, cls.write

        def observe_body(self, *args, **kwargs):
            obj = original_read(self, *args, **kwargs)
            if isinstance(obj, dict):
                shapes.append(
                    {
                        "body_bytes": int(self.headers.get("Content-Length", 0)),
                        "fields": sorted(obj),
                        "tools_sha256": hashlib.sha256(
                            json.dumps(
                                obj.get("tools"),
                                sort_keys=True,
                                separators=(",", ":"),
                                ensure_ascii=True,
                            ).encode()
                        ).hexdigest(),
                        "client_products": self.headers.get("User-Agent", "").split(
                            " "
                        )[:1],
                        "client_metadata_fields": sorted(
                            obj.get("client_metadata", {})
                        ),
                        "reasoning": obj.get("reasoning"),
                        "include": obj.get("include"),
                        "count_inputs": len(obj.get("input", [])),
                        "instructions_bytes": len(
                            str(obj.get("instructions", "")).encode()
                        ),
                        "tool_types": dict(
                            collections.Counter(
                                str(t.get("type"))
                                for t in obj.get("tools", [])
                                if isinstance(t, dict)
                            )
                        ),
                    }
                )
            return obj

        def observe_write(self, status, obj, *args, **kwargs):
            if isinstance(obj, dict):
                err = obj.get("error") or {}
                verdicts.append(
                    {
                        "status": status,
                        "code": err.get("code"),
                        "message": err.get("message"),
                        "param": err.get("param"),
                    }
                )
            return original_write(self, status, obj, *args, **kwargs)

        old_header = cls.send_header

        def observe_header(self, name, value):
            if name.lower() == "x-dotwindow-compatibility":
                traces.append(value)
            return old_header(self, name, value)

        cls.send_header = observe_header
        cls.read_body, cls.write = observe_body, observe_write
        halt = threading.Event()

        def mock():
            while not halt.wait(0.01):
                work = rt.get_for({"A": "synthetic-generation"})
                if not work:
                    continue
                call, lane = work
                if not rt.dispatch(call):
                    raise RuntimeError("Failed mock reservation")
                dispatch.append(True)
                call.route = (lane, "synthetic-generation", call.native_lease.mid)
                rt.sent(call)
                rt.taken(call)
                resuming = "NATIVE_PROBE_RESUME" in call.text
                text = (
                    "NATIVE_PROBE_RESUME"
                    if resuming and "NATIVE_PROBE_OK" in call.text
                    else "NATIVE_PROBE_OK"
                )
                if functions and len(dispatch) == 1:
                    from windowbridge.api.tools import MARKER

                    text = json.dumps(
                        dict(
                            type=MARKER,
                            request_id=call.id,
                            calls=[dict(name="list_agent_models", arguments={})],
                        )
                    )
                if (
                    functions
                    and len(dispatch) == 2
                    and "function_call_output" not in call.text
                ):
                    text = "MISSING_TOOL_OUTPUT"
                call.finish(200, complete(call, text))
                rt.acknowledge_route(*call.route)

        th = threading.Thread(target=mock, daemon=True)
        th.start()
        cfg = [
            'model_provider="window"',
            'model_providers.window.name="Local native probe"',
            f'model_providers.window.base_url="http://127.0.0.1:{server.server_port}/v1"',
            'model_providers.window.env_key="DW_T03_TEST"',
            'model_providers.window.wire_api="responses"',
            "model_providers.window.request_max_retries=0",
            "model_providers.window.stream_max_retries=0",
            "analytics.enabled=false",
            "feedback.enabled=false",
            "check_for_update_on_startup=false",
            'sandbox_mode="read-only"',
        ]
        if variant == "short":
            short = home / "short.txt"
            short.write_text("Answer in plain text.", encoding="utf-8")
            cfg.append("model_instructions_file=" + json.dumps(short.as_posix()))
        (home / "config.toml").write_text("\n".join(cfg) + "\n", encoding="utf-8")
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "PATH",
                "SYSTEMROOT",
                "WINDIR",
                "TEMP",
                "TMP",
                "COMSPEC",
                "PATHEXT",
                "SYSTEMDRIVE",
                "PROGRAMFILES",
                "PROGRAMFILES(X86)",
                "PROGRAMDATA",
                "NUMBER_OF_PROCESSORS",
                "PROCESSOR_ARCHITECTURE",
            }
        }
        for k in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA"):
            p = root / ("isolated_" + k)
            p.mkdir()
            env[k] = str(p)
        env.update(
            CODEX_HOME=str(home),
            DW_T03_TEST=key,
            HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1",
            ALL_PROXY="http://127.0.0.1:1",
            NO_PROXY="127.0.0.1,localhost",
            NO_COLOR="1",
        )
        cmd = [
            str(exe),
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--json",
            "-m",
            "dot-window",
            "Reply NATIVE_PROBE_OK in plain text; do not use tools.",
        ]
        # Resume needs an actual saved isolated CLI conversation; never write a personal Codex home.
        if opted_in or functions:
            cmd.remove("--ephemeral")
        if functions:
            cmd[-1] = "Use list_agent_models once, then reply NATIVE_PROBE_OK."
        try:
            run = subprocess.run(
                cmd,
                env=env,
                cwd=work,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=35,
                check=False,
            )
            if not shapes:
                # Restrict diagnostic to public protocol startup failure; do not display local paths or user text.
                err = (
                    run.stderr.decode("utf8", errors="replace")
                    .replace(str(root), "<temp>")
                    .replace(key, "<redacted>")
                )
                err = (
                    err.splitlines()[-1][:200]
                    if err.splitlines()
                    else "No HTTP request reached the local adapter."
                )
            else:
                err = None

            def events(binary):
                return [
                    json.loads(line)
                    for line in binary.splitlines()
                    if line.startswith(b"{")
                ]

            def answer_ok(rows, txt):
                return any(r.get("type") == "turn.completed" for r in rows) and any(
                    r.get("type") == "item.completed"
                    and r.get("item", {}).get("type") == "agent_message"
                    and r["item"].get("text") == txt
                    for r in rows
                )

            initial = events(run.stdout)
            initial_ok = answer_ok(initial, "NATIVE_PROBE_OK")
            resume_ok = False
            resume_exit = None
            if (opted_in or functions) and initial_ok:
                ids = [
                    r.get("thread_id")
                    for r in initial
                    if r.get("type") == "thread.started"
                ]
                if len(ids) != 1 or str(uuid.UUID(ids[0])) != ids[0]:
                    raise ValueError("No exact fresh synthetic CLI conversation ID")
                cmd2 = [
                    str(exe),
                    "exec",
                    "resume",
                    "--skip-git-repo-check",
                    "--json",
                    "-m",
                    "dot-window",
                    ids[0],
                    "Reply NATIVE_PROBE_RESUME in text; do not use tools.",
                ]
                rr = subprocess.run(
                    cmd2,
                    env=env,
                    cwd=work,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=35,
                    check=False,
                )
                resume_exit = rr.returncode
                resume_ok = answer_ok(events(rr.stdout), "NATIVE_PROBE_RESUME")
            return {
                "variant": variant,
                "opted_in": opted_in,
                "exit": run.returncode,
                "http_requests": len(shapes),
                "first": shapes[:1],
                "verdicts": verdicts,
                "mock_dispatches": len(dispatch),
                "startup_error": err,
                "initial_answer_ok": initial_ok,
                "resume_exit": resume_exit,
                "resume_answer_ok": resume_ok,
                "observed_mode_headers": traces,
            }
        finally:
            halt.set()
            th.join(2)
            server.shutdown()
            server.server_close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--codex", type=Path, required=True)
    parser.add_argument("--opt-in", action="store_true")
    parser.add_argument("--functions", action="store_true")
    args = parser.parse_args()
    exe = args.codex.resolve(strict=True)
    version = subprocess.check_output(
        [str(exe), "--version"], text=True, timeout=12
    ).strip()
    for variant in ("default", "short"):
        print(
            json.dumps(
                {
                    "version": version,
                    **probe(exe, variant, args.opt_in, args.functions),
                },
                ensure_ascii=True,
            ),
            flush=True,
        )


if __name__ == "__main__":
    main()
