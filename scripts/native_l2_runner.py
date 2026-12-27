"""Safe L2 acceptance harness for DotWindow Native API (offline --dry-run + explicit --live).

CRITICAL SAFETY RULES:
- `--dry-run` is 100% offline using ephemeral loopback ports (`127.0.0.1:0`), synthetic
  dispatcher fixtures, and isolated temporary SQLite stores. It NEVER touches port 8765,
  live Dot channels, Cloudflare/ChatGPT Sites Workers, or external APIs.
- `--live` requires explicit `--base-url http://127.0.0.1:<port>/v1` AND `--confirm-live`.
  Non-loopback URLs are strictly rejected (SSRF / accidental external API guard).
- Reports NEVER contain Bearer tokens, API keys, secrets, or raw private prompts.
- Reports explicitly distinguish `L0_L1_DRY_RUN` (`live_dot_verified: false`) from
  operator-authorized `L2_LIVE` runs.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import http.client
import inspect
import json
import os
import re
import secrets
import socket
import struct
import sys
import tempfile
import threading
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

SCENARIO_ORDER = (
    "reply_parts_256k",
    "progressive_partial_parts",
    "continuations_text_and_tool",
    "multi_lane_ab_overlap_fallback",
    "json_image_tool_mix",
    "http11_chunked_localhost_tokens_compact",
)

_SECRET_PATTERN = re.compile(
    r"(?i)(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"Bearer\s+[A-Za-z0-9_./=+-]{16,}|"
    r"\b(?:sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{16,}|"
    r"whsec_[A-Za-z0-9+/=]{16,}|"
    r"gh[pousr]_[A-Za-z0-9]{16,}|"
    r"AKIA[0-9A-Z]{16})\b)"
)
_SENSITIVE_KEYS = frozenset(
    {
        "authorization",
        "api_key",
        "token",
        "secret",
        "password",
        "cookie",
        "set-cookie",
        "window_wrap",
        "window_hash",
        "x-window-key",
        "oai-sites-authorization",
    }
)


def sanitize_report(obj: Any, secrets_to_redact: tuple[str, ...] = ()) -> Any:
    """Recursively scrub tokens, API keys, and sensitive keys from any report object."""
    redactions = tuple(
        s for s in secrets_to_redact if isinstance(s, str) and len(s) >= 8
    )

    def _clean(value: Any) -> Any:
        if isinstance(value, dict):
            cleaned = {}
            for k, v in value.items():
                ks = str(k)
                if ks.lower() in _SENSITIVE_KEYS:
                    cleaned[ks] = "[REDACTED]"
                else:
                    cleaned[ks] = _clean(v)
            return cleaned
        if isinstance(value, (list, tuple)):
            return [_clean(item) for item in value]
        if isinstance(value, str):
            text = value
            for secret in redactions:
                if secret in text:
                    text = text.replace(secret, "[REDACTED]")
            text = _SECRET_PATTERN.sub("[REDACTED]", text)
            return text
        return value

    return _clean(obj)


def validate_loopback_base_url(base_url: str) -> tuple[str, int, str]:
    """Validate that a live target URL is strictly local loopback HTTP `/v1`."""
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("base_url must be a non-empty loopback URL.")
    parsed = urlsplit(base_url.strip())
    if parsed.scheme != "http":
        raise ValueError("Only http:// loopback URLs are allowed.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Credentials, query strings, and fragments are not allowed.")
    host = parsed.hostname
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(
            f"Refusing non-loopback target host {host!r}; only loopback is permitted."
        )
    if parsed.port is None or not 1 <= parsed.port <= 65535:
        raise ValueError("Explicit loopback port (1-65535) is required.")
    prefix = parsed.path.rstrip("/") or "/v1"
    if prefix != "/v1":
        raise ValueError("base_url path must end with /v1.")
    return host, parsed.port, prefix


def make_solid_png_data_url(
    rgb: tuple[int, int, int] = (0, 255, 0), width: int = 16, height: int = 16
) -> str:
    """Create a valid RGB PNG data URL using stdlib only (zero GUI/network deps)."""

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    pixel = bytes(rgb)
    row = b"\x00" + pixel * width
    raw = row * height
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _build_256k_parts() -> tuple[list[str], str, str]:
    """Construct 16 exact 16,384-byte UTF-8 parts totaling exactly 262,144 bytes (256 KiB)."""
    target_part_bytes = 16_384
    parts: list[str] = []
    for idx in range(16):
        header = f"[PART-{idx:02d}|窗桥分片校验]\n"
        unit = "窗桥JSON:{\"k\":1};abcDEF0123456789\n"
        buf = header
        while len(buf.encode("utf-8")) + len(unit.encode("utf-8")) <= target_part_bytes:
            buf += unit
        rem = target_part_bytes - len(buf.encode("utf-8"))
        if rem > 0:
            buf += "X" * rem
        assert len(buf.encode("utf-8")) == target_part_bytes
        parts.append(buf)
    full = "".join(parts)
    assert len(full.encode("utf-8")) == 262_144
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()
    return parts, full, digest


def _http_json(
    port: int,
    method: str,
    path: str,
    *,
    token: str,
    body: dict | None = None,
    host: str = "127.0.0.1",
    host_header: str | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> tuple[int, int, dict[str, str], Any]:
    connect_host = "127.0.0.1" if host == "localhost" else host
    conn = http.client.HTTPConnection(connect_host, port, timeout=timeout)
    try:
        headers = {
            "Host": host_header or f"{host}:{port}",
            "Authorization": "Bearer " + token,
        }
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", errors="replace")
        return resp.status, resp.version, resp_headers, parsed
    finally:
        conn.close()


def _raw_http_exchange(
    port: int, raw_request: bytes, *, host: str = "127.0.0.1", timeout: float = 15.0
) -> tuple[str, int, dict[str, str], bytes]:
    connect_host = "127.0.0.1" if host == "localhost" else host
    with socket.create_connection((connect_host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(raw_request)
        chunks = []
        while True:
            block = sock.recv(65536)
            if not block:
                break
            chunks.append(block)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1", errors="replace").split("\r\n")
    status_line = lines[0] if lines else ""
    parts = status_line.split(" ", 2)
    proto = parts[0] if parts else ""
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return proto, status, headers, body


def _chunked_post_json(
    port: int,
    path: str,
    body: dict,
    *,
    token: str,
    host: str = "127.0.0.1",
    host_header: str | None = None,
    chunk_size: int = 48,
    timeout: float = 15.0,
) -> tuple[str, int, dict[str, str], Any]:
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    framed = bytearray()
    for i in range(0, len(encoded), chunk_size):
        piece = encoded[i : i + chunk_size]
        framed.extend(f"{len(piece):x}\r\n".encode("ascii"))
        framed.extend(piece)
        framed.extend(b"\r\n")
    framed.extend(b"0\r\n\r\n")
    req = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: {host_header or f'{host}:{port}'}\r\n"
        f"Authorization: Bearer {token}\r\n"
        f"Content-Type: application/json\r\n"
        f"Transfer-Encoding: chunked\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii") + bytes(framed)
    proto, status, headers, raw_body = _raw_http_exchange(
        port, req, host=host, timeout=timeout
    )
    parsed: Any
    try:
        parsed = json.loads(raw_body.decode("utf-8")) if raw_body else None
    except ValueError:
        parsed = raw_body.decode("utf-8", errors="replace")
    return proto, status, headers, parsed


def _sse_post_responses(
    port: int,
    path: str,
    body: dict,
    *,
    token: str,
    host: str = "127.0.0.1",
    timeout: float = 15.0,
) -> tuple[int, int, dict[str, str], list[tuple[float, str, Any]]]:
    connect_host = "127.0.0.1" if host == "localhost" else host
    conn = http.client.HTTPConnection(connect_host, port, timeout=timeout)
    try:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn.request(
            "POST",
            path,
            body=payload,
            headers={
                "Host": f"{host}:{port}",
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
            },
        )
        resp = conn.getresponse()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        events: list[tuple[float, str, Any]] = []
        current_event = "message"
        while True:
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                current_event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_str = line.split(":", 1)[1].strip()
                if data_str == "[DONE]":
                    events.append((time.monotonic(), "done", "[DONE]"))
                else:
                    events.append((time.monotonic(), current_event, json.loads(data_str)))
                current_event = "message"
        return resp.status, resp.version, headers, events
    finally:
        conn.close()


def _start_dry_native(token: str, td: Path, **extra_kwargs):
    from windowbridge.api.http import start_native

    sig = inspect.signature(start_native)
    filtered = {}
    unsupported = []
    for k, v in extra_kwargs.items():
        if k in sig.parameters:
            filtered[k] = v
        else:
            unsupported.append(k)
    server, pending = start_native(
        0,
        token,
        resource_path=td / "resources.sqlite",
        scheduler_path=td / "scheduler.sqlite",
        **filtered,
    )
    return server, pending, unsupported


def _scenario_reply_parts_256k(token: str) -> dict:
    from windowbridge.api.bridge import complete
    from windowbridge.api.capacity import LaneCapacity
    from windowbridge.conversations import _read_reply_parts

    parts, expected_text, expected_sha = _build_256k_parts()
    state = {
        "lane": "A",
        "stage": "answered",
        "seen": False,
        "generation": "gen-l2-parts",
        "mid": "mid-l2-parts",
        "apiTextVersion": 1,
        "apiTextMaxBytes": 720_000,
        "apiEnvelopeMaxBytes": 732_032,
        "replyPartsVersion": 1,
        "maxPartBytes": 16_384,
        "maxReplyBytes": 262_144,
        "replyPartCount": len(parts),
        "replyTotalBytes": 262_144,
    }
    cap = LaneCapacity.from_state(state, reply_parts=True)
    if not cap.reply_parts or cap.reply_part_max != 16_384 or cap.reply_max != 262_144:
        raise AssertionError(f"Unexpected LaneCapacity negotiation: {cap}")

    fetched_indexes: list[int] = []

    def synthetic_backend(op: str, params: dict) -> dict:
        if op != "reply_part":
            raise AssertionError(f"Unexpected op: {op}")
        idx = params["index"]
        fetched_indexes.append(idx)
        return {
            "lane": "A",
            "generation": "gen-l2-parts",
            "mid": "mid-l2-parts",
            "index": idx,
            "text": parts[idx],
            "final": idx == len(parts) - 1,
        }

    assembled = _read_reply_parts("A", state, synthetic_backend)
    answer = assembled["answer"]
    if (
        fetched_indexes != list(range(16))
        or len(answer.encode("utf-8")) != 262_144
        or hashlib.sha256(answer.encode("utf-8")).hexdigest() != expected_sha
    ):
        raise AssertionError("256 KiB _read_reply_parts reassembly mismatch")

    overflow_rejected = False
    try:
        _read_reply_parts("A", {**state, "replyTotalBytes": 262_145}, synthetic_backend)
    except ValueError:
        overflow_rejected = True
    if not overflow_rejected:
        raise AssertionError("256 KiB + 1 byte manifest was not rejected")

    # Roundtrip the exact 256 KiB assembled reply through real loopback HTTP gateway
    with tempfile.TemporaryDirectory(prefix="dw-l2-parts-") as td:
        server, pending, _ = _start_dry_native(token, Path(td), lanes=("A",))
        stop = threading.Event()
        errors: list[str] = []

        def worker():
            try:
                while not stop.wait(0.005):
                    got = pending.get_for({"A": "gen-l2-parts"})
                    if not got:
                        continue
                    call, lane = got
                    if not pending.dispatch(call):
                        continue
                    call.route = (lane, "gen-l2-parts", call.native_lease.mid)
                    pending.sent(call)
                    pending.taken(call)
                    call.finish(200, complete(call, answer))
                    pending.acknowledge(call)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        try:
            status, _, _, payload = _http_json(
                server.server_port,
                "POST",
                "/v1/responses",
                token=token,
                body={
                    "model": "dot-window",
                    "input": "Return synthetic 256 KiB multi-part fixture.",
                    "store": False,
                },
            )
            if status != 200:
                raise AssertionError(f"HTTP {status}: {payload}")
            http_text = payload["output"][0]["content"][0]["text"]
            http_sha = hashlib.sha256(http_text.encode("utf-8")).hexdigest()
            if len(http_text.encode("utf-8")) != 262_144 or http_sha != expected_sha:
                raise AssertionError("Loopback HTTP 256 KiB payload mismatch")
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            t.join(2)
            pending.close()
        if errors:
            raise AssertionError(f"Worker errors: {errors}")

    return {
        "parts_count": len(parts),
        "total_bytes": 262_144,
        "sha256_prefix": expected_sha[:16],
        "overflow_262145_rejected": overflow_rejected,
        "http_roundtrip_verified": True,
    }


def _scenario_progressive_partial_parts(token: str) -> dict:
    from windowbridge import conversations
    from windowbridge.api import capacity
    from windowbridge.api.bridge import complete

    read_partial = getattr(conversations, "read_partial_parts", None)
    if read_partial is None:
        raise RuntimeError(
            "missing_capability: windowbridge.conversations.read_partial_parts not yet landed"
        )

    # 1. Verify taken-stage progressive partial part reading
    partial_chunks = ["第一段：进度流式检查\n", "第二段：增量片段校验\n", "第三段：最终完结。"]
    taken_state = {
        "lane": "A",
        "stage": "taken",
        "seen": False,
        "generation": "gen-prog",
        "mid": "mid-prog",
        "replyPartsVersion": 1,
        "replyPartial": True,
        "replyPartCount": 2,
        "replyPartialBytes": sum(len(c.encode("utf-8")) for c in partial_chunks[:2]),
    }

    def part_backend(op: str, params: dict) -> dict:
        if op != "reply_part":
            raise AssertionError(f"Unexpected op: {op}")
        idx = params["index"]
        return {
            "lane": "A",
            "generation": "gen-prog",
            "mid": "mid-prog",
            "index": idx,
            "text": partial_chunks[idx],
            "final": False,
        }

    # Support either read_partial_parts(lane, state, start_index=0, call=...) or
    # read_partial_parts(lane, state, call, start_index=0)
    rp_sig = inspect.signature(read_partial)
    rp_params = list(rp_sig.parameters)
    if "call" in rp_sig.parameters:
        batch1 = read_partial("A", taken_state, start_index=0, call=part_backend)
        taken_state_2 = {
            **taken_state,
            "replyPartCount": 3,
            "replyPartialBytes": sum(len(c.encode("utf-8")) for c in partial_chunks),
        }
        batch2 = read_partial("A", taken_state_2, start_index=2, call=part_backend)
    elif len(rp_params) >= 3 and rp_params[2] in ("call", "backend", "fetcher"):
        batch1 = read_partial("A", taken_state, part_backend, 0)
        taken_state_2 = {
            **taken_state,
            "replyPartCount": 3,
            "replyPartialBytes": sum(len(c.encode("utf-8")) for c in partial_chunks),
        }
        batch2 = read_partial("A", taken_state_2, part_backend, 2)
    else:
        # Monkeypatch _channels["A"].call temporarily in an offline-only way
        orig_call = conversations._channels["A"].call
        conversations._channels["A"].call = part_backend
        try:
            batch1 = read_partial("A", taken_state, start_index=0)
            taken_state_2 = {
                **taken_state,
                "replyPartCount": 3,
                "replyPartialBytes": sum(len(c.encode("utf-8")) for c in partial_chunks),
            }
            batch2 = read_partial("A", taken_state_2, start_index=2)
        finally:
            conversations._channels["A"].call = orig_call

    if list(batch1) != partial_chunks[:2] or list(batch2) != partial_chunks[2:]:
        raise AssertionError(
            f"Unexpected partial parts batches: batch1={batch1!r}, batch2={batch2!r}"
        )

    # 2. Verify honest capability_snapshot reporting
    snap_sig = inspect.signature(capacity.capability_snapshot)
    if "progressive_parts" not in snap_sig.parameters:
        raise RuntimeError(
            "missing_capability: capability_snapshot lacks progressive_parts parameter"
        )
    snap = capacity.capability_snapshot(
        {
            "apiTextVersion": 1,
            "apiTextMaxBytes": 720_000,
            "replyPartsVersion": 1,
            "maxPartBytes": 16_384,
            "maxReplyBytes": 262_144,
        },
        reply_parts=True,
        progressive_parts=True,
    )
    if (
        snap.get("streaming_mode") != "progressive_parts"
        or snap.get("upstream_token_streaming") != "unavailable"
        or snap.get("reply_parts_is_streaming") is not False
    ):
        raise AssertionError(f"Dishonest capability snapshot: {snap}")

    # 3. Real loopback HTTP SSE progressive delivery timing proof
    with tempfile.TemporaryDirectory(prefix="dw-l2-prog-") as td:
        server, pending, unsupported = _start_dry_native(
            token, Path(td), lanes=("A",), progressive_parts=True
        )
        if "progressive_parts" in unsupported:
            server.shutdown()
            server.server_close()
            pending.close()
            raise RuntimeError(
                "missing_capability: start_native lacks progressive_parts parameter"
            )
        stop = threading.Event()
        errors: list[str] = []
        finish_time = [0.0]

        def worker():
            try:
                while not stop.wait(0.005):
                    got = pending.get_for({"A": "gen-prog"})
                    if not got:
                        continue
                    call, lane = got
                    if not pending.dispatch(call):
                        continue
                    call.route = (lane, "gen-prog", call.native_lease.mid)
                    pending.sent(call)
                    pending.taken(call)
                    cb = getattr(call, "on_text_delta", None)
                    if not callable(cb):
                        raise AssertionError("call.on_text_delta callback not attached")
                    for chunk in partial_chunks[:2]:
                        cb(chunk)
                        time.sleep(0.05)
                    finish_time[0] = time.monotonic()
                    call.finish(200, complete(call, "".join(partial_chunks)))
                    pending.acknowledge(call)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        try:
            status, _, headers, events = _sse_post_responses(
                server.server_port,
                "/v1/responses",
                {
                    "model": "dot-window",
                    "input": "Stream progressive synthetic parts.",
                    "stream": True,
                    "store": False,
                },
                token=token,
            )
            if status != 200:
                raise AssertionError(f"Progressive SSE HTTP {status}")
            deltas = [
                (ts, data["delta"])
                for ts, kind, data in events
                if kind == "response.output_text.delta"
                or (isinstance(data, dict) and data.get("type") == "response.output_text.delta")
            ]
            completed_ev = [
                data
                for _, kind, data in events
                if kind == "response.completed"
                or (isinstance(data, dict) and data.get("type") == "response.completed")
            ]
            if not deltas or not completed_ev:
                raise AssertionError(f"Missing SSE deltas/completed: count={len(events)}")
            assembled_stream = "".join(text for _, text in deltas)
            final_text = completed_ev[-1]["response"]["output"][0]["content"][0]["text"]
            expected_full = "".join(partial_chunks)
            if assembled_stream != expected_full or final_text != expected_full:
                raise AssertionError("Streamed progressive deltas mismatch final answer")
            arrived_before_finish = deltas[0][0] < finish_time[0]
            streaming_hdr = headers.get("x-dotwindow-streaming")
            if not arrived_before_finish:
                raise AssertionError("First SSE delta did not arrive before finish()")
            if streaming_hdr != "progressive-parts":
                raise AssertionError(
                    f"Expected X-DotWindow-Streaming: progressive-parts, got {streaming_hdr!r}"
                )
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            t.join(2)
            pending.close()
        if errors:
            raise AssertionError(f"Worker errors: {errors}")

    return {
        "partial_batches_verified": True,
        "streaming_header": streaming_hdr,
        "delta_events": len(deltas),
        "first_delta_before_finish": arrived_before_finish,
        "capability_streaming_mode": snap["streaming_mode"],
        "upstream_token_streaming": snap["upstream_token_streaming"],
    }


def _scenario_continuations_text_and_tool(token: str) -> dict:
    from windowbridge.api.agent_history import CallJournal
    from windowbridge.api.agent_turn import (
        AgentConfig,
        DesktopContinuations,
        finish_agent,
        prepare_agent,
    )
    from windowbridge.api.tool_catalog import MARKER

    owner = "l2-dry-owner"
    cfg = AgentConfig(frozenset({"read_page"}))
    journal = CallJournal()
    continuations = DesktopContinuations()
    route = ("A", "gen-cont")

    # 1. Multi-turn tool continuation
    body1 = {
        "model": "gpt-6.2-astra",
        "prompt_cache_key": "l2-cont-tool",
        "tools": [{"type": "function", "name": "read_page"}],
        "input": [
            {
                "role": "user",
                "content": "Inspect page 1 with read_page. " + ("context " * 80),
            }
        ],
    }
    call1 = prepare_agent(body1, cfg, journal, owner, route=route, desktop=True)
    scope1, history1, cat1 = call1.agent_turn
    journal.admit(scope1, history1)
    proposal = json.dumps(
        {
            "type": MARKER,
            "request_id": call1.id,
            "catalog_id": cat1.catalog_id,
            "actions": [
                {
                    "tool_ref": cat1.entries[0].ref,
                    "kind": "function",
                    "arguments": {},
                }
            ],
        }
    )
    res1 = finish_agent(call1, proposal)
    actions1 = res1["output"]
    journal.record(scope1, history1, actions1)
    call1.verified_child_handle = "handle_tool_cont_01"
    continuations.remember(call1, actions1, 1000.0)

    body2 = {
        **body1,
        "input": [
            *body1["input"],
            *actions1,
            {
                "type": "function_call_output",
                "call_id": actions1[0]["call_id"],
                "output": "page-1-contents",
            },
        ],
    }
    call2 = prepare_agent(body2, cfg, journal, owner, route=route, desktop=True)
    delta_tool = continuations.claim(call2, 1005.0)
    if (
        not delta_tool
        or call2.astra_child.get("handle") != "handle_tool_cont_01"
        or continuations.resumed < 1
        or continuations.saved_bytes <= 0
    ):
        raise AssertionError("Tool continuation did not resume child handle with delta")
    res2 = finish_agent(call2, "Tool continuation complete: page-1-contents")
    if "page-1-contents" not in res2["output"][0]["content"][0]["text"]:
        raise AssertionError("Tool continuation final answer mismatch")

    # 2. Multi-turn plain-text continuation (empty actions)
    body_t1 = {
        "model": "gpt-6.2-astra",
        "prompt_cache_key": "l2-cont-text",
        "input": [
            {
                "role": "user",
                "content": "Summarize architecture notes. " + ("detail " * 80),
            }
        ],
    }
    tcall1 = prepare_agent(body_t1, cfg, journal, owner, route=route, desktop=True)
    t_reply1 = "Architecture summary acknowledged."
    finish_agent(tcall1, t_reply1)
    tcall1.verified_child_handle = "handle_text_cont_01"
    rem_sig = inspect.signature(continuations.remember)
    if "assistant_text" in rem_sig.parameters:
        continuations.remember(tcall1, [], 2000.0, assistant_text=t_reply1)
    elif "reply" in rem_sig.parameters:
        continuations.remember(tcall1, [], 2000.0, reply=t_reply1)
    elif "answer" in rem_sig.parameters:
        continuations.remember(tcall1, [], 2000.0, answer=t_reply1)
    else:
        tcall1.verified_assistant_text = t_reply1
        continuations.remember(tcall1, [], 2000.0)

    body_t2 = {
        **body_t1,
        "input": [
            *body_t1["input"],
            {"role": "assistant", "content": t_reply1},
            {"role": "user", "content": "Now list two follow-up risks."},
        ],
    }
    tcall2 = prepare_agent(body_t2, cfg, journal, owner, route=route, desktop=True)
    delta_text = continuations.claim(tcall2, 2005.0)
    if not delta_text or tcall2.astra_child.get("handle") != "handle_text_cont_01":
        raise RuntimeError(
            "missing_capability: DesktopContinuations plain-text multi-turn continuation did not resume"
        )

    # Fork invalidation: changing history prefix must NOT reuse handle
    tcall2.verified_child_handle = "handle_text_cont_01"
    if "assistant_text" in rem_sig.parameters:
        continuations.remember(tcall2, [], 2010.0, assistant_text="Two risks listed.")
    elif "reply" in rem_sig.parameters:
        continuations.remember(tcall2, [], 2010.0, reply="Two risks listed.")
    elif "answer" in rem_sig.parameters:
        continuations.remember(tcall2, [], 2010.0, answer="Two risks listed.")
    else:
        continuations.remember(tcall2, [], 2010.0)

    fork_body = {
        **body_t1,
        "input": [
            {"role": "user", "content": "FORKED DIFFERENT ROOT QUESTION"},
            {"role": "assistant", "content": "Two risks listed."},
            {"role": "user", "content": "Next turn"},
        ],
    }
    fork_call = prepare_agent(fork_body, cfg, journal, owner, route=route, desktop=True)
    if continuations.claim(fork_call, 2015.0) is not None:
        raise AssertionError("Forked history erroneously reused continuation handle")

    return {
        "tool_continuation_resumed": True,
        "text_continuation_resumed": True,
        "fork_invalidation_verified": True,
        "total_resumed": continuations.resumed,
        "saved_bytes": continuations.saved_bytes,
    }


def _scenario_multi_lane_ab_overlap_fallback(token: str) -> dict:
    from windowbridge.api.bridge import complete
    from windowbridge.api.scheduler import Scheduler

    # 1. Real loopback concurrent A+B overlap check
    with tempfile.TemporaryDirectory(prefix="dw-l2-ab-") as td:
        server, pending, _ = _start_dry_native(token, Path(td), lanes=("A", "B"))
        stop = threading.Event()
        barrier = threading.Barrier(2, timeout=5.0)
        active_lock = threading.Lock()
        in_flight = [0]
        max_in_flight = [0]
        lanes_used: list[str] = []
        mids_used: list[str] = []
        errors: list[str] = []

        def lane_worker(lane_name: str, gen: str):
            try:
                while not stop.wait(0.005):
                    got = pending.get_for({lane_name: gen})
                    if not got:
                        continue
                    call, lane = got
                    if not pending.dispatch(call):
                        continue
                    call.route = (lane, gen, call.native_lease.mid)
                    pending.sent(call)
                    pending.taken(call)
                    with active_lock:
                        in_flight[0] += 1
                        max_in_flight[0] = max(max_in_flight[0], in_flight[0])
                        lanes_used.append(lane)
                        mids_used.append(call.native_lease.mid)
                    barrier.wait()
                    tag = "ALPHA" if "ALPHA" in call.text else "BETA"
                    call.finish(200, complete(call, f"LANE={lane};TAG={tag}"))
                    pending.acknowledge(call)
                    with active_lock:
                        in_flight[0] -= 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{lane_name}:{type(exc).__name__}: {exc}")

        ta = threading.Thread(target=lane_worker, args=("A", "genA"), daemon=True)
        tb = threading.Thread(target=lane_worker, args=("B", "genB"), daemon=True)
        ta.start()
        tb.start()
        try:
            def _send(tag: str):
                return _http_json(
                    server.server_port,
                    "POST",
                    "/v1/responses",
                    token=token,
                    body={
                        "model": "dot-window",
                        "input": f"Concurrent overlap marker {tag}",
                        "store": False,
                    },
                )

            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                f1 = pool.submit(_send, "ALPHA")
                f2 = pool.submit(_send, "BETA")
                s1, _, _, r1 = f1.result(timeout=10)
                s2, _, _, r2 = f2.result(timeout=10)
            if s1 != 200 or s2 != 200:
                raise AssertionError(f"Overlap HTTP statuses: {s1}, {s2}")
            t1 = r1["output"][0]["content"][0]["text"]
            t2 = r2["output"][0]["content"][0]["text"]
            if "TAG=ALPHA" not in t1 or "TAG=BETA" not in t2:
                raise AssertionError(f"Cross-talk detected: {t1!r} vs {t2!r}")
            if max_in_flight[0] != 2 or set(lanes_used) != {"A", "B"} or len(set(mids_used)) != 2:
                raise AssertionError(
                    f"Expected 2 overlapping lanes, got max={max_in_flight[0]}, lanes={lanes_used}"
                )
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            ta.join(2)
            tb.join(2)
            pending.close()
        if errors:
            raise AssertionError(f"Overlap worker errors: {errors}")

    # 2. Scheduler multi-lane consecutive miss cooldown & fallback verification
    now = [1000.0]
    sched = Scheduler(clock=lambda: now[0])
    try:
        digest = hashlib.sha256(b"l2-ab-fallback").hexdigest()
        live = {"A": "genA", "B": "genB"}
        for lane in ("A", "B"):
            sched.submit("owner", "responses", digest, lanes=(lane,))
            lease = sched.reserve(live)
            sched.dispatch(lease)
            sched.sent(lease)
            now[0] += 5
            sched.taken(lease)
            sched.finish(lease, "completed")
            sched.acknowledge(lease)

        # Inject 2 consecutive unclaimed pickup timeouts on lane B
        for _ in range(2):
            sched.submit("owner", "responses", digest, lanes=("B",))
            lease = sched.reserve(live)
            sched.dispatch(lease)
            sched.sent(lease)
            now[0] += 75
            sched.cancel("owner", lease.id, local=True)
            sched.finish(lease, "cancelled")
            sched.acknowledge(lease)

        diag_cooling = sched.lane_diagnostics(live)
        if not diag_cooling["B"]["in_cooldown"] or diag_cooling["B"]["consecutive_misses"] != 2:
            raise AssertionError(f"Lane B did not enter cooldown: {diag_cooling['B']}")

        # Hold A busy; multi-lane job must NOT spill onto cooling lane B
        sched.submit("owner", "responses", digest, lanes=("A", "B"))
        lease_a = sched.reserve(live)
        if lease_a is None or lease_a.lane != "A":
            raise AssertionError(f"Expected healthy lane A, got {lease_a}")
        sched.submit("owner", "responses", digest, lanes=("A", "B"))
        if sched.reserve(live) is not None:
            raise AssertionError("Cooling lane B erroneously accepted multi-lane job while A busy")

        # Single-lane job targeting ONLY B still works (strict single-lane compat)
        sched.submit("owner", "responses", digest, lanes=("B",))
        single_b = sched.reserve(live)
        if single_b is None or single_b.lane != "B":
            raise AssertionError("Single-lane job targeting B was blocked by cooldown")
        sched.dispatch(single_b)
        sched.sent(single_b)
        now[0] += 4
        sched.taken(single_b)
        sched.finish(single_b, "completed")
        sched.acknowledge(single_b)

        sched.dispatch(lease_a)
        sched.finish(lease_a, "completed")
        sched.acknowledge(lease_a)
        diag_recovered = sched.lane_diagnostics(live)
        if diag_recovered["B"]["in_cooldown"] or diag_recovered["B"]["consecutive_misses"] != 0:
            raise AssertionError(f"Lane B failed to recover after completion: {diag_recovered['B']}")
    finally:
        sched.close()

    return {
        "max_in_flight": max_in_flight[0],
        "overlap_lanes": sorted(set(lanes_used)),
        "b_entered_cooldown_after_2_misses": True,
        "multi_lane_shielded_while_a_busy": True,
        "single_lane_b_unblocked": True,
        "b_recovered_on_completion": True,
    }


def _scenario_json_image_tool_mix(token: str) -> dict:
    from windowbridge.api.bridge import complete
    from windowbridge.api.tools import MARKER

    png_url = make_solid_png_data_url((0, 255, 0), 16, 16)
    challenge = "ECHO_" + secrets.token_hex(8)
    photo_verified = [False]
    mix_photo_verified = [False]

    with tempfile.TemporaryDirectory(prefix="dw-l2-mix-") as td:
        server, pending, _ = _start_dry_native(
            token, Path(td), lanes=("A",), allowed_functions=("echo_test",)
        )
        stop = threading.Event()
        errors: list[str] = []

        def worker():
            try:
                while not stop.wait(0.005):
                    got = pending.get_for({"A": "gen-mix"})
                    if not got:
                        continue
                    call, lane = got
                    if not pending.dispatch(call):
                        continue
                    call.route = (lane, "gen-mix", call.native_lease.mid)
                    pending.sent(call)
                    pending.taken(call)
                    nt = getattr(call.request, "native_tools", None)
                    if nt is not None and nt.choice != "none" and nt.declared:
                        if len(call.photos) == 1 and call.photos[0].startswith("/9j/"):
                            mix_photo_verified[0] = True
                        answer = json.dumps(
                            {
                                "type": MARKER,
                                "request_id": call.id,
                                "calls": [
                                    {
                                        "name": "echo_test",
                                        "arguments": {"value": "mix_ok"},
                                    }
                                ],
                            }
                        )
                    elif nt is not None and challenge in call.text:
                        answer = challenge
                    elif call.request.output_schema is not None:
                        answer = '{"value":47}'
                    elif call.photos:
                        if len(call.photos) == 1 and call.photos[0].startswith("/9j/"):
                            photo_verified[0] = True
                        answer = "green"
                    else:
                        answer = "ok"
                    call.finish(200, complete(call, answer))
                    pending.acknowledge(call)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        try:
            # 1. Image turn
            s_img, _, _, r_img = _http_json(
                server.server_port,
                "POST",
                "/v1/responses",
                token=token,
                body={
                    "model": "dot-window",
                    "store": False,
                    "input": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "What color is the square?"},
                                {"type": "input_image", "image_url": png_url},
                            ],
                        }
                    ],
                },
            )
            if s_img != 200 or r_img["output"][0]["content"][0]["text"] != "green":
                raise AssertionError(f"Image turn failed: {s_img} {r_img}")

            # 2. Strict JSON Schema turn
            s_json, _, _, r_json = _http_json(
                server.server_port,
                "POST",
                "/v1/responses",
                token=token,
                body={
                    "model": "dot-window",
                    "store": False,
                    "input": "Return value equal to 31 plus 16.",
                    "text": {
                        "format": {
                            "type": "json_schema",
                            "name": "math_check",
                            "strict": True,
                            "schema": {
                                "type": "object",
                                "properties": {"value": {"type": "integer"}},
                                "required": ["value"],
                                "additionalProperties": False,
                            },
                        }
                    },
                },
            )
            if s_json != 200 or json.loads(r_json["output"][0]["content"][0]["text"]) != {"value": 47}:
                raise AssertionError(f"Strict JSON turn failed: {s_json} {r_json}")

            # 3. Tool + image mix roundtrip
            specs = [
                {
                    "type": "function",
                    "name": "echo_test",
                    "strict": True,
                    "parameters": {
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                        "required": ["value"],
                        "additionalProperties": False,
                    },
                }
            ]
            history: list[dict] = [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Propose echo_test with mix_ok."},
                        {"type": "input_image", "image_url": png_url},
                    ],
                }
            ]
            s_t1, _, _, r_t1 = _http_json(
                server.server_port,
                "POST",
                "/v1/responses",
                token=token,
                body={
                    "model": "dot-window",
                    "store": False,
                    "input": history,
                    "tools": specs,
                    "tool_choice": "required",
                },
            )
            if s_t1 != 200 or r_t1["output"][0]["type"] != "function_call":
                raise AssertionError(f"Tool mix turn 1 failed: {s_t1} {r_t1}")
            fc = r_t1["output"][0]
            if fc["name"] != "echo_test" or json.loads(fc["arguments"]) != {"value": "mix_ok"}:
                raise AssertionError(f"Unexpected function call: {fc}")

            history2 = [
                *history,
                fc,
                {
                    "type": "function_call_output",
                    "call_id": fc["call_id"],
                    "output": challenge,
                },
            ]
            s_t2, _, _, r_t2 = _http_json(
                server.server_port,
                "POST",
                "/v1/responses",
                token=token,
                body={
                    "model": "dot-window",
                    "store": False,
                    "input": history2,
                    "tools": specs,
                    "tool_choice": "none",
                },
            )
            if s_t2 != 200 or r_t2["output"][0]["content"][0]["text"] != challenge:
                raise AssertionError(f"Tool mix turn 2 failed: {s_t2} {r_t2}")
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            t.join(2)
            pending.close()
        if errors:
            raise AssertionError(f"Mix worker errors: {errors}")

    if not photo_verified[0] or not mix_photo_verified[0]:
        raise AssertionError("Expected canonical JPEG normalization on image + tool mix")

    return {
        "image_jpeg_normalized": photo_verified[0],
        "strict_json_value": 47,
        "image_plus_tool_verified": mix_photo_verified[0],
        "tool_roundtrip_verified": True,
    }


def _scenario_http11_chunked_localhost_tokens_compact(token: str) -> dict:
    from windowbridge.api.bridge import complete

    with tempfile.TemporaryDirectory(prefix="dw-l2-http-") as td:
        server, pending, unsupported = _start_dry_native(
            token,
            Path(td),
            lanes=("A",),
            estimate_usage=True,
            local_compact=True,
        )
        if unsupported:
            server.shutdown()
            server.server_close()
            pending.close()
            raise RuntimeError(
                f"missing_capability: start_native lacks {unsupported}"
            )
        stop = threading.Event()
        errors: list[str] = []

        def worker():
            try:
                while not stop.wait(0.005):
                    got = pending.get_for({"A": "gen-http"})
                    if not got:
                        continue
                    call, lane = got
                    if not pending.dispatch(call):
                        continue
                    call.route = (lane, "gen-http", call.native_lease.mid)
                    pending.sent(call)
                    pending.taken(call)
                    call.finish(200, complete(call, "chunked-http11-ok"))
                    pending.acknowledge(call)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{type(exc).__name__}: {exc}")

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        try:
            # 1. HTTP/1.1 + Host: localhost:<port>
            s_loc, ver_loc, _, models_body = _http_json(
                server.server_port,
                "GET",
                "/v1/models",
                token=token,
                host="localhost",
                host_header=f"localhost:{server.server_port}",
            )
            if s_loc != 200 or ver_loc != 11:
                raise AssertionError(
                    f"Expected HTTP/1.1 200 on localhost Host, got status={s_loc}, version={ver_loc}"
                )

            # 2. Reject non-loopback Host & Origin
            s_evil_host, _, _, _ = _http_json(
                server.server_port,
                "GET",
                "/v1/models",
                token=token,
                host_header=f"evil.example:{server.server_port}",
            )
            s_evil_origin, _, _, _ = _http_json(
                server.server_port,
                "GET",
                "/v1/models",
                token=token,
                extra_headers={"Origin": "https://evil.example"},
            )
            if s_evil_host != 403 or s_evil_origin != 403:
                raise AssertionError(
                    f"Expected 403 for evil Host/Origin, got {s_evil_host}/{s_evil_origin}"
                )

            # 3. Transfer-Encoding: chunked POST
            proto_c, s_chunked, _, r_chunked = _chunked_post_json(
                server.server_port,
                "/v1/responses",
                {
                    "model": "dot-window",
                    "input": "Chunked transfer verification body",
                    "store": False,
                },
                token=token,
                host="localhost",
                host_header=f"localhost:{server.server_port}",
            )
            if (
                not proto_c.startswith("HTTP/1.1")
                or s_chunked != 200
                or r_chunked["output"][0]["content"][0]["text"] != "chunked-http11-ok"
            ):
                raise AssertionError(
                    f"Chunked POST failed: proto={proto_c} status={s_chunked} body={r_chunked}"
                )

            # 4. RFC 9112 smuggling rejection (Content-Length + Transfer-Encoding)
            smuggle_req = (
                f"POST /v1/responses HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.server_port}\r\n"
                f"Authorization: Bearer {token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: 2\r\n"
                f"Transfer-Encoding: chunked\r\n"
                f"Connection: close\r\n\r\n"
                f"0\r\n\r\n"
            ).encode("ascii")
            _, s_smuggle, _, _ = _raw_http_exchange(server.server_port, smuggle_req)
            if s_smuggle not in (400, 403):
                raise AssertionError(
                    f"RFC 9112 CL+TE request was not rejected (status={s_smuggle})"
                )

            # 5. POST /v1/responses/input_tokens
            s_tok, _, _, r_tok = _http_json(
                server.server_port,
                "POST",
                "/v1/responses/input_tokens",
                token=token,
                body={
                    "model": "dot-window",
                    "instructions": "Be concise.",
                    "input": "Count input tokens for this synthetic request.",
                },
            )
            if (
                s_tok != 200
                or not isinstance(r_tok, dict)
                or r_tok.get("object") != "response.input_tokens"
                or type(r_tok.get("input_tokens")) is not int
                or r_tok["input_tokens"] <= 0
            ):
                raise AssertionError(f"input_tokens check failed: {s_tok} {r_tok}")

            # 6. POST /v1/responses/compact
            s_cmp, _, h_cmp, r_cmp = _http_json(
                server.server_port,
                "POST",
                "/v1/responses/compact",
                token=token,
                body={
                    "model": "dot-window",
                    "input": [
                        {"role": "user", "content": "Turn 1 context " + ("alpha " * 30)},
                        {"role": "assistant", "content": "Turn 1 reply " + ("beta " * 30)},
                        {"role": "user", "content": "Turn 2 context " + ("gamma " * 30)},
                        {"role": "assistant", "content": "Turn 2 reply " + ("delta " * 30)},
                        {"role": "user", "content": "Latest question."},
                    ],
                },
            )
            if (
                s_cmp != 200
                or not isinstance(r_cmp, dict)
                or r_cmp.get("object") != "response.compaction"
                or r_cmp.get("dotwindow_local_summary") is not True
                or not h_cmp.get("x-dotwindow-compaction")
            ):
                raise AssertionError(f"compact check failed: {s_cmp} {h_cmp} {r_cmp}")
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            t.join(2)
            pending.close()
        if errors:
            raise AssertionError(f"HTTP parity worker errors: {errors}")

    return {
        "http_version": "HTTP/1.1",
        "localhost_host_accepted": True,
        "evil_host_and_origin_rejected": True,
        "chunked_post_accepted": True,
        "cl_plus_te_smuggling_rejected": s_smuggle,
        "input_tokens": r_tok["input_tokens"],
        "compact_header": h_cmp.get("x-dotwindow-compaction"),
        "compact_local_summary_flag": r_cmp.get("dotwindow_local_summary"),
        "models_count": len((models_body or {}).get("data", [])),
    }


DRY_RUN_SCENARIOS = {
    "reply_parts_256k": _scenario_reply_parts_256k,
    "progressive_partial_parts": _scenario_progressive_partial_parts,
    "continuations_text_and_tool": _scenario_continuations_text_and_tool,
    "multi_lane_ab_overlap_fallback": _scenario_multi_lane_ab_overlap_fallback,
    "json_image_tool_mix": _scenario_json_image_tool_mix,
    "http11_chunked_localhost_tokens_compact": _scenario_http11_chunked_localhost_tokens_compact,
}


def run_dry(scenarios: list[str] | None = None) -> dict:
    selected = scenarios or list(SCENARIO_ORDER)
    unknown = [s for s in selected if s not in DRY_RUN_SCENARIOS]
    if unknown:
        raise ValueError(f"Unknown scenario(s): {unknown}")
    ephemeral_token = secrets.token_urlsafe(36)
    results = []
    for name in selected:
        t0 = time.monotonic()
        try:
            details = DRY_RUN_SCENARIOS[name](ephemeral_token)
            results.append(
                {
                    "name": name,
                    "passed": True,
                    "evidence_level": "L0_L1_DRY_RUN",
                    "duration_ms": round((time.monotonic() - t0) * 1000, 2),
                    "details": details,
                    "error": None,
                }
            )
        except Exception as exc:  # noqa: BLE001
            results.append(
                {
                    "name": name,
                    "passed": False,
                    "evidence_level": "L0_L1_DRY_RUN",
                    "duration_ms": round((time.monotonic() - t0) * 1000, 2),
                    "details": {},
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    passed_count = sum(1 for r in results if r["passed"])
    report = {
        "schema_version": 1,
        "kind": "native_l2_acceptance_report",
        "mode": "dry_run",
        "evidence_level": "L0_L1_DRY_RUN",
        "live_dot_verified": False,
        "honest_boundary": (
            "Dry-run uses synthetic loopback transport and in-memory/temp fixtures only. "
            "It verifies local HTTP, scheduler, reply-parts reassembly, and protocol "
            "invariants (L0/L1), NOT live Dot model quality, online Worker deployment, "
            "or real channel throughput (L2)."
        ),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "ok": passed_count == len(results),
        "passed": passed_count,
        "total": len(results),
        "scenarios": results,
    }
    return sanitize_report(report, secrets_to_redact=(ephemeral_token,))


def run_live(
    base_url: str,
    *,
    token: str,
    model: str = "dot-window",
    timeout: float = 180.0,
) -> dict:
    """Operator-authorized live L2 checks against a local loopback DotWindow server."""
    host, port, prefix = validate_loopback_base_url(base_url)
    if not token or len(token) < 16:
        raise ValueError("Set DOTWINDOW_API_TOKEN (or OPENAI_API_KEY) for --live runs.")

    results = []

    def _run_case(name: str, fn):
        t0 = time.monotonic()
        try:
            details = fn()
            results.append(
                {
                    "name": name,
                    "passed": True,
                    "evidence_level": "L2_LIVE",
                    "duration_ms": round((time.monotonic() - t0) * 1000, 2),
                    "details": details,
                    "error": None,
                }
            )
        except Exception as exc:  # noqa: BLE001
            results.append(
                {
                    "name": name,
                    "passed": False,
                    "evidence_level": "L2_LIVE",
                    "duration_ms": round((time.monotonic() - t0) * 1000, 2),
                    "details": {},
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )

    def _live_http_and_endpoints():
        s_m, ver, _, m_body = _http_json(
            port,
            "GET",
            f"{prefix}/models",
            token=token,
            host="localhost",
            host_header=f"localhost:{port}",
            timeout=15.0,
        )
        if s_m != 200:
            raise AssertionError(f"GET /v1/models returned {s_m}")
        s_tok, _, _, r_tok = _http_json(
            port,
            "POST",
            f"{prefix}/responses/input_tokens",
            token=token,
            host=host,
            body={"model": model, "input": "L2 live token estimate probe"},
            timeout=15.0,
        )
        s_cmp, _, h_cmp, _ = _http_json(
            port,
            "POST",
            f"{prefix}/responses/compact",
            token=token,
            host=host,
            body={
                "model": model,
                "input": [
                    {"role": "user", "content": "Hello"},
                    {"role": "assistant", "content": "Hi"},
                    {"role": "user", "content": "Continue"},
                ],
            },
            timeout=15.0,
        )
        return {
            "http_version": f"HTTP/1.{ver - 10}" if ver >= 10 else str(ver),
            "models": [m.get("id") for m in (m_body or {}).get("data", [])],
            "input_tokens_status": s_tok,
            "input_tokens": r_tok.get("input_tokens") if isinstance(r_tok, dict) else None,
            "compact_status": s_cmp,
            "compact_header": h_cmp.get("x-dotwindow-compaction"),
        }

    def _live_chunked_strict_json():
        proto, status, headers, body = _chunked_post_json(
            port,
            f"{prefix}/responses",
            {
                "model": model,
                "store": False,
                "input": "Return just a JSON object with value equal to 31 plus 16.",
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "l2_math_check",
                        "strict": True,
                        "schema": {
                            "type": "object",
                            "properties": {"value": {"type": "integer"}},
                            "required": ["value"],
                            "additionalProperties": False,
                        },
                    }
                },
            },
            token=token,
            host=host,
            timeout=timeout,
        )
        if status != 200:
            raise AssertionError(f"Live strict JSON returned HTTP {status}")
        parsed = json.loads(body["output"][0]["content"][0]["text"])
        if parsed != {"value": 47}:
            raise AssertionError(f"Expected value=47, got {parsed}")
        return {
            "protocol": proto,
            "backend": headers.get("x-dotwindow-backend"),
            "value": parsed["value"],
        }

    def _live_image_check():
        png_url = make_solid_png_data_url((0, 255, 0), 64, 64)
        status, _, headers, body = _http_json(
            port,
            "POST",
            f"{prefix}/responses",
            token=token,
            host=host,
            body={
                "model": model,
                "store": False,
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "What color is the square? Answer in one English word.",
                            },
                            {"type": "input_image", "image_url": png_url},
                        ],
                    }
                ],
            },
            timeout=timeout,
        )
        if status != 200:
            raise AssertionError(f"Live image turn returned HTTP {status}")
        reply = body["output"][0]["content"][0]["text"].strip().lower()
        if "green" not in reply:
            raise AssertionError("Live image reply did not identify green square")
        return {
            "matched_green": True,
            "backend": headers.get("x-dotwindow-backend"),
        }

    def _live_sse_stream():
        status, _, headers, events = _sse_post_responses(
            port,
            f"{prefix}/responses",
            {
                "model": model,
                "store": False,
                "stream": True,
                "input": "Reply with one short sentence confirming DotWindow live SSE.",
            },
            token=token,
            host=host,
            timeout=timeout,
        )
        if status != 200:
            raise AssertionError(f"Live SSE returned HTTP {status}")
        deltas = [
            data["delta"]
            for _, kind, data in events
            if kind == "response.output_text.delta"
            or (isinstance(data, dict) and data.get("type") == "response.output_text.delta")
        ]
        completed_ev = [
            data
            for _, kind, data in events
            if kind == "response.completed"
            or (isinstance(data, dict) and data.get("type") == "response.completed")
        ]
        if not deltas or not completed_ev:
            raise AssertionError("Live SSE missing delta or completed event")
        return {
            "streaming_header": headers.get("x-dotwindow-streaming"),
            "delta_count": len(deltas),
            "output_bytes": len("".join(deltas).encode("utf-8")),
        }

    _run_case("live_http_endpoints", _live_http_and_endpoints)
    _run_case("live_chunked_strict_json", _live_chunked_strict_json)
    _run_case("live_image_recognition", _live_image_check)
    _run_case("live_sse_streaming", _live_sse_stream)

    passed_count = sum(1 for r in results if r["passed"])
    report = {
        "schema_version": 1,
        "kind": "native_l2_acceptance_report",
        "mode": "live",
        "evidence_level": "L2_LIVE",
        "live_dot_verified": passed_count == len(results),
        "target_host": host,
        "target_port": port,
        "model": model,
        "honest_boundary": (
            "Live L2 run against operator-started loopback DotWindow instance. "
            "Passed checks reflect this specific binding, Worker version, and model run."
        ),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "ok": passed_count == len(results),
        "passed": passed_count,
        "total": len(results),
        "scenarios": results,
    }
    return sanitize_report(
        report,
        secrets_to_redact=(
            token,
            os.environ.get("DOTWINDOW_API_TOKEN", ""),
            os.environ.get("OPENAI_API_KEY", ""),
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Run 100%% offline synthetic loopback acceptance matrix (L0/L1).",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="Run operator-authorized live L2 acceptance against local loopback DotWindow.",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Explicit loopback URL for --live (e.g. http://127.0.0.1:8765/v1).",
    )
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        help="Required explicit confirmation for --live mode.",
    )
    parser.add_argument(
        "--model",
        default="dot-window",
        help="Model alias for --live checks (default: dot-window).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=180.0,
        help="Per-request timeout seconds for --live checks.",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        choices=SCENARIO_ORDER,
        help="Restrict --dry-run to specific scenario(s).",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Write sanitized JSON summary report to this file.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON report to stdout.",
    )
    args = parser.parse_args(argv)

    if args.dry_run:
        report = run_dry(args.scenario)
    else:
        if not args.confirm_live or not args.base_url:
            parser.error("--live requires both --base-url and --confirm-live.")
        token = os.environ.get("DOTWINDOW_API_TOKEN") or os.environ.get("OPENAI_API_KEY") or ""
        report = run_live(
            args.base_url,
            token=token,
            model=args.model,
            timeout=args.timeout,
        )

    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(serialized + "\n", encoding="utf-8")

    if args.json:
        print(serialized)
    else:
        print(
            f"DotWindow Native Acceptance ({report['evidence_level']}): "
            f"{report['passed']}/{report['total']} passed "
            f"(live_dot_verified={report['live_dot_verified']})"
        )
        for item in report["scenarios"]:
            mark = "PASS" if item["passed"] else "FAIL"
            extra = f" — {item['error']}" if item["error"] else ""
            print(f"  [{mark}] {item['name']} ({item['duration_ms']} ms){extra}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
