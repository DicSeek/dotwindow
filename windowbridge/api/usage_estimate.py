"""Deterministic offline token estimation and Chat stop-sequence helpers.

All usage numbers returned by this module are local estimates for opt-in
compatibility only (disclosed via `X-DotWindow-Usage: estimated`) and NEVER
perform network calls or claim authoritative upstream billing counts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from typing import Any

from ..responses_protocol import Invalid

USAGE_HEADER = ("X-DotWindow-Usage", "estimated")

_MAX_DETAILED_CHARS = 512_000
_MAX_WALK_DEPTH = 32
_MAX_WALK_NODES = 8192

# Known OpenAI tiktoken BPE blob SHA-1 cache keys (used only to verify a local
# cache file already exists on disk before calling tiktoken, preventing any
# implicit network download).
_TIKTOKEN_KNOWN_CACHES = (
    (
        "o200k_base",
        hashlib.sha1(
            b"https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
        ).hexdigest(),
    ),
    (
        "cl100k_base",
        hashlib.sha1(
            b"https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
        ).hexdigest(),
    ),
)

# Disjoint, single-level character classes: guaranteed linear O(n) scanning
# with zero catastrophic backtracking.
_TOKEN_SPAN_RE = re.compile(
    r"[A-Za-z]+"
    r"|[0-9]+"
    r"|[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]"
    r"|\n+"
    r"|[ \t\r]+"
    r"|[^\sA-Za-z0-9\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]+"
)

_CACHED_ENCODER: Any = None
_ENCODER_CHECKED = False


def _tiktoken_cache_dirs() -> list[str]:
    dirs: list[str] = []
    for key in ("TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"):
        val = os.environ.get(key)
        if val:
            dirs.append(val)
    dirs.append(os.path.join(tempfile.gettempdir(), "data-gym-cache"))
    return dirs


def _get_tiktoken_encoder():
    global _CACHED_ENCODER, _ENCODER_CHECKED
    if _ENCODER_CHECKED:
        return _CACHED_ENCODER
    _ENCODER_CHECKED = True
    try:
        import tiktoken  # type: ignore[import-not-found]
    except Exception:
        _CACHED_ENCODER = None
        return None
    has_network_loader = hasattr(tiktoken, "load") and hasattr(
        getattr(tiktoken, "load"), "read_file_cached"
    )
    cache_dirs = _tiktoken_cache_dirs() if has_network_loader else []
    for name, cache_key in _TIKTOKEN_KNOWN_CACHES:
        if has_network_loader and not any(
            os.path.isfile(os.path.join(d, cache_key)) for d in cache_dirs
        ):
            continue
        try:
            enc = tiktoken.get_encoding(name)
            if hasattr(enc, "encode"):
                _CACHED_ENCODER = enc
                return enc
        except Exception:
            continue
    _CACHED_ENCODER = None
    return None


def _offline_estimate_tokens(text: str) -> int:
    if not text:
        return 0
    if len(text) > _MAX_DETAILED_CHARS:
        head = text[:_MAX_DETAILED_CHARS]
        tail_bytes = len(text[_MAX_DETAILED_CHARS:].encode("utf-8", errors="replace"))
        tail_tokens = (tail_bytes + 3) // 4
    else:
        head = text
        tail_tokens = 0
    total = 0
    for match in _TOKEN_SPAN_RE.finditer(head):
        span = match.group(0)
        ch = span[0]
        n = len(span)
        if ("A" <= ch <= "Z") or ("a" <= ch <= "z"):
            total += 1 if n <= 6 else (n + 3) // 4
        elif "0" <= ch <= "9":
            total += (n + 2) // 3
        elif ch == "\n":
            total += (n + 1) // 2
        elif ch in (" ", "\t", "\r"):
            # Single inter-word spaces typically merge into adjacent BPE tokens;
            # indentation / multi-space runs consume roughly 1 token per 4 chars.
            if n > 1:
                total += (n + 3) // 4
        elif ord(ch) < 128:
            # ASCII punctuation/symbols.
            total += (n + 1) // 2
        elif n == 1 and (
            0x3000 <= ord(ch) <= 0x30FF
            or 0x3400 <= ord(ch) <= 0x4DBF
            or 0x4E00 <= ord(ch) <= 0x9FFF
            or 0xAC00 <= ord(ch) <= 0xD7AF
            or 0xF900 <= ord(ch) <= 0xFAFF
            or 0xFF00 <= ord(ch) <= 0xFFEF
        ):
            total += 1
        else:
            byte_len = len(span.encode("utf-8", errors="replace"))
            total += max(1, (byte_len + 2) // 3)
    return max(1, total + tail_tokens)


def estimate_tokens(text: str) -> int:
    """Return a deterministic offline token estimate for `text` (never calls network)."""
    if not isinstance(text, str):
        raise TypeError("text must be a str")
    if not text:
        return 0
    enc = _get_tiktoken_encoder()
    if enc is not None:
        try:
            if len(text) > _MAX_DETAILED_CHARS:
                head = text[:_MAX_DETAILED_CHARS]
                tail_bytes = len(
                    text[_MAX_DETAILED_CHARS:].encode("utf-8", errors="replace")
                )
                tail_tokens = (tail_bytes + 3) // 4
            else:
                head = text
                tail_tokens = 0
            try:
                head_tokens = len(enc.encode(head, disallowed_special=()))
            except TypeError:
                head_tokens = len(enc.encode(head))
            return max(1, head_tokens + tail_tokens)
        except Exception:
            pass
    return _offline_estimate_tokens(text)


def _image_tokens(part: dict) -> int:
    detail = part.get("detail")
    if detail is None and isinstance(part.get("image_url"), dict):
        detail = part["image_url"].get("detail")
    if detail == "low":
        return 85
    if detail in ("high", "original"):
        return 512
    return 255


def _file_tokens(part: dict) -> int:
    inner = part.get("file") if isinstance(part.get("file"), dict) else part
    total = 16
    filename = inner.get("filename")
    if isinstance(filename, str) and filename:
        total += estimate_tokens(filename)
    file_data = inner.get("file_data")
    if isinstance(file_data, str) and file_data:
        # Bounded estimate proportional to encoded size without tokenizing base64 text.
        total += min(4096, max(64, len(file_data) // 16))
    elif isinstance(inner.get("file_id"), str) and inner["file_id"]:
        total += 256
    return total


def _walk_structured(obj: Any, budget: list[int], depth: int = 0) -> int:
    """Deterministically estimate tokens for bounded JSON-like structures (tools, schemas)."""
    if budget[0] <= 0 or depth > _MAX_WALK_DEPTH:
        return 0
    budget[0] -= 1
    if obj is None:
        return 1
    if isinstance(obj, bool):
        return 1
    if isinstance(obj, (int, float)):
        return estimate_tokens(str(obj))
    if isinstance(obj, str):
        if obj.startswith("data:") and ";base64," in obj[:64]:
            return 255
        return estimate_tokens(obj)
    if isinstance(obj, list):
        total = 1
        for item in obj:
            if budget[0] <= 0:
                break
            total += _walk_structured(item, budget, depth + 1)
        return total
    if isinstance(obj, dict):
        total = 2
        for k, v in obj.items():
            if budget[0] <= 0:
                break
            if isinstance(k, str):
                total += estimate_tokens(k) + 1
            total += _walk_structured(v, budget, depth + 1)
        return total
    return 1


def _json_tokens(obj: Any, budget: list[int]) -> int:
    try:
        encoded = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError, RecursionError):
        return _walk_structured(obj, budget)
    if len(encoded) <= _MAX_DETAILED_CHARS:
        return estimate_tokens(encoded)
    return _walk_structured(obj, budget)


def _content_tokens(content: Any, budget: list[int], depth: int = 0) -> int:
    if budget[0] <= 0 or depth > _MAX_WALK_DEPTH or content is None:
        return 0
    budget[0] -= 1
    if isinstance(content, str):
        return estimate_tokens(content)
    if not isinstance(content, list):
        return _walk_structured(content, budget, depth + 1)
    total = 0
    for part in content:
        if budget[0] <= 0:
            break
        if isinstance(part, str):
            total += estimate_tokens(part)
            continue
        if not isinstance(part, dict):
            total += _walk_structured(part, budget, depth + 1)
            continue
        budget[0] -= 1
        ptype = part.get("type")
        if ptype in ("input_text", "output_text", "text"):
            text = part.get("text")
            if isinstance(text, str):
                total += estimate_tokens(text)
        elif ptype == "refusal":
            refusal = part.get("refusal")
            if isinstance(refusal, str):
                total += estimate_tokens(refusal)
        elif ptype in ("input_image", "image_url"):
            total += _image_tokens(part)
        elif ptype in ("input_file", "file"):
            total += _file_tokens(part)
        else:
            total += _walk_structured(part, budget, depth + 1)
    return total


def _item_tokens(item: Any, budget: list[int]) -> int:
    if budget[0] <= 0:
        return 0
    if isinstance(item, str):
        return estimate_tokens(item) + 3
    if not isinstance(item, dict):
        return _walk_structured(item, budget)
    budget[0] -= 1
    itype = item.get("type")
    if itype == "function_call":
        total = 4
        if isinstance(item.get("name"), str):
            total += estimate_tokens(item["name"])
        if isinstance(item.get("arguments"), str):
            total += estimate_tokens(item["arguments"])
        return total
    if itype == "function_call_output":
        return 4 + _content_tokens(item.get("output"), budget)
    if itype == "custom_tool_call":
        total = 4
        if isinstance(item.get("name"), str):
            total += estimate_tokens(item["name"])
        if isinstance(item.get("input"), str):
            total += estimate_tokens(item["input"])
        return total
    if itype == "custom_tool_call_output":
        return 4 + _content_tokens(item.get("output"), budget)
    if itype == "item_reference":
        return 4

    # Message (Responses message item or Chat Completions message object).
    total = 4
    name = item.get("name")
    if isinstance(name, str) and name:
        total += estimate_tokens(name) + 1
    if "content" in item:
        total += _content_tokens(item.get("content"), budget)
    refusal = item.get("refusal")
    if isinstance(refusal, str) and refusal:
        total += estimate_tokens(refusal)
    tool_calls = item.get("tool_calls")
    if isinstance(tool_calls, list):
        for tc in tool_calls:
            if budget[0] <= 0:
                break
            if isinstance(tc, dict):
                budget[0] -= 1
                total += 4
                fn = tc.get("function")
                if isinstance(fn, dict):
                    if isinstance(fn.get("name"), str):
                        total += estimate_tokens(fn["name"])
                    if isinstance(fn.get("arguments"), str):
                        total += estimate_tokens(fn["arguments"])
    func_call = item.get("function_call")
    if isinstance(func_call, dict):
        total += 4
        if isinstance(func_call.get("name"), str):
            total += estimate_tokens(func_call["name"])
        if isinstance(func_call.get("arguments"), str):
            total += estimate_tokens(func_call["arguments"])
    return total


def estimate_input_tokens(body: dict) -> int:
    """Walk instructions, input/messages, tools, and output format to estimate input tokens."""
    if not isinstance(body, dict):
        raise Invalid("Expected a JSON object.", "invalid_body")
    budget = [_MAX_WALK_NODES]
    total = 0

    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions:
        total += estimate_tokens(instructions) + 4

    raw_input = body.get("input")
    if isinstance(raw_input, str):
        if raw_input:
            total += estimate_tokens(raw_input) + 3
    elif isinstance(raw_input, list):
        for item in raw_input:
            if budget[0] <= 0:
                break
            total += _item_tokens(item, budget)

    messages = body.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if budget[0] <= 0:
                break
            total += _item_tokens(msg, budget)

    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        total += 4
        for tool in tools:
            if budget[0] <= 0:
                break
            total += _json_tokens(tool, budget) + 2

    functions = body.get("functions")
    if isinstance(functions, list) and functions:
        total += 4
        for fn in functions:
            if budget[0] <= 0:
                break
            total += _json_tokens(fn, budget) + 2

    text_cfg = body.get("text")
    if isinstance(text_cfg, dict):
        fmt = text_cfg.get("format")
        if isinstance(fmt, dict) and fmt != {"type": "text"}:
            total += _json_tokens(fmt, budget) + 2

    response_format = body.get("response_format")
    if isinstance(response_format, dict) and response_format != {"type": "text"}:
        total += _json_tokens(response_format, budget) + 2

    return total


def input_tokens_response(body: dict) -> dict:
    """Return OpenAI `POST /v1/responses/input_tokens` response object (estimated)."""
    if not isinstance(body, dict):
        raise Invalid("Expected a JSON object.", "invalid_body")
    return {
        "object": "response.input_tokens",
        "input_tokens": estimate_input_tokens(body),
    }


def estimate_usage(body: dict, output_text: str, *, wire: str) -> dict:
    """Return schema-valid estimated usage for opt-in `X-DotWindow-Usage: estimated`."""
    if wire not in ("responses", "chat"):
        raise ValueError("wire must be 'responses' or 'chat'")
    if output_text is None:
        output_text = ""
    if not isinstance(output_text, str):
        raise TypeError("output_text must be a str")
    input_tokens = estimate_input_tokens(body)
    output_tokens = estimate_tokens(output_text)
    total_tokens = input_tokens + output_tokens
    if wire == "responses":
        return {
            "input_tokens": input_tokens,
            "input_tokens_details": {
                "cached_tokens": 0,
                "cache_write_tokens": 0,
            },
            "output_tokens": output_tokens,
            "output_tokens_details": {
                "reasoning_tokens": 0,
            },
            "total_tokens": total_tokens,
        }
    return {
        "prompt_tokens": input_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": total_tokens,
        "prompt_tokens_details": {
            "cached_tokens": 0,
            "audio_tokens": 0,
        },
        "completion_tokens_details": {
            "reasoning_tokens": 0,
            "audio_tokens": 0,
            "accepted_prediction_tokens": 0,
            "rejected_prediction_tokens": 0,
        },
    }


def apply_stop_sequences(text: str, stop: tuple[str, ...]) -> tuple[str, bool]:
    """Return `(truncated_text, matched)` at the earliest occurrence of any stop sequence."""
    if not isinstance(text, str):
        raise TypeError("text must be a str")
    if not text or not stop:
        return text, False
    earliest: int | None = None
    for seq in stop:
        if not isinstance(seq, str) or not seq:
            continue
        idx = text.find(seq)
        if idx != -1 and (earliest is None or idx < earliest):
            earliest = idx
            if earliest == 0:
                break
    if earliest is None:
        return text, False
    return text[:earliest], True
