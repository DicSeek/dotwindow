"""Capture sanitized wire & tool-declaration contracts from unmodified codex.exe (exec & app-server).

Runs completely isolated on loopback port 0 with disposable CODEX_HOME and no
real Dot or official API access. Outputs only redacted structural shapes and
schema keywords — never prompts, file contents, paths, or credentials.
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

from codex_parity_probe import declarations, sandbox_env
from windowbridge.api.tool_catalog import build_catalog


def _schema_keywords(node):
    keys = set()
    if isinstance(node, dict):
        for k, v in node.items():
            keys.add(k)
            if k in ("properties", "$defs") and isinstance(v, dict):
                for child in v.values():
                    keys.update(_schema_keywords(child))
            elif k not in ("enum", "const", "default"):
                keys.update(_schema_keywords(v))
    elif isinstance(node, list):
        for item in node:
            keys.update(_schema_keywords(item))
    return sorted(keys)


def summarize_request(body, headers):
    rows = declarations(body)
    catalog_summary = []
    parseable = []
    rejected = {}
    for source, ns, kind, name, fields in rows:
        qualified = ".".join((*ns, name))
        catalog_summary.append({
            "source": source,
            "namespace": ns,
            "type": kind,
            "name": name,
            "fields": fields,
        })
        try:
            build_catalog(body, allowed={qualified})
            parseable.append(qualified)
        except Exception as exc:  # noqa: BLE001 -- structured contract classification
            rejected[qualified] = {
                "code": getattr(exc, "code", type(exc).__name__),
                "param": getattr(exc, "param", None),
            }
    tool_entries = []
    for src, group in [
        ("tools", body.get("tools", [])),
        *[
            ("additional_tools", item.get("tools", []))
            for item in body.get("input", [])
            if isinstance(item, dict) and item.get("type") == "additional_tools"
        ],
    ]:
        for entry in group:
            if isinstance(entry, dict) and entry.get("type") == "namespace":
                for child in entry.get("tools", []):
                    if isinstance(child, dict):
                        tool_entries.append((
                            f"{entry.get('name')}.{child.get('name')}",
                            child.get("type"),
                            _schema_keywords(child.get("parameters", {}))
                            if child.get("type") == "function"
                            else sorted((child.get("format") or {}).keys()),
                        ))
            elif isinstance(entry, dict):
                tool_entries.append((
                    entry.get("name", ""),
                    entry.get("type"),
                    _schema_keywords(entry.get("parameters", {}))
                    if entry.get("type") == "function"
                    else sorted((entry.get("format") or {}).keys()),
                ))
    return {
        "user_agent_prefix": headers.get("User-Agent", "").split(" ")[0],
        "wire_fields": sorted(body.keys()),
        "profile_values": {
            "model": body.get("model"),
            "store": body.get("store"),
            "stream": body.get("stream"),
            "tool_choice": body.get("tool_choice"),
            "parallel_tool_calls": body.get("parallel_tool_calls"),
            "reasoning": body.get("reasoning"),
            "include": body.get("include"),
            "text": body.get("text"),
        },
        "client_metadata_keys": sorted((body.get("client_metadata") or {}).keys()),
        "input_item_types": [
            (item.get("type", "message"), item.get("role"))
            for item in body.get("input", [])
            if isinstance(item, dict)
        ],
        "tool_count": len(rows),
        "tools": catalog_summary,
        "tool_schema_keywords": {name: {"type": kind, "keys": keys} for name, kind, keys in tool_entries},
        "parseable_tools": sorted(parseable),
        "rejected_tools": rejected,
    }


def capture_mode(exe: Path, mode: str) -> dict:
    token = secrets.token_urlsafe(32)
    captured = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            if self.path != "/v1/responses" or self.headers.get("Authorization") != "Bearer " + token:
                self.send_error(403)
                return
            size = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(size))
            if not captured:
                captured.update(summarize_request(body, self.headers))
                done.set()
            reply = b'{"error":{"code":"contract_capture_only","message":"Isolated M0 contract capture only."}}'
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    with tempfile.TemporaryDirectory(prefix=f"dw-m0-{mode}-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        work = root / "contract-fixture"
        work.mkdir()
        env = sandbox_env(root, token)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = [
                'model_provider="fixture"',
                'model_providers.fixture.name="Isolated M0 Contract Capture"',
                f'model_providers.fixture.base_url="http://127.0.0.1:{server.server_port}/v1"',
                'model_providers.fixture.env_key="DW_LOCAL_TEST"',
                'model_providers.fixture.wire_api="responses"',
                "model_providers.fixture.request_max_retries=0",
                "model_providers.fixture.stream_max_retries=0",
                "analytics.enabled=false",
                "feedback.enabled=false",
                "check_for_update_on_startup=false",
                'sandbox_mode="read-only"',
            ]
            (root / "codex_home" / "config.toml").write_text("\n".join(config) + "\n", encoding="utf-8")
            if mode == "exec":
                subprocess.run(
                    [
                        str(exe), "exec", "--ephemeral", "--skip-git-repo-check",
                        "--sandbox", "read-only", "--json", "-m", "gpt-6.2-astra",
                        "Synthetic M0 contract capture only.",
                    ],
                    cwd=work, env=env, stdin=subprocess.DEVNULL,
                    capture_output=True, timeout=45, check=False,
                )
            elif mode == "app_server":
                proc = subprocess.Popen(
                    [str(exe), "app-server"],
                    cwd=work, env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
                killer = threading.Timer(30, proc.kill)
                killer.start()

                def send(req_id, method, params):
                    msg = {"method": method, "params": params}
                    if req_id is not None:
                        msg["id"] = req_id
                    proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
                    proc.stdin.flush()

                try:
                    send(1, "initialize", {
                        "clientInfo": {"name": "dotwindow_m0_contract", "version": "1.0"},
                        "capabilities": {"experimentalApi": True},
                    })
                    for line in proc.stdout:
                        row = json.loads(line)
                        rid = row.get("id")
                        if rid == 1:
                            send(None, "initialized", {})
                            send(2, "thread/start", {
                                "model": "gpt-6.2-astra",
                                "modelProvider": "fixture",
                                "ephemeral": True,
                                "cwd": str(work),
                                "sandbox": "read-only",
                                "approvalPolicy": "on-request",
                            })
                        elif rid == 2:
                            send(3, "turn/start", {
                                "threadId": row["result"]["thread"]["id"],
                                "input": [{"type": "text", "text": "Synthetic M0 contract capture only."}],
                                "effort": "medium",
                            })
                        elif done.is_set() or row.get("method") == "turn/completed" or "error" in row:
                            break
                finally:
                    killer.cancel()
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            else:
                raise ValueError(f"Unsupported capture mode: {mode}")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)
    return captured


def capture_all(exe: Path) -> dict:
    version = subprocess.check_output([str(exe), "--version"], text=True, timeout=15).strip()
    return {
        "schema_version": 1,
        "layer": "L1",
        "codex_version": version,
        "wire_api": "responses",
        "websocket_requested": False,
        "modes": {
            "exec": capture_mode(exe, "exec"),
            "app_server": capture_mode(exe, "app_server"),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True, type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    snapshot = capture_all(args.codex.resolve(strict=True))
    encoded = json.dumps(snapshot, indent=2, ensure_ascii=True, sort_keys=True) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(encoded, encoding="utf-8")
    print(encoded)


if __name__ == "__main__":
    main()
