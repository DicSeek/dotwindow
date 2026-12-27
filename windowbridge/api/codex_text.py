"""Opt-in, fail-closed text-only profile for an observed stock Codex executable.

The client product is a compatibility hint, not authentication or authorization.
Only the regular authenticated /v1/responses handler can select this profile.
"""

import hashlib
import json
import re

from ..responses_api import Call
from ..responses_codex import parse_codex
from ..responses_protocol import ADVANCED_TEXT_MAX, ADVANCED_WIRE_MAX, Invalid, compact

PRODUCT = "codex_exec/0.179.0-alpha.5.1"
DECLARATIONS_SHA256 = "9ec37f4878a7a1f622dfd3210fe57ae5144e2326588473d3f0fc8b88173299de"
FIELDS = {
    "client_metadata",
    "include",
    "input",
    "model",
    "parallel_tool_calls",
    "prompt_cache_key",
    "reasoning",
    "store",
    "stream",
    "tool_choice",
    "tools",
}
META = {
    "originator",
    "root_turn_id",
    "session_id",
    "thread_id",
    "turn_id",
    "x-codex-installation-id",
    "x-codex-turn-metadata",
    "x-codex-window-id",
}


def enabled_flag(env):
    val = env.get("DOTWINDOW_API_CODEX_TEXT", "0")
    if val not in ("0", "1"):
        raise ValueError("DOTWINDOW_API_CODEX_TEXT must be 0 or 1.")
    return val == "1"


def selected(enabled, agent, wire):
    return bool(
        enabled is True
        and wire == "responses"
        and isinstance(agent, str)
        and agent.split(" ", 1)[0] == PRODUCT
    )


def invalid(param):
    problem = Invalid(
        "Request does not match the tested Codex text-only profile: " + param + ".",
        "unsupported_codex_text_profile",
        400,
    )
    problem.param = param
    raise problem


def validate_profile(body):
    if not isinstance(body, dict) or set(body) != FIELDS:
        invalid("request")
    checks = (
        ("model", "dot-window"),
        ("tool_choice", "auto"),
        ("include", ["reasoning.encrypted_content"]),
        ("reasoning", {"summary": "auto"}),
    )
    for k, v in checks:
        if body[k] != v:
            invalid(k)
    for k, v in (("store", False), ("stream", True), ("parallel_tool_calls", True)):
        if body[k] is not v:
            invalid(k)
    if not isinstance(body["input"], list) or not body["input"]:
        invalid("input")
    if (
        not isinstance(body["prompt_cache_key"], str)
        or not 0 < len(body["prompt_cache_key"]) <= 256
    ):
        invalid("prompt_cache_key")
    meta = body["client_metadata"]
    if (
        not isinstance(meta, dict)
        or meta.keys() != META
        or not all(isinstance(meta[k], str) and len(meta[k]) <= 2048 for k in meta)
        or not all(
            re.fullmatch(r"[A-Za-z0-9_-]{1,128}", meta[k])
            for k in ("session_id", "turn_id")
        )
    ):
        invalid("client_metadata")
    decls = body["tools"]
    if not isinstance(decls, list) or len(decls) != 8:
        invalid("tools")
    wire = json.dumps(
        decls, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    if hashlib.sha256(wire).hexdigest() != DECLARATIONS_SHA256:
        invalid("tools")
    # Exact full declaration fingerprint is deliberate. A changed/new plugin, CLI, or
    # required-tool profile must fail, never silently shift from functions to a text answer.
    return meta


def prepare_functions(body, allowed, scope, *, call_id=None):
    """Expose only explicitly authorized ordinary functions from the pinned CLI."""
    from .bridge import prepare

    meta = validate_profile(body)
    specs = [
        t for t in body["tools"] if t["type"] == "function" and t["name"] in allowed
    ]
    if not specs:
        invalid("tools")
    filtered = {
        k: body[k]
        for k in ("input", "model", "stream", "tool_choice", "parallel_tool_calls")
    }
    filtered["tools"] = specs
    call = prepare(filtered, "responses", allowed, scope, call_id=call_id)
    # The CLI reuses turn_id for all HTTP requests in the tool loop.
    key = [meta["session_id"], meta["turn_id"], body["input"]]
    call.native_codex_key = (
        "codex-fn-" + hashlib.sha256(compact(key).encode()).hexdigest()
    )
    return call


def prepare_text(body):
    meta = validate_profile(body)
    req = parse_codex(body, text_limit=ADVANCED_TEXT_MAX)
    req.advanced = True
    req.review = (
        "Codex text-only compatibility: no model tools, search, tool results or encrypted reasoning.\n"
        + req.review
    )
    req.codex_info.update(tools=[], tool_choice="none", parallel_tool_calls=False)
    if len(compact(req.text).encode("utf8")) > ADVANCED_WIRE_MAX:
        raise Invalid(
            "Serialized Codex request exceeds the supported wire limit.",
            "context_length_exceeded",
            413,
        )
    call = Call(req.text, request=req)
    # Stable client session+turn identifies a retry even if the HTTP request ID changes.
    call.native_codex_key = (
        "codex-text-"
        + hashlib.sha256(
            compact([meta["session_id"], meta["turn_id"]]).encode()
        ).hexdigest()
    )
    return call
