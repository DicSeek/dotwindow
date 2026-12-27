"""Buffered Responses encoding for the opt-in Codex agent profile.

The caller supplies its *locally validated and issued* output items. This module
is a wire codec, not a tool selector, permission check, ID issuer, or executor.
All final items are checked and snapshotted before exposing *any* frames.
HTTP owns the SSE sequence_number and the socket; it must not add [DONE].
"""

import re
from copy import deepcopy

from ..responses_protocol import ADVANCED_TEXT_MAX, Invalid, loads

_ID = re.compile(r"[A-Za-z0-9_-]{1,192}")
_LABEL = re.compile(r"[A-Za-z0-9_-]{1,128}")
_TERMINAL = {"completed", "incomplete", "failed", "cancelled"}
_TOOL = {"function_call": "arguments", "custom_tool_call": "input"}


def _bad():
    raise Invalid(
        "Invalid buffered agent response; no tool items released.",
        "invalid_backend_reply",
        502,
    )


def _match(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _bytes(value):
    if not isinstance(value, str) or len(value) > ADVANCED_TEXT_MAX:
        _bad()
    try:
        return len(value.encode("utf-8", "strict"))
    except UnicodeEncodeError:
        _bad()


def _valid(obj):
    if not isinstance(obj, dict) or not _match(_ID, obj.get("id")):
        _bad()
    status = obj.get("status")
    items = obj.get("output")
    if (
        not isinstance(status, str)
        or status not in _TERMINAL
        or not isinstance(items, list)
        or len(items) > 64
    ):
        _bad()
    if (
        status == "completed"
        and (obj.get("error") is not None or obj.get("incomplete_details") is not None)
        or status == "failed"
        and not isinstance(obj.get("error"), dict)
    ):
        _bad()
    item_ids, call_ids = set(), set()
    size = 0
    for item in items:
        if (
            not isinstance(item, dict)
            or not _match(_ID, item.get("id"))
            or item["id"] in item_ids
        ):
            _bad()
        item_ids.add(item["id"])
        kind = item.get("type")
        if not isinstance(kind, str):
            _bad()
        if kind in _TOOL:
            # Never send a fragment of a malformed batch or an actionable item in a non-success terminal.
            key = _TOOL[kind]
            allowed = {"type", "id", "call_id", "name", "namespace", "status", key}
            if (
                set(item) - allowed
                or status != "completed"
                or item.get("status") != "completed"
                or not _match(_ID, item.get("call_id"))
                or item["call_id"] in call_ids
                or not _match(_LABEL, item.get("name"))
                or item.get("namespace") is not None
                and not _match(_LABEL, item["namespace"])
            ):
                _bad()
            call_ids.add(item["call_id"])
            raw = item.get(key)
            size += _bytes(raw)
            if size > ADVANCED_TEXT_MAX:
                _bad()
            if key == "arguments":
                try:
                    parsed = loads(raw)
                except (ValueError, TypeError, RecursionError, OverflowError):
                    _bad()
                if not isinstance(parsed, dict):
                    _bad()
        elif kind == "message":
            if (
                item.get("role") != "assistant"
                or not isinstance(item.get("content"), list)
                or len(item["content"]) > 128
                or item.get("status") not in ("completed", "incomplete")
                or status == "completed"
                and item["status"] != "completed"
                or status in ("failed", "cancelled")
            ):
                _bad()
            for part in item["content"]:
                if not isinstance(part, dict) or part.get("type") not in (
                    "refusal",
                    "output_text",
                ):
                    _bad()
                name = "refusal" if part["type"] == "refusal" else "text"
                size += _bytes(part.get(name))
                if size > ADVANCED_TEXT_MAX:
                    _bad()
        else:
            _bad()
    if item_ids & call_ids:
        _bad()


def _completed_frames(obj):
    entries = []
    for index, item in enumerate(obj["output"]):
        ids = {"output_index": index, "item_id": item["id"]}
        added = {**item, "status": "in_progress"}
        kind = item["type"]
        if kind in _TOOL:
            field = _TOOL[kind]
            delta_type = (
                "function_call_arguments"
                if kind == "function_call"
                else "custom_tool_call_input"
            )
            added[field] = ""
            entries.append(
                ("response.output_item.added", {"output_index": index, "item": added})
            )
            entries.append(
                ("response." + delta_type + ".delta", {**ids, "delta": item[field]})
            )
            entries.append(
                ("response." + delta_type + ".done", {**ids, field: item[field]})
            )
        else:
            added["content"] = []
            entries.append(
                ("response.output_item.added", {"output_index": index, "item": added})
            )
            for i, part in enumerate(item["content"]):
                pos = {**ids, "content_index": i}
                ptype = part["type"]
                field = "text" if ptype == "output_text" else "refusal"
                more = (
                    {"logprobs": part.get("logprobs", [])}
                    if ptype == "output_text"
                    else {}
                )
                entries.append(
                    (
                        "response.content_part.added",
                        {
                            **pos,
                            "part": {
                                **part,
                                field: "",
                                **({"logprobs": []} if more else {}),
                            },
                        },
                    )
                )
                entries.append(
                    (
                        "response." + ptype + ".delta",
                        {**pos, "delta": part[field], **more},
                    )
                )
                entries.append(
                    ("response." + ptype + ".done", {**pos, field: part[field], **more})
                )
                entries.append(("response.content_part.done", {**pos, "part": part}))
        entries.append(
            ("response.output_item.done", {"output_index": index, "item": item})
        )
    return entries


def _terminal(obj):
    status = obj["status"]
    if status == "cancelled":
        # No response.cancelled variant in the pinned SDK event union.
        return [
            (
                "error",
                {
                    "code": "response_cancelled",
                    "message": "Response cancelled.",
                    "param": None,
                },
            )
        ]
    entries = _completed_frames(obj) if status in ("completed", "incomplete") else []
    entries.append(("response." + status, {"response": obj}))
    return entries


def final_events(obj):
    """Journal suffix: fully validate then return (event_type, payload) tuples."""
    final = deepcopy(obj)
    _valid(final)
    return tuple(_terminal(final))


def response_frames(obj, *, include_in_progress=True):
    """Complete buffered stream. No token timing is implied by these events."""
    final = deepcopy(obj)
    _valid(final)
    early = dict(
        final,
        status="in_progress",
        output=[],
        completed_at=None,
        usage=None,
        error=None,
        incomplete_details=None,
    )
    prefix = (
        (("response.created", {"response": early}), ("response.in_progress", {"response": deepcopy(early)}))
        if include_in_progress
        else (("response.created", {"response": early}),)
    )
    return (*prefix, *_terminal(final))
