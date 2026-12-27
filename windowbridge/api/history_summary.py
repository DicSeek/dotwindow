"""Honest local history summary adapter for long Dot sessions (M3).

This module produces an explicit, inspectable plaintext adapter summary. It NEVER
emits an official Responses `compaction` item or `reasoning.encrypted_content`.
Summarization refuses if unresolved tool calls, side effects, or user questions exist.
"""

from __future__ import annotations

from dataclasses import dataclass
import json

from ..responses_protocol import Invalid, compact

SUMMARY_KIND = "dotwindow.local_summary.v1"
FORBIDDEN_OFFICIAL_TYPES = frozenset({"compaction", "reasoning"})


class SummaryError(Invalid):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message, code, status)


@dataclass(frozen=True)
class LocalSummary:
    kind: str
    official_compaction: bool
    source_history_digest: str
    covered_count: int
    preserved_tail_count: int
    pending_actions: tuple[str, ...]
    constraints: tuple[str, ...]
    facts: tuple[str, ...]
    latest_user_instruction: str
    preserved_tail: tuple[dict, ...]
    text: str

    def to_adapter_message(self) -> dict:
        if self.official_compaction or self.kind in FORBIDDEN_OFFICIAL_TYPES:
            raise SummaryError(
                "official_compaction_unsupported",
                "Local summaries must never be emitted as official compaction items.",
                400,
            )
        return {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": self.text}],
        }


def _extract_text(item: dict) -> str:
    kind = item.get("type")
    if kind == "instructions":
        return str(item.get("text", ""))
    if kind == "message":
        content = item.get("content", [])
        if isinstance(content, str):
            return content
        parts = []
        for part in content:
            if isinstance(part, dict):
                if "text" in part:
                    parts.append(str(part["text"]))
                elif "refusal" in part:
                    parts.append("[refusal] " + str(part["refusal"]))
                elif part.get("type") == "image":
                    parts.append(f"[image#{part.get('attachment')} sha256={part.get('sha256', '')[:12]}]")
        return "\n".join(p for p in parts if p)
    if kind in ("function_call", "custom_tool_call"):
        ns = item.get("namespace")
        name = f"{ns}.{item['name']}" if ns else item["name"]
        payload = item.get("arguments") if kind == "function_call" else item.get("input", "")
        return f"CALL {item['call_id']} {name}: {str(payload)[:240]}"
    if kind in ("function_call_output", "custom_tool_call_output"):
        out = item.get("output", "")
        if isinstance(out, list):
            out = "\n".join(
                str(p.get("text", "")) for p in out if isinstance(p, dict)
            )
        status = item.get("status")
        prefix = f"RESULT {item['call_id']}" + (f" ({status})" if status else "")
        return f"{prefix}: {str(out)[:480]}"
    return ""


def _safe_split_index(items: tuple[dict, ...], keep_tail: int) -> int:
    split = len(items) - keep_tail
    if split <= 0:
        return 0
    # Never separate a published tool call from its matching output across the boundary.
    while split > 0:
        tail_outputs = {
            item["call_id"]
            for item in items[split:]
            if item.get("type") in ("function_call_output", "custom_tool_call_output")
        }
        covered_calls = {
            item["call_id"]
            for item in items[:split]
            if item.get("type") in ("function_call", "custom_tool_call")
        }
        if tail_outputs & covered_calls:
            split -= 1
            continue
        break
    return split


def summarize_history(
    history,
    *,
    keep_tail: int = 4,
    pending_call_ids=(),
    unresolved_writes: bool = False,
    pending_user_questions: bool = False,
    official_format: bool = False,
    max_summary_bytes: int = 24_576,
) -> LocalSummary:
    """Create a bounded, honest local history summary after strict safety checks."""
    if official_format:
        raise SummaryError(
            "official_compaction_unsupported",
            "Dot does not provide verifiable official compaction or encrypted reasoning state.",
            400,
        )
    if pending_call_ids:
        raise SummaryError(
            "pending_tool_calls",
            "Cannot summarize while published tool calls are still unresolved.",
            409,
        )
    if unresolved_writes:
        raise SummaryError(
            "unresolved_side_effects",
            "Cannot summarize while workspace side effects remain unverified.",
            409,
        )
    if pending_user_questions:
        raise SummaryError(
            "pending_user_question",
            "Cannot summarize while an interactive user question is still awaiting an answer.",
            409,
        )
    if type(keep_tail) is not int or keep_tail < 1:
        raise SummaryError("invalid_summary_window", "keep_tail must be a positive integer.", 400)

    items = tuple(history.items)
    # Double-check item-level call/output pairing before compacting anything.
    call_ids = [
        item["call_id"]
        for item in items
        if item.get("type") in ("function_call", "custom_tool_call")
    ]
    output_ids = {
        item["call_id"]
        for item in items
        if item.get("type") in ("function_call_output", "custom_tool_call_output")
    }
    unresolved = tuple(cid for cid in call_ids if cid not in output_ids)
    if unresolved:
        raise SummaryError(
            "pending_tool_calls",
            "Cannot summarize history with unmatched tool calls.",
            409,
        )

    split = _safe_split_index(items, keep_tail)
    if split <= 0:
        raise SummaryError(
            "history_too_short",
            "Not enough completed history items to summarize safely.",
            400,
        )

    covered = items[:split]
    tail = items[split:]
    constraints = []
    facts = []
    latest_user = ""
    for item in items:
        if item.get("type") == "message" and item.get("role") == "user":
            text = _extract_text(item).strip()
            if text and text != "[Local client environment withheld; use project-relative paths only.]":
                latest_user = text

    for idx, item in enumerate(covered):
        kind = item.get("type")
        role = item.get("role")
        text = _extract_text(item).strip()
        if not text:
            continue
        if kind == "instructions" or (kind == "message" and role in ("system", "developer")):
            constraints.append(f"[{idx}:{role or kind}] {text}")
        elif kind == "message" and role == "user":
            if text != "[Local client environment withheld; use project-relative paths only.]":
                facts.append(f"[{idx}:user] {text}")
        elif kind == "message" and role == "assistant":
            facts.append(f"[{idx}:assistant] {text}")
        elif kind in ("function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output"):
            facts.append(f"[{idx}:{kind}] {text}")

    envelope = {
        "kind": SUMMARY_KIND,
        "official_compaction": False,
        "source_history_digest": history.digest,
        "covered_range": [0, split],
        "preserved_tail_count": len(tail),
        "pending_actions": [],
        "constraints": constraints,
        "facts": facts,
        "latest_user_instruction": latest_user,
    }
    summary_text = (
        "[DotWindow Local History Summary — adapter-generated plaintext summary, "
        "NOT official OpenAI compaction or encrypted reasoning]\n"
        + compact(envelope)
    )
    if len(summary_text.encode("utf-8")) > max_summary_bytes:
        raise SummaryError(
            "summary_budget_exceeded",
            "Local history summary exceeds configured byte budget; refusing silent truncation.",
            413,
        )
    return LocalSummary(
        kind=SUMMARY_KIND,
        official_compaction=False,
        source_history_digest=history.digest,
        covered_count=split,
        preserved_tail_count=len(tail),
        pending_actions=(),
        constraints=tuple(constraints),
        facts=tuple(facts),
        latest_user_instruction=latest_user,
        preserved_tail=tail,
        text=summary_text,
    )
