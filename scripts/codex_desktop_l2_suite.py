"""Isolated L2 live acceptance suite for DotWindow M2-M5 on real Dot Channel A.

Default mode is --preflight (local-only; sends NOTHING to Dot).
Pass --live-a and --cases to run selected checks sequentially against Channel A:
  - image_strict_json: /v1/files PNG + strict JSON Schema + buffered SSE headers (dot-window)
  - pdf_strict_json: /v1/files PDF (pypdf + blank page honesty) + strict JSON (dot-window)
  - function_continuation: gpt-6.2-astra multi-turn tool calls + continuation resume + exact recall
  - cancel_and_recover: cancel active turn cleanly, then confirm next turn succeeds
  - mcp_dual_isolation: unmodified codex.exe + two same-name stdio MCP servers via real Dot A
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import secrets
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zlib

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO / "scripts"))

from codex_m4_mcp_isolation_probe import _write_mcp_server
from codex_parity_probe import brief_error, sandbox_env

V4_PDF_DIR = (
    REPO.parent
    / "releases"
    / "Native-API-Harness-20261221"
    / "portable-v4"
    / "DotWindow"
    / "pdf-runtime"
)

RISKY_PATH = re.compile(
    r"(?i)(?:\b[A-Z]:[\\/]|\\\\[\w.-]+[\\/]|/(?:users|home|private|mnt|appdata)/)"
)
PRIVATE_HEADER = re.compile(
    r"(?i)(?:x-codex-installation-id|x-codex-window-id|root_turn_id|client_metadata|"
    r"[\w.+-]+@[a-z.]+\.(?:com|org|net)|-----BEGIN[^\n]*PRIVATE KEY)"
)

ALL_CASES = (
    "image_strict_json",
    "pdf_strict_json",
    "function_continuation",
    "function_continuation_pure",
    "cancel_and_recover",
    "mcp_dual_isolation",
)


def _log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _png_bytes(rgb: bytes, size: int = 128) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data))
        )

    raw_rows = b"".join(b"\x00" + rgb * size for _ in range(size))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw_rows))
        + chunk(b"IEND", b"")
    )


def _minimal_pdf(pages_text: list[str | None]) -> bytes:
    objs = []
    kids = []
    next_id = 4
    page_objs = []
    for text in pages_text:
        page_id = next_id
        content_id = next_id + 1
        next_id += 2
        kids.append(f"{page_id} 0 R")
        if text is None:
            stream = b""
        else:
            escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("ascii")
        page_objs.append((
            page_id,
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii"),
        ))
        page_objs.append((
            content_id,
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream",
        ))
    objs.append((1, b"<< /Type /Catalog /Pages 2 0 R >>"))
    objs.append((2, f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode("ascii")))
    objs.append((3, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"))
    objs.extend(page_objs)
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for oid, body in objs:
        offsets[oid] = len(out)
        out.extend(f"{oid} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for oid in range(1, len(objs) + 1):
        out.extend(f"{offsets[oid]:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def _multipart(filename: str, purpose: str, content: bytes) -> tuple[bytes, str]:
    boundary = "----DotWindowL2Boundary"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="purpose"\r\n\r\n'
        f"{purpose}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("ascii") + content + f"\r\n--{boundary}--\r\n".encode("ascii")
    return body, f"multipart/form-data; boundary={boundary}"


def _iter_strings(obj):
    if isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _iter_strings(v)
    elif isinstance(obj, str):
        yield obj


def _privacy_flags(text: str, private_values: tuple[str, ...]) -> list[str]:
    flags = []
    strings = []
    if "\n" in text:
        head, tail = text.rsplit("\n", 1)
        strings.append(head)
        try:
            obj = json.loads(tail)
        except ValueError:
            strings.append(tail)
        else:
            strings.extend(_iter_strings(obj))
    else:
        strings.append(text)
    for s in strings:
        if any(val and val in s for val in private_values):
            flags.append("local_identity_or_token")
        if PRIVATE_HEADER.search(s):
            flags.append("private_metadata_detected")
        if RISKY_PATH.search(s):
            flags.append("absolute_path_detected")
    return sorted(set(flags))


def _parse_sse(raw: bytes) -> tuple[list[dict], dict | None]:
    events = []
    completed_obj = None
    event_name = None
    data_lines = []
    for line in raw.decode("utf-8", errors="replace").splitlines() + [""]:
        if not line:
            if data_lines:
                payload = "\n".join(data_lines)
                try:
                    obj = json.loads(payload)
                except ValueError:
                    obj = {"raw": payload}
                events.append({"event": event_name, "type": obj.get("type") if isinstance(obj, dict) else None})
                if event_name == "response.completed" and isinstance(obj, dict):
                    completed_obj = obj.get("response")
            event_name = None
            data_lines = []
        elif line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
    return events, completed_obj


def _http_post(port: int, token: str, path: str, data: bytes, content_type: str, timeout: int = 320):
    req = Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers={"Authorization": "Bearer " + token, "Content-Type": content_type},
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _run_with_gateway(
    *,
    live: bool,
    lane: str,
    allowed: frozenset[str],
    parallel: frozenset[str] = frozenset(),
    models: tuple[str, ...],
    pdf_wheel: str | None = None,
    per_turn_timeout: int = 300,
    cancel_on_received: bool = False,
    redact_fixture_skills: bool = False,
    body_fn,
    synthetic_reply_fn,
    private_values: tuple[str, ...],
    case_name: str,
    ack_stale_mid: str | None = None,
):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from windowbridge.api.agent_turn import AgentConfig
    from windowbridge.api.bridge import complete
    from windowbridge.api.http import start_native
    from windowbridge.api.pdf import WHEEL_NAME
    from windowbridge.api.profiles import Profile
    from windowbridge.api.workspace_controller import NativeController
    from windowbridge.workspace import History, Window, request

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    token = secrets.token_urlsafe(32)
    extra_priv = private_values + (token,)
    turns = []
    blockers = []
    lock = threading.Lock()
    active = {}

    with tempfile.TemporaryDirectory(prefix=f"dw-l2-{case_name}-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        profile = Profile.codex_desktop(AgentConfig(allowed, parallel), models=models)
        server, runtime = start_native(
            0,
            token,
            lanes=(lane,),
            native_timeout=per_turn_timeout,
            resource_path=str(root / "resources.sqlite"),
            scheduler_path=str(root / "scheduler.sqlite"),
            files_path=str(root / "files.sqlite"),
            pdf_wheel=pdf_wheel,
            profile=profile,
        )
        runtime.desktop_priority = True
        if redact_fixture_skills:
            cls = server.RequestHandlerClass
            orig_read = cls.read_body

            def fixture_read(self, *args, **kwargs):
                body = orig_read(self, *args, **kwargs)
                if isinstance(body, dict) and isinstance(body.get("input"), list):
                    for item in body["input"]:
                        if isinstance(item, dict) and item.get("role") == "developer":
                            content = item.get("content")
                            if isinstance(content, list):
                                for part in content:
                                    txt = part.get("text")
                                    if isinstance(txt, str) and "<skills_instructions>" in txt:
                                        part["text"] = "[Host skills_instructions withheld in isolated L2 fixture.]"
                return body

            cls.read_body = fixture_read

        window = None
        ctl = None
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
            window.states[lane] = sch
            if not (
                window.verified(lane)
                and window.available(lane, native=True)
                and sch.get("sessionBound") is True
            ):
                server.shutdown()
                server.server_close()
                runtime.close()
                return {
                    "case": case_name,
                    "passed": False,
                    "blockers": [
                        f"{lane}_not_ready(stage={sch.get('stage')},seen={sch.get('seen')},bound={sch.get('sessionBound')})"
                    ],
                }

            class Guarded(NativeController):
                def consent(self, call, detail, *, returning=False):
                    if not call.live():
                        return False
                    if returning:
                        return True
                    flags = _privacy_flags(call.text, extra_priv)
                    if flags:
                        blockers.extend(flags)
                        _log(f"[{case_name}] BLOCKED privacy flags={flags}")
                        return False
                    now = time.monotonic()
                    with lock:
                        rec = {
                            "turn": len(turns) + 1,
                            "mid": call.native_lease.mid,
                            "op_mode": (
                                "resume"
                                if getattr(call, "astra_child", None) and call.astra_child.get("handle")
                                else "create"
                                if getattr(call, "astra_child", None)
                                else "direct"
                            ),
                            "envelope_bytes": len(call.text.encode("utf-8")),
                            "photo_count": len(call.photos),
                            "t_dispatch": now,
                            "stages": [],
                        }
                        turns.append(rec)
                        active["cur"] = rec
                        _log(
                            f"[{case_name}] T{rec['turn']} DISPATCH {rec['op_mode']} "
                            f"bytes={rec['envelope_bytes']} photos={rec['photo_count']}"
                        )
                    return True

            ctl = window.native_api = Guarded(window, runtime, (lane,), True, ())
            ctl.pump()
        else:
            runtime.verified_generations = {lane: "preflight-gen"}

        done = threading.Event()
        unclaimed_since = {}
        cancelled_once = set()
        result_box = {}

        def drive():
            if live:
                ctl.pump()
                cur = window.states.get(lane, {})
                owned = ctl.owned.get(lane)
                lease = getattr(owned, "native_lease", None) if owned else None
                if lease and (cur.get("generation"), cur.get("mid")) == (lease.generation, lease.mid):
                    stage = cur.get("stage")
                    now = time.monotonic()
                    with lock:
                        rec = active.get("cur")
                        if rec is not None and rec.get("mid") == lease.mid:
                            if not rec["stages"] or rec["stages"][-1] != stage:
                                rec["stages"].append(stage)
                                _log(f"[{case_name}] T{rec['turn']} stage -> {stage}")
                            if stage == "received" and "t_received" not in rec:
                                rec["t_received"] = now
                                if cancel_on_received and lease.mid not in cancelled_once:
                                    if ctl.cancel_active(lane):
                                        cancelled_once.add(lease.mid)
                                        _log(f"[{case_name}] CANCEL requested mid={lease.mid}")
                            if stage == "taken" and "t_taken" not in rec:
                                rec["t_taken"] = now
                                base = rec.get("t_received", rec["t_dispatch"])
                                rec["pickup_ms"] = round((now - base) * 1000, 1)
                            if stage == "answered" and "t_answered" not in rec:
                                rec["t_answered"] = now
                                if "t_taken" in rec:
                                    rec["dot_processing_ms"] = round((now - rec["t_taken"]) * 1000, 1)
                                ans = cur.get("answer")
                                if isinstance(ans, str):
                                    rec["reply_bytes"] = len(ans.encode("utf-8"))
                    if stage == "received" and cur.get("cancelVersion") == 1 and not cancel_on_received:
                        st = unclaimed_since.setdefault(lease.mid, now)
                        if now - st >= 240 and ctl.cancel_active(lane):
                            blockers.append("notification_not_claimed_240s")
                    else:
                        unclaimed_since.pop(lease.mid, None)
                if ctl.is_held(lane) and lane not in window.busy and window.next[lane] <= time.monotonic():
                    window.task(lane, "poll", lambda: request(lane))
                if done.is_set() and lane not in window.busy and not ctl.is_held(lane):
                    app.quit()
            else:
                pair = runtime.get_for({lane: "preflight-gen"})
                if pair:
                    call, _ = pair
                    flags = _privacy_flags(call.text, extra_priv)
                    if flags:
                        blockers.extend(flags)
                    with lock:
                        turns.append({
                            "turn": len(turns) + 1,
                            "envelope_bytes": len(call.text.encode("utf-8")),
                            "photo_count": len(call.photos),
                            "privacy_flags": flags,
                        })
                    runtime.dispatch(call)
                    call.route = (lane, "preflight-gen", call.native_lease.mid)
                    runtime.sent(call)
                    runtime.taken(call)
                    if cancel_on_received:
                        call.finish(499, {"error": {"code": "cancelled", "message": "Preflight cancel."}})
                    else:
                        try:
                            reply_text = synthetic_reply_fn(call, len(turns))
                            if getattr(call, "astra_child", None):
                                ch = call.astra_child
                                reply_text = json.dumps({
                                    "mid": call.native_lease.mid,
                                    "alias": ch["alias"],
                                    "ok": True,
                                    "handle": ch.get("handle") or "preflight-handle",
                                    "model": ch["model"],
                                    "reasoning_effort": ch["effort"],
                                    "reply": reply_text,
                                })
                            call.finish(200, complete(call, reply_text))
                        except Exception as exc:  # noqa: BLE001
                            blockers.append(f"preflight_complete:{type(exc).__name__}:{exc}")
                            call.finish(502, {"error": {"code": "preflight_failed", "message": str(exc)}})
                    runtime.acknowledge(call)
                if done.is_set():
                    app.quit()

        timer = QTimer()
        timer.timeout.connect(drive)
        timer.start(100)

        def client():
            try:
                result_box["out"] = body_fn(server.server_port, token, root, runtime, ctl)
            except Exception as exc:  # noqa: BLE001
                result_box["exc"] = f"{type(exc).__name__}: {exc}"
            finally:
                done.set()

        th = threading.Thread(target=client, daemon=True)
        th.start()
        QTimer.singleShot((per_turn_timeout * 5 + 30) * 1000 if live else 120000, app.quit)
        app.exec()
        timer.stop()
        resumes = ctl.continuations.resumed if ctl is not None else 0
        saved = ctl.continuations.saved_bytes if ctl is not None else 0
        server.shutdown()
        server.server_close()
        runtime.close()
        th.join(5)

        for rec in turns:
            for k in list(rec.keys()):
                if k.startswith("t_"):
                    del rec[k]
        out = result_box.get("out") or {}
        if "exc" in result_box:
            blockers.append(result_box["exc"])
        out.update({
            "case": case_name,
            "layer": "L2" if live else "L2-preflight",
            "lane": lane,
            "turns": turns,
            "child_resumes": resumes,
            "saved_bytes": saved,
            "blockers": blockers,
            "passed": bool(out.get("passed")) and not blockers,
        })
        return out


def case_image_strict_json(live: bool, lane: str, private_values: tuple[str, ...], **_):
    schema_fmt = {
        "type": "json_schema",
        "name": "color_check",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "dominant": {"type": "string", "enum": ["green", "red", "blue"]},
                "verified": {"type": "boolean"},
            },
            "required": ["dominant", "verified"],
            "additionalProperties": False,
        },
    }

    def body_fn(port, token, _root, _rt, _ctl):
        mp, ct = _multipart("green_square.png", "vision", _png_bytes(b"\x00\xff\x00", 128))
        st, _, raw = _http_post(port, token, "/v1/files", mp, ct, timeout=30)
        if st != 200:
            return {"passed": False, "upload_status": st}
        file_id = json.loads(raw)["id"]
        payload = json.dumps({
            "model": "dot-window",
            "store": False,
            "stream": True,
            "text": {"format": schema_fmt},
            "input": [{
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": "Identify the solid square's dominant color and set verified=true. Return only the JSON matching the schema.",
                    },
                    {"type": "input_image", "file_id": file_id, "detail": "original"},
                ],
            }],
        }).encode("utf-8")
        t0 = time.monotonic()
        st, hdrs, body = _http_post(port, token, "/v1/responses", payload, "application/json", timeout=320)
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        events, resp_obj = _parse_sse(body)
        text = ""
        parsed = None
        if resp_obj:
            text = resp_obj["output"][0]["content"][0]["text"]
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
        hdrs_l = {k.lower(): v for k, v in hdrs.items()}
        headers_ok = (
            hdrs_l.get("x-dotwindow-streaming") == "buffered"
            and hdrs_l.get("x-dotwindow-usage") == "unavailable"
            and hdrs_l.get("x-dotwindow-image-detail") == "hint-only; normalized-jpeg"
        )
        ok = (
            st == 200
            and headers_ok
            and resp_obj is not None
            and resp_obj.get("usage") is None
            and parsed == {"dominant": "green", "verified": True}
        )
        return {
            "passed": ok,
            "http_status": st,
            "total_ms": elapsed_ms,
            "headers_ok": headers_ok,
            "sse_event_count": len(events),
            "parsed": parsed,
            "usage_is_none": resp_obj.get("usage") is None if resp_obj else False,
        }

    return _run_with_gateway(
        live=live, lane=lane, allowed=frozenset({"read"}), models=("dot-window",),
        body_fn=body_fn,
        synthetic_reply_fn=lambda _call, _n: '{"dominant":"green","verified":true}',
        private_values=private_values,
        case_name="image_strict_json",
    )


def case_pdf_strict_json(live: bool, lane: str, private_values: tuple[str, ...], **_):
    from windowbridge.api.pdf import WHEEL_NAME

    wheel = V4_PDF_DIR / WHEEL_NAME
    if not wheel.is_file():
        return {"case": "pdf_strict_json", "passed": False, "blockers": ["missing_pypdf_wheel"]}
    token_fact = "PDF_FACT_" + secrets.token_hex(6).upper()
    schema_fmt = {
        "type": "json_schema",
        "name": "pdf_check",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "fact": {"type": "string"},
                "page2_status": {"type": "string", "enum": ["no_extractable_text", "has_text"]},
            },
            "required": ["fact", "page2_status"],
            "additionalProperties": False,
        },
    }

    def body_fn(port, token, _root, _rt, _ctl):
        pdf = _minimal_pdf([f"Fixture verification token: {token_fact}", None])
        mp, ct = _multipart("mixed.pdf", "user_data", pdf)
        st, _, raw = _http_post(port, token, "/v1/files", mp, ct, timeout=30)
        if st != 200:
            return {"passed": False, "upload_status": st}
        file_id = json.loads(raw)["id"]
        payload = json.dumps({
            "model": "dot-window",
            "store": False,
            "text": {"format": schema_fmt},
            "input": [{
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": "Extract the exact PDF_FACT_ token from page 1 and report page 2's status matching the schema. Do not invent text for blank pages.",
                    },
                    {"type": "input_file", "file_id": file_id},
                ],
            }],
        }).encode("utf-8")
        t0 = time.monotonic()
        st, hdrs, body = _http_post(port, token, "/v1/responses", payload, "application/json", timeout=320)
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        resp_obj = json.loads(body) if st == 200 else {}
        parsed = None
        if st == 200:
            try:
                parsed = json.loads(resp_obj["output"][0]["content"][0]["text"])
            except (KeyError, IndexError, ValueError):
                parsed = None
        ok = (
            st == 200
            and resp_obj.get("usage") is None
            and parsed == {"fact": token_fact, "page2_status": "no_extractable_text"}
        )
        return {
            "passed": ok,
            "http_status": st,
            "total_ms": elapsed_ms,
            "parsed": parsed,
            "expected_fact_len": len(token_fact),
        }

    return _run_with_gateway(
        live=live, lane=lane, allowed=frozenset({"read"}), models=("dot-window",),
        pdf_wheel=str(wheel),
        body_fn=body_fn,
        synthetic_reply_fn=lambda _call, _n: json.dumps({"fact": token_fact, "page2_status": "no_extractable_text"}),
        private_values=private_values,
        case_name="pdf_strict_json",
    )


def case_function_continuation(live: bool, lane: str, private_values: tuple[str, ...], **_):
    c1 = "CHAL_A_" + secrets.token_hex(6).upper()
    c2 = "CHAL_B_" + secrets.token_hex(6).upper()
    cache_key = "l2-cont-" + secrets.token_hex(6)
    tool_spec = [{
        "type": "function",
        "name": "echo_fixture",
        "description": "Return a synthetic verification challenge for the given step.",
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {"step": {"type": "string", "enum": ["one", "two"]}},
            "required": ["step"],
            "additionalProperties": False,
        },
    }]

    def body_fn(port, token, _root, _rt, _ctl):
        history = [{
            "role": "user",
            "content": "Call echo_fixture with step=\"one\" first. Do not invent the result.",
        }]
        statuses = []
        timings = []

        # Round 1: required function call
        t0 = time.monotonic()
        st, _, raw = _http_post(port, token, "/v1/responses", json.dumps({
            "model": "gpt-6.2-astra", "store": False, "reasoning": {"effort": "low"},
            "prompt_cache_key": cache_key, "tools": tool_spec, "tool_choice": "required",
            "input": history,
        }).encode("utf-8"), "application/json", timeout=320)
        timings.append(round((time.monotonic() - t0) * 1000, 1))
        statuses.append(st)
        if st != 200:
            return {"passed": False, "round": 1, "http_statuses": statuses, "timings_ms": timings}
        r1 = json.loads(raw)
        call1 = r1["output"][0]
        if call1.get("type") != "function_call" or call1.get("name") != "echo_fixture":
            return {"passed": False, "round": 1, "bad_output": call1.get("type")}
        history.extend([
            call1,
            {"type": "function_call_output", "call_id": call1["call_id"], "output": c1},
            {"role": "user", "content": "Now call echo_fixture with step=\"two\". Do not invent the result."},
        ])

        # Round 2: continuation resume + second required function call
        t0 = time.monotonic()
        st, _, raw = _http_post(port, token, "/v1/responses", json.dumps({
            "model": "gpt-6.2-astra", "store": False, "reasoning": {"effort": "low"},
            "prompt_cache_key": cache_key, "tools": tool_spec, "tool_choice": "required",
            "input": history,
        }).encode("utf-8"), "application/json", timeout=320)
        timings.append(round((time.monotonic() - t0) * 1000, 1))
        statuses.append(st)
        if st != 200:
            return {"passed": False, "round": 2, "http_statuses": statuses, "timings_ms": timings}
        r2 = json.loads(raw)
        call2 = r2["output"][0]
        if call2.get("type") != "function_call" or call2.get("name") != "echo_fixture":
            return {"passed": False, "round": 2, "bad_output": call2.get("type")}
        history.extend([
            call2,
            {"type": "function_call_output", "call_id": call2["call_id"], "output": c2},
            {"role": "user", "content": "Now reply with both exact returned challenge strings separated by a single space, nothing else."},
        ])

        # Round 3: tool_choice="none" exact recall
        t0 = time.monotonic()
        st, _, raw = _http_post(port, token, "/v1/responses", json.dumps({
            "model": "gpt-6.2-astra", "store": False, "reasoning": {"effort": "low"},
            "prompt_cache_key": cache_key, "tools": tool_spec, "tool_choice": "none",
            "input": history,
        }).encode("utf-8"), "application/json", timeout=320)
        timings.append(round((time.monotonic() - t0) * 1000, 1))
        statuses.append(st)
        if st != 200:
            return {"passed": False, "round": 3, "http_statuses": statuses, "timings_ms": timings}
        r3 = json.loads(raw)
        final_text = r3["output"][0]["content"][0]["text"]
        ok = (c1 in final_text and c2 in final_text)
        return {
            "passed": ok,
            "http_statuses": statuses,
            "timings_ms": timings,
            "recalled_c1": c1 in final_text,
            "recalled_c2": c2 in final_text,
        }

    def synth_reply(call, n):
        _, _, cat = call.agent_turn
        if n <= 2:
            return json.dumps({
                "type": "dotwindow.agent.proposal.v3",
                "request_id": call.id,
                "catalog_id": cat.catalog_id,
                "actions": [{
                    "tool_ref": cat.entries[0].ref,
                    "kind": "function",
                    "arguments": {"step": "one" if n == 1 else "two"},
                }],
            })
        return f"{c1} {c2}"

    return _run_with_gateway(
        live=live, lane=lane, allowed=frozenset({"echo_fixture"}), models=("gpt-6.2-astra",),
        body_fn=body_fn, synthetic_reply_fn=synth_reply,
        private_values=private_values,
        case_name="function_continuation",
    )


def case_function_continuation_pure(live: bool, lane: str, private_values: tuple[str, ...], **_):
    c1 = "PURE_A_" + secrets.token_hex(6).upper()
    c2 = "PURE_B_" + secrets.token_hex(6).upper()
    cache_key = "l2-pure-" + secrets.token_hex(6)
    tool_spec = [{
        "type": "function",
        "name": "echo_fixture",
        "description": "Return a synthetic verification challenge for the given step.",
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {"step": {"type": "string", "enum": ["one", "two"]}},
            "required": ["step"],
            "additionalProperties": False,
        },
    }]

    def body_fn(port, token, _root, _rt, _ctl):
        history = [{
            "role": "user",
            "content": (
                "Follow these exact steps without extra user messages: "
                "first call echo_fixture with step=\"one\", then after receiving its output call "
                "echo_fixture with step=\"two\", then after receiving both outputs reply with both "
                "exact returned challenge strings separated by a single space."
            ),
        }]
        statuses = []
        timings = []
        for idx, choice in enumerate(("required", "required", "none"), start=1):
            t0 = time.monotonic()
            st, _, raw = _http_post(port, token, "/v1/responses", json.dumps({
                "model": "gpt-6.2-astra", "store": False, "reasoning": {"effort": "low"},
                "prompt_cache_key": cache_key, "tools": tool_spec, "tool_choice": choice,
                "input": history,
            }).encode("utf-8"), "application/json", timeout=320)
            timings.append(round((time.monotonic() - t0) * 1000, 1))
            statuses.append(st)
            if st != 200:
                return {"passed": False, "round": idx, "http_statuses": statuses, "timings_ms": timings}
            resp = json.loads(raw)
            if idx < 3:
                call_item = resp["output"][0]
                if call_item.get("type") != "function_call" or call_item.get("name") != "echo_fixture":
                    return {"passed": False, "round": idx, "bad_output": call_item.get("type")}
                history.extend([
                    call_item,
                    {"type": "function_call_output", "call_id": call_item["call_id"], "output": c1 if idx == 1 else c2},
                ])
            else:
                final_text = resp["output"][0]["content"][0]["text"]
                return {
                    "passed": c1 in final_text and c2 in final_text,
                    "http_statuses": statuses,
                    "timings_ms": timings,
                    "recalled_c1": c1 in final_text,
                    "recalled_c2": c2 in final_text,
                }

    def synth_reply(call, n):
        _, _, cat = call.agent_turn
        if n <= 2:
            return json.dumps({
                "type": "dotwindow.agent.proposal.v3",
                "request_id": call.id,
                "catalog_id": cat.catalog_id,
                "actions": [{
                    "tool_ref": cat.entries[0].ref,
                    "kind": "function",
                    "arguments": {"step": "one" if n == 1 else "two"},
                }],
            })
        return f"{c1} {c2}"

    return _run_with_gateway(
        live=live, lane=lane, allowed=frozenset({"echo_fixture"}), models=("gpt-6.2-astra",),
        body_fn=body_fn, synthetic_reply_fn=synth_reply,
        private_values=private_values,
        case_name="function_continuation_pure",
    )


def case_cancel_and_recover(live: bool, lane: str, private_values: tuple[str, ...], **_):
    # Step 1: cancel right after received
    def cancel_body(port, token, *_a):
        st, _, raw = _http_post(port, token, "/v1/responses", json.dumps({
            "model": "dot-window", "store": False,
            "input": "Synthetic cancel test. If you receive this, reply CANCEL_TEST_IGNORED.",
        }).encode("utf-8"), "application/json", timeout=120)
        obj = json.loads(raw) if raw else {}
        resp_status = obj.get("status")
        ok = (st == 200 and resp_status == "cancelled") if live else st in (200, 409, 499)
        return {"passed": ok, "cancel_http_status": st, "response_status": resp_status}

    first = _run_with_gateway(
        live=live, lane=lane, allowed=frozenset({"read"}), models=("dot-window",),
        cancel_on_received=True,
        body_fn=cancel_body,
        synthetic_reply_fn=lambda *_a: "CANCEL_TEST_IGNORED",
        private_values=private_values,
        case_name="cancel_phase",
    )
    if not first.get("passed"):
        return {"case": "cancel_and_recover", "passed": False, "cancel_phase": first}

    # Wait briefly for lane to settle cleanly after cancel
    if live:
        from windowbridge.workspace import request
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            sch = request(lane)
            if sch.get("stage") in ("cancelled", "idle") or (sch.get("stage") == "answered" and sch.get("seen")):
                break
            time.sleep(1.5)

    # Step 2: confirm clean recovery on the next turn
    second = _run_with_gateway(
        live=live, lane=lane, allowed=frozenset({"read"}), models=("dot-window",),
        body_fn=lambda port, token, *_a: (
            lambda res: {
                "passed": res[0] == 200 and "RECOVERED_OK" in json.loads(res[2])["output"][0]["content"][0]["text"],
                "recover_http_status": res[0],
            }
        )(_http_post(port, token, "/v1/responses", json.dumps({
            "model": "dot-window", "store": False,
            "input": "Reply with the exact token RECOVERED_OK and nothing else.",
        }).encode("utf-8"), "application/json", timeout=320)),
        synthetic_reply_fn=lambda *_a: "RECOVERED_OK",
        private_values=private_values,
        case_name="recover_phase",
    )
    return {
        "case": "cancel_and_recover",
        "layer": "L2" if live else "L2-preflight",
        "passed": bool(first.get("passed") and second.get("passed")),
        "cancel_phase": first,
        "recover_phase": second,
        "blockers": list(first.get("blockers", [])) + list(second.get("blockers", [])),
    }


def case_mcp_dual_isolation(live: bool, lane: str, private_values: tuple[str, ...], codex_exe: Path | None = None, **_):
    if codex_exe is None:
        return {"case": "mcp_dual_isolation", "passed": False, "blockers": ["missing_codex_exe"]}
    allowed = frozenset({"mcp__alpha.dotwindow_fixture", "mcp__beta.dotwindow_fixture"})

    def body_fn(port, token, root, _rt, _ctl):
        work = root / "mcp-iso"
        work.mkdir(exist_ok=True)
        srv_a = root / "mcp_alpha.py"
        srv_b = root / "mcp_beta.py"
        _write_mcp_server(srv_a, "alpha")
        _write_mcp_server(srv_b, "beta")
        env = sandbox_env(root, token)
        inst = root / "mcp-instructions.txt"
        inst.write_text(
            "You are running an isolated synthetic MCP isolation test. "
            "Follow only the user task and use only the declared MCP tools.",
            encoding="utf-8",
        )
        config = [
            "features.code_mode=false",
            "features.code_mode_only=false",
            "features.code_mode_only_strict_3p_tools=false",
            "features.code_mode_tool_search=false",
            "features.tool_search=false",
            "features.tool_search_always_defer_mcp_tools=false",
            "features.skip_host_skill_discovery=true",
            "features.plugins=false",
            "features.remote_plugin=false",
            "features.external_agent_memory_import=false",
            'model_provider="fixture"',
            'model_providers.fixture.name="L2 Dual MCP"',
            f'model_providers.fixture.base_url="http://127.0.0.1:{port}/v1"',
            'model_providers.fixture.env_key="DW_LOCAL_TEST"',
            'model_providers.fixture.wire_api="responses"',
            "model_providers.fixture.request_max_retries=0",
            "model_providers.fixture.stream_max_retries=0",
            "model_providers.fixture.stream_idle_timeout_ms=300000",
            'web_search="disabled"',
            "analytics.enabled=false",
            "feedback.enabled=false",
            "check_for_update_on_startup=false",
            'sandbox_mode="read-only"',
            "model_instructions_file=" + json.dumps(inst.as_posix()),
            "[mcp_servers.alpha]",
            "command=" + json.dumps(Path(sys.executable).as_posix(), ensure_ascii=False),
            "args=" + json.dumps(["-I", "-S", "-B", srv_a.as_posix()], ensure_ascii=False),
            "[mcp_servers.beta]",
            "command=" + json.dumps(Path(sys.executable).as_posix(), ensure_ascii=False),
            "args=" + json.dumps(["-I", "-S", "-B", srv_b.as_posix()], ensure_ascii=False),
        ]
        (root / "codex_home" / "config.toml").write_text("\n".join(config) + "\n", encoding="utf-8")
        proc = subprocess.run(
            [
                str(codex_exe), "exec", "--ephemeral", "--skip-git-repo-check",
                "--sandbox", "read-only", "--json", "-m", "dot-window",
                "Call dotwindow_fixture on BOTH mcp__alpha and mcp__beta with arguments {\"value\":\"fixture\"}. "
                "After receiving both results, reply with both exact returned strings (fixture-alpha and fixture-beta).",
            ],
            cwd=work, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, timeout=600 if live else 60, check=False,
        )
        mcp_done = []
        msgs = []
        for line in proc.stdout.splitlines():
            if not line.startswith(b"{"):
                continue
            row = json.loads(line)
            if row.get("type") == "item.completed":
                item = row.get("item", {})
                if item.get("type") == "mcp_tool_call":
                    mcp_done.append((item.get("server"), item.get("tool"), item.get("status")))
                if item.get("type") == "agent_message":
                    msgs.append(item.get("text", ""))
        combined = "\n".join(msgs)
        return {
            "passed": (
                proc.returncode == 0
                and sorted(mcp_done) == [
                    ("alpha", "dotwindow_fixture", "completed"),
                    ("beta", "dotwindow_fixture", "completed"),
                ]
                and "fixture-alpha" in combined
                and "fixture-beta" in combined
            ),
            "cli_exit": proc.returncode,
            "mcp_completed": sorted(mcp_done),
            "stderr_tags": brief_error(proc.stderr.decode(errors="replace")),
            "saw_alpha": "fixture-alpha" in combined,
            "saw_beta": "fixture-beta" in combined,
        }

    def synth_reply(call, n):
        _, _, cat = call.agent_turn
        if n == 1:
            by_name = {e.qualified_name: e for e in cat.entries}
            return json.dumps({
                "type": "dotwindow.agent.proposal.v3",
                "request_id": call.id,
                "catalog_id": cat.catalog_id,
                "actions": [
                    {"tool_ref": by_name["mcp__alpha.dotwindow_fixture"].ref, "kind": "function", "arguments": {"value": "fixture"}},
                    {"tool_ref": by_name["mcp__beta.dotwindow_fixture"].ref, "kind": "function", "arguments": {"value": "fixture"}},
                ],
            })
        return "fixture-alpha fixture-beta"

    return _run_with_gateway(
        live=live, lane=lane, allowed=allowed, parallel=allowed, models=("dot-window",),
        redact_fixture_skills=True,
        body_fn=body_fn, synthetic_reply_fn=synth_reply,
        private_values=private_values,
        case_name="mcp_dual_isolation",
    )


RUNNERS = {
    "image_strict_json": case_image_strict_json,
    "pdf_strict_json": case_pdf_strict_json,
    "function_continuation": case_function_continuation,
    "function_continuation_pure": case_function_continuation_pure,
    "cancel_and_recover": case_cancel_and_recover,
    "mcp_dual_isolation": case_mcp_dual_isolation,
}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--preflight", action="store_true")
    mode.add_argument("--live-a", action="store_true")
    p.add_argument("--cases", nargs="+", choices=ALL_CASES, default=list(ALL_CASES))
    p.add_argument("--codex", type=Path, default=None)
    p.add_argument("--evidence", type=Path, default=None)
    args = p.parse_args()
    live = args.live_a
    private_values = (
        str(Path.home()),
        os.getenv("COMPUTERNAME", ""),
        os.getenv("USERNAME", ""),
    )
    results = []
    for name in args.cases:
        _log(f"=== START {name} ({'L2 live-a' if live else 'preflight'}) ===")
        out = RUNNERS[name](live=live, lane="A", private_values=private_values, codex_exe=args.codex)
        _log(f"=== END {name}: passed={out.get('passed')} blockers={out.get('blockers')} ===")
        results.append(out)
    summary = {
        "layer": "L2" if live else "L2-preflight",
        "lane": "A",
        "live": live,
        "cases": results,
        "all_passed": all(r.get("passed") for r in results),
    }
    if args.evidence is not None:
        args.evidence.parent.mkdir(parents=True, exist_ok=True)
        args.evidence.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    sys.exit(0 if summary["all_passed"] else 1)


if __name__ == "__main__":
    main()
