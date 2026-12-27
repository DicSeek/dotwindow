"""Top-level native contract: never silently accept a model control unavailable on a Dot lane."""

from __future__ import annotations

import math
from dataclasses import dataclass

from .. import children
from ..responses_protocol import Invalid

RESPONSES = frozenset(
    [
        "model",
        "input",
        "instructions",
        "previous_response_id",
        "conversation",
        "store",
        "metadata",
        "stream",
        "stream_options",
        "background",
        "background_options",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "max_tool_calls",
        "text",
        "include",
        "reasoning",
        "temperature",
        "top_p",
        "top_logprobs",
        "max_output_tokens",
        "truncation",
        "context_management",
        "prompt",
        "prompt_cache_key",
        "prompt_cache_options",
        "prompt_cache_retention",
        "service_tier",
        "storage_routing",
        "safety_identifier",
        "user",
        "access_programs",
        "moderation",
        "image",
    ]
)
CHAT = frozenset(
    [
        "model",
        "messages",
        "n",
        "stream",
        "stream_options",
        "store",
        "metadata",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "functions",
        "function_call",
        "response_format",
        "reasoning_effort",
        "verbosity",
        "max_completion_tokens",
        "max_tokens",
        "temperature",
        "top_p",
        "frequency_penalty",
        "presence_penalty",
        "logit_bias",
        "seed",
        "logprobs",
        "top_logprobs",
        "stop",
        "modalities",
        "audio",
        "prediction",
        "web_search_options",
        "prompt_cache_key",
        "prompt_cache_options",
        "prompt_cache_retention",
        "service_tier",
        "moderation",
        "safety_identifier",
        "user",
    ]
)
# Lifecycle and metadata are consumed in the authenticated HTTP layer before this check.
RESPONSES_LOCAL = frozenset(
    [
        "model",
        "input",
        "instructions",
        "stream",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "text",
        "include",
        "truncation",
    ]
)
CHAT_LOCAL = frozenset(
    [
        "model",
        "messages",
        "n",
        "stream",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "functions",
        "function_call",
        "response_format",
    ]
)


_VERBOSITIES = frozenset({"low", "medium", "high"})
_SERVICE_TIERS = frozenset({"default", "auto"})
_CACHE_RETENTIONS = frozenset({"in_memory", "24h"})
_TRUNCATIONS = frozenset({"auto", "disabled"})
_SAMPLING_RANGES = {
    "temperature": (0.0, 2.0),
    "top_p": (0.0, 1.0),
    "frequency_penalty": (-2.0, 2.0),
    "presence_penalty": (-2.0, 2.0),
}
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
_INT32_MAX = 2**31 - 1
_MAX_STOP_SEQUENCES = 4
_MAX_STOP_CHARS = 256
_MAX_STOP_BYTES = 1024
_MAX_TRACKING_ID_CHARS = 256
_MAX_TRACKING_ID_BYTES = 1024


@dataclass(frozen=True)
class NativeControls:
    ignored_parameters: tuple[str, ...] = ()
    stop: tuple[str, ...] = ()
    verbosity: str | None = None
    reasoning_effort: str | None = None
    user: str | None = None
    safety_identifier: str | None = None
    include_usage: bool = False
    max_tokens_hint: int | None = None


def unsupported(field, reason):
    exc = Invalid(reason, "unsupported_parameter")
    exc.param = field
    raise exc


def _invalid_param(field, reason, code="invalid_value"):
    exc = Invalid(reason, code, 400)
    exc.param = field
    raise exc


def _utf8_len(value: str, field: str, reason: str, *, code: str = "invalid_value") -> int:
    try:
        return len(value.encode("utf-8"))
    except UnicodeError:
        _invalid_param(field, reason, code=code)


def _is_child_model(model) -> bool:
    return isinstance(model, str) and model in children.MODELS and model != children.AUTO


def parse_native_controls(
    body,
    chat,
    *,
    compat_hints=False,
    allow_child_models=False,
    estimate_usage=False,
) -> tuple[dict, NativeControls]:
    if not isinstance(body, dict):
        raise Invalid("Expected a JSON object.", "invalid_body")
    spec = CHAT if chat else RESPONSES
    locally_supported = CHAT_LOCAL if chat else RESPONSES_LOCAL
    body = dict(body)

    for field in body:
        if not isinstance(field, str):
            unsupported("(invalid field name)", "Unknown field on this native API route.")
        name = field if len(field) <= 128 else "(field name too long)"
        if field not in spec:
            unsupported(name, "Unknown field on this native API route.")

    if (
        chat
        and compat_hints
        and body.get("max_tokens") is not None
        and body.get("max_completion_tokens") is not None
    ):
        _invalid_param(
            "max_tokens",
            "Do not supply both max_tokens and max_completion_tokens.",
        )

    model = body.get("model")
    child_model_allowed = bool(allow_child_models) and _is_child_model(model)

    ignored: set[str] = set()
    stop: tuple[str, ...] = ()
    verbosity: str | None = None
    reasoning_effort: str | None = None
    user: str | None = None
    safety_identifier: str | None = None
    include_usage = False
    max_tokens_hint: int | None = None

    for field, value in list(body.items()):
        name = field if len(field) <= 128 else "(field name too long)"
        if field == "prompt_cache_key":
            # A client affinity hint only. Never forward it to Dot or use it as identity.
            if value is not None and (
                not isinstance(value, str)
                or not 1 <= _utf8_len(
                    value, name, "Expected a short prompt cache key.", code="unsupported_parameter"
                ) <= 256
            ):
                unsupported(name, "Expected a short prompt cache key.")
            body.pop(field)
            continue

        if field == "stream_options":
            if body.get("stream") is not True:
                unsupported(name, "stream_options requires stream:true.")
            if value in ({}, None):
                body.pop(field)
                continue
            if chat and isinstance(value, dict) and set(value) == {"include_usage"}:
                inc = value["include_usage"]
                if inc is False:
                    body.pop(field)
                    continue
                if inc is True and estimate_usage:
                    include_usage = True
                    body.pop(field)
                    continue
                unsupported(
                    "stream_options.include_usage",
                    "The Dot lane cannot report token usage."
                    if not estimate_usage or inc is True
                    else "stream_options.include_usage must be a boolean.",
                )
            unsupported(
                name, "These streaming options require unavailable upstream capability."
            )

        if not chat and field == "reasoning" and child_model_allowed:
            body.pop(field)
            if value is None or value == {}:
                continue
            if not isinstance(value, dict):
                _invalid_param("reasoning", "Expected a reasoning object.")
            if value.keys() - {"effort", "summary"}:
                unsupported("reasoning", "Unsupported reasoning option for this Dot model.")
            if value.get("summary") is not None:
                unsupported(
                    "reasoning.summary",
                    "The Dot route cannot return reasoning summaries.",
                )
            effort = value.get("effort")
            if effort is not None:
                valid_efforts = children.choices(model)
                if not isinstance(effort, str) or effort not in valid_efforts:
                    _invalid_param(
                        "reasoning.effort",
                        f"Unsupported reasoning effort for {model}; choose one of: {', '.join(valid_efforts)}.",
                    )
                reasoning_effort = effort
            continue

        if chat and field == "reasoning_effort" and child_model_allowed:
            body.pop(field)
            if value is None:
                continue
            valid_efforts = children.choices(model)
            if not isinstance(value, str) or value not in valid_efforts:
                _invalid_param(
                    "reasoning_effort",
                    f"Unsupported reasoning_effort for {model}; choose one of: {', '.join(valid_efforts)}.",
                )
            reasoning_effort = value
            continue

        if compat_hints:
            if field in _SAMPLING_RANGES:
                body.pop(field)
                if value is None:
                    continue
                lo, hi = _SAMPLING_RANGES[field]
                if (
                    type(value) not in (int, float)
                    or not math.isfinite(value)
                    or not lo <= value <= hi
                ):
                    _invalid_param(
                        field,
                        f"{field} must be a finite number between {lo:g} and {hi:g}.",
                    )
                ignored.add(field)
                continue

            if field == "seed":
                body.pop(field)
                if value is None:
                    continue
                if type(value) is not int or not _INT64_MIN <= value <= _INT64_MAX:
                    _invalid_param(field, "seed must be a signed 64-bit integer.")
                ignored.add(field)
                continue

            if field in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
                body.pop(field)
                if value is None:
                    continue
                if type(value) is not int or not 1 <= value <= _INT32_MAX:
                    _invalid_param(field, f"{field} must be a positive integer.")
                max_tokens_hint = value
                ignored.add(field)
                continue

            if field == "prompt_cache_retention":
                body.pop(field)
                if value is None:
                    continue
                if not isinstance(value, str) or value not in _CACHE_RETENTIONS:
                    _invalid_param(
                        field, "prompt_cache_retention must be 'in_memory' or '24h'."
                    )
                ignored.add(field)
                continue

            if field == "service_tier":
                body.pop(field)
                if value is None:
                    continue
                if not isinstance(value, str) or value not in _SERVICE_TIERS:
                    unsupported(
                        field, "Only 'default' or 'auto' service_tier is accepted."
                    )
                ignored.add(field)
                continue

            if not chat and field == "truncation":
                if value is None:
                    body.pop(field)
                    continue
                if not isinstance(value, str) or value not in _TRUNCATIONS:
                    _invalid_param(field, "truncation must be 'auto' or 'disabled'.")
                if value == "auto":
                    body.pop(field)
                    ignored.add(field)
                continue

            if chat and field == "stop":
                body.pop(field)
                if value is None:
                    continue
                if isinstance(value, str):
                    items = [value]
                elif isinstance(value, list) and 1 <= len(value) <= _MAX_STOP_SEQUENCES:
                    items = value
                else:
                    _invalid_param(
                        field,
                        "stop must be a non-empty string or a list of 1 to 4 non-empty strings.",
                    )
                parsed_stop = []
                for item in items:
                    if (
                        not isinstance(item, str)
                        or not item
                        or "\x00" in item
                        or len(item) > _MAX_STOP_CHARS
                        or _utf8_len(
                            item,
                            field,
                            "Each stop sequence must be a non-empty bounded UTF-8 string.",
                        )
                        > _MAX_STOP_BYTES
                    ):
                        _invalid_param(
                            field,
                            "Each stop sequence must be a non-empty bounded UTF-8 string.",
                        )
                    parsed_stop.append(item)
                stop = tuple(parsed_stop)
                continue

            if chat and field == "verbosity":
                body.pop(field)
                if value is None:
                    continue
                if not isinstance(value, str) or value not in _VERBOSITIES:
                    _invalid_param(field, "verbosity must be 'low', 'medium', or 'high'.")
                verbosity = value
                continue

            if not chat and field == "text":
                if value is None:
                    body.pop(field)
                    continue
                if isinstance(value, dict) and "verbosity" in value:
                    v = value["verbosity"]
                    if v is not None:
                        if not isinstance(v, str) or v not in _VERBOSITIES:
                            _invalid_param(
                                "text.verbosity",
                                "text.verbosity must be 'low', 'medium', or 'high'.",
                            )
                        verbosity = v
                    text_copy = {k: val for k, val in value.items() if k != "verbosity"}
                    if text_copy:
                        body[field] = text_copy
                    else:
                        body.pop(field)
                continue

            if field in ("user", "safety_identifier"):
                body.pop(field)
                if value is None:
                    continue
                if (
                    not isinstance(value, str)
                    or not 1 <= len(value) <= _MAX_TRACKING_ID_CHARS
                    or "\x00" in value
                    or "\r" in value
                    or "\n" in value
                    or _utf8_len(
                        value,
                        field,
                        f"{field} must be a non-empty string of at most {_MAX_TRACKING_ID_CHARS} characters.",
                    )
                    > _MAX_TRACKING_ID_BYTES
                ):
                    _invalid_param(
                        field,
                        f"{field} must be a non-empty string of at most {_MAX_TRACKING_ID_CHARS} characters.",
                    )
                if field == "user":
                    user = value
                else:
                    safety_identifier = value
                continue

        if field not in locally_supported:
            unsupported(name, f"The Dot route cannot honor {name}.")

    return body, NativeControls(
        ignored_parameters=tuple(sorted(ignored)),
        stop=stop,
        verbosity=verbosity,
        reasoning_effort=reasoning_effort,
        user=user,
        safety_identifier=safety_identifier,
        include_usage=include_usage,
        max_tokens_hint=max_tokens_hint,
    )


def native_fields(body, chat):
    cleaned, _ = parse_native_controls(body, chat)
    return cleaned


def harness_text(body):
    """Explicit stateless text compatibility. Never grant execution or accept tool replay."""
    if not (body.get("store") is False and body.get("stream") is True
            and (isinstance(body.get("prompt_cache_key"), str) or "client_metadata" in body)):
        return body
    if body.get("tool_choice", "auto") not in ("auto", "none"):
        unsupported("tool_choice", "Harness chat cannot perform required calls.")
    tools = body.get("tools", [])
    if not isinstance(tools, list) or len(tools)>256 or any(
        not isinstance(t,dict) or t.get("type") not in ("function","namespace","custom","tool_search")
        for t in tools
    ):
        unsupported("tools", "Harness chat accepts optional client declarations only.")
    rows = body.get("input")
    if "client_metadata" in body and isinstance(rows,list):
        rows = [row for row in rows if not (
            isinstance(row,dict) and row.get("type")=="additional_tools"
            and not row.keys()-{"type","id","role","tools"} and isinstance(row.get("tools"),list))]
        body = dict(body,input=rows)
        opts = body.get("reasoning")
        if isinstance(opts,dict) and opts.get("context") in ("all_turns","last_turn"):
            body["reasoning"]={k:v for k,v in opts.items() if k!="context"}
    if isinstance(rows, list) and any(not isinstance(row,dict) or row.get("type","message")!="message" for row in rows):
        unsupported("input", "Start a fresh Harness chat without prior tool or reasoning results.")
    out = dict(body)
    if "client_metadata" in out:
        metadata = out.pop("client_metadata")
        if not isinstance(metadata, dict) or len(metadata)>64 or any(
            not isinstance(v,str) or len(v)>65536 for v in metadata.values()
        ):
            unsupported("client_metadata", "Expected bounded Codex client metadata.")
    out.pop("tools", None)
    out["tool_choice"] = "none"
    # This opt-in adapter has no upstream generation controls. The HTTP
    # response and the approval preview identify all unimplemented hints.
    if "max_output_tokens" in out:
        limit = out.pop("max_output_tokens")
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 2**31-1):
            unsupported("max_output_tokens", "Expected a positive integer.")
    for field, maximum in (("temperature", 2), ("top_p", 1)):
        value = out.pop(field, None)
        if value is not None and (type(value) not in (int, float) or not 0 <= value <= maximum):
            unsupported(field, "Invalid sampling value.")
    reasoning = out.pop("reasoning", None)
    if reasoning is not None and (
        not isinstance(reasoning, dict)
        or reasoning.keys() - {"effort", "summary"}
        or reasoning.get("effort") not in (None, "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
        or reasoning.get("summary") not in (None, "auto", "concise", "detailed")
    ):
        unsupported("reasoning", "Invalid reasoning options.")
    if out.get("include") == ["reasoning.encrypted_content"]:
        out.pop("include")
    if out.get("prompt_cache_retention") in (None, "in_memory", "24h"):
        out.pop("prompt_cache_retention", None)
    if out.get("service_tier") in (None, "default", "auto"):
        out.pop("service_tier", None)
    return out
