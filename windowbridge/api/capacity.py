"""Negotiated per-lane transport capacities across send, pickup/Dot turn, and receipt read.

Never collapse transport send size, Dot single-message budget, and local receipt
read limits into one constant. Unsupported capacities fail closed with explicit codes.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..responses_protocol import (
    ADVANCED_TEXT_MAX,
    ADVANCED_WIRE_MAX,
    LEGACY_TEXT_MAX,
    compact,
)

LEGACY_REPLY_BYTES = 12_000
MAX_REPLY_PART_BYTES = 16_384
MAX_REPLY_PARTS_COUNT = 32
MAX_REPLY_PARTS_TOTAL = 262_144
# Local /channels HTTP read ceiling. Accommodates a worst-case JSON-escaped 16 KiB
# reply fragment (~99 KiB) or a negotiated 256 KiB payload with framing headroom.
MAX_CHANNEL_READ_BYTES = 327_680


class CapacityError(ValueError):
    def __init__(self, code: str, message: str, *, status: int = 413):
        super().__init__(message)
        self.code = code
        self.status = status


def parse_dot_message_budget(env) -> int | None:
    raw = (env or {}).get("DOTWINDOW_API_DOT_MESSAGE_MAX", "").strip()
    if not raw:
        return None
    try:
        value = int(raw, 10)
    except ValueError as exc:
        raise ValueError("DOTWINDOW_API_DOT_MESSAGE_MAX must be an integer byte limit.") from exc
    if not LEGACY_TEXT_MAX <= value <= ADVANCED_TEXT_MAX:
        raise ValueError(
            f"DOTWINDOW_API_DOT_MESSAGE_MAX must be between {LEGACY_TEXT_MAX} and {ADVANCED_TEXT_MAX}."
        )
    return value


@dataclass(frozen=True)
class LaneCapacity:
    advanced_text: bool
    send_text_max: int
    send_envelope_max: int
    dot_message_max: int
    images: bool
    reply_parts: bool
    reply_single_max: int
    reply_part_max: int
    reply_max: int

    @classmethod
    def from_state(cls, state, *, reply_parts: bool = False, dot_message_max: int | None = None):
        s = state if isinstance(state, dict) else {}
        advanced = s.get("apiTextVersion") == 1
        if advanced:
            raw_text = s.get("apiTextMaxBytes", 0)
            raw_env = s.get("apiEnvelopeMaxBytes", ADVANCED_WIRE_MAX)
            negotiated_text = min(
                ADVANCED_TEXT_MAX,
                raw_text if type(raw_text) is int and raw_text > 0 else 0,
            )
            send_text = max(LEGACY_TEXT_MAX, negotiated_text)
            send_envelope = min(
                ADVANCED_WIRE_MAX,
                raw_env if type(raw_env) is int and raw_env > 0 else ADVANCED_WIRE_MAX,
            )
        else:
            send_text = LEGACY_TEXT_MAX
            send_envelope = ADVANCED_WIRE_MAX

        if dot_message_max is not None:
            if type(dot_message_max) is not int or dot_message_max < LEGACY_TEXT_MAX:
                raise ValueError("Invalid Dot single-message byte budget.")
            effective_dot = min(send_text, dot_message_max)
        else:
            effective_dot = send_text

        parts_ok = bool(reply_parts and advanced and s.get("replyPartsVersion") == 1)
        if parts_ok:
            raw_part = s.get("maxPartBytes", MAX_REPLY_PART_BYTES)
            raw_total = s.get("maxReplyBytes", MAX_REPLY_PARTS_TOTAL)
            part_max = min(
                MAX_REPLY_PART_BYTES,
                raw_part if type(raw_part) is int and raw_part > 0 else MAX_REPLY_PART_BYTES,
            )
            total_max = min(
                MAX_REPLY_PARTS_TOTAL,
                raw_total if type(raw_total) is int and raw_total > 0 else MAX_REPLY_PARTS_TOTAL,
            )
        else:
            part_max = LEGACY_REPLY_BYTES
            total_max = LEGACY_REPLY_BYTES

        return cls(
            advanced_text=advanced,
            send_text_max=send_text,
            send_envelope_max=send_envelope,
            dot_message_max=effective_dot,
            images=s.get("imageVersion") == 1,
            reply_parts=parts_ok,
            reply_single_max=LEGACY_REPLY_BYTES,
            reply_part_max=part_max,
            reply_max=total_max,
        )

    def check_outbound(self, text: str, photos=()):
        if photos and not self.images:
            raise CapacityError(
                "unsupported_capacity",
                "The pinned lane does not support image attachments.",
            )
        encoded = len(text.encode("utf-8"))
        if encoded > self.send_text_max:
            raise CapacityError(
                "lane_send_limit_exceeded",
                f"Message ({encoded} bytes) exceeds pinned lane send capacity ({self.send_text_max} bytes).",
            )
        if encoded > self.dot_message_max:
            raise CapacityError(
                "dot_message_budget_exceeded",
                f"Message ({encoded} bytes) exceeds configured Dot single-turn budget ({self.dot_message_max} bytes).",
            )
        envelope = (
            {
                "text": text,
                **({"images": list(photos)} if photos else {}),
                **({"replyPartsVersion": 1} if self.reply_parts else {}),
            }
            if photos or self.reply_parts
            else text
        )
        wire_bytes = len(compact(envelope).encode("utf-8"))
        if wire_bytes > self.send_envelope_max:
            raise CapacityError(
                "lane_envelope_limit_exceeded",
                f"Serialized envelope ({wire_bytes} bytes) exceeds pinned lane envelope limit ({self.send_envelope_max} bytes).",
            )
        return encoded, wire_bytes

    def reply_instruction(self, *, progressive: bool = False) -> str:
        if not self.reply_parts:
            return ""
        if progressive:
            return (
                f"若为普通纯文本答复，可按段落完成进度从 0 开始连续调用 bridge_reply_part 逐段提交"
                f"（每片不超过 {self.reply_part_max} 字节、总计不超过 {self.reply_max} 字节，末片 final=true）；"
                "若回复包含工具调用提案或 JSON / Schema 结构化输出，必须保持完整合法结构，不可输出残缺 JSON。"
                "分片仅用于分段回传，不表示上游逐 token 流式生成。"
            )
        return (
            f"若最终回执超过 {self.reply_single_max} 字节且不超过 {self.reply_max} 字节，"
            f"请按 0 开始连续调用 bridge_reply_part 分片提交（每片不超过 {self.reply_part_max} 字节，末片 final=true）；"
            "分片仅解决完整回传容量，不表示流式生成。"
        )


def capability_snapshot(
    state,
    *,
    reply_parts: bool = False,
    progressive_parts: bool = False,
    dot_message_max: int | None = None,
    transport: str = "child",
) -> dict:
    """Explicit, machine-readable adapter capability report with honest U boundaries.

    Worker reply fragmentation solves transport capacity and optional coarse
    progressive fragment delivery for eligible plain-text turns, and NEVER upgrades
    delivery into upstream token-by-token model streaming.
    """
    cap = LaneCapacity.from_state(
        state, reply_parts=reply_parts, dot_message_max=dot_message_max
    )
    progressive_enabled = bool(cap.reply_parts and progressive_parts)
    return {
        "backend": "dot",
        "paid_official_route": False,
        "transport": transport,
        "streaming_mode": "progressive_parts" if progressive_enabled else "buffered",
        "upstream_token_streaming": "unavailable",
        "reply_parts_is_streaming": False,
        "exact_usage": "unavailable",
        "official_compaction": "unavailable",
        "encrypted_reasoning": "unavailable",
        "local_history_summary": "available_adapter_only",
        "websocket_wire": "not_requested_by_pinned_client",
        "lane_capacity": {
            "advanced_text": cap.advanced_text,
            "send_text_max": cap.send_text_max,
            "send_envelope_max": cap.send_envelope_max,
            "dot_message_max": cap.dot_message_max,
            "images": cap.images,
            "reply_parts": cap.reply_parts,
            "reply_single_max": cap.reply_single_max,
            "reply_part_max": cap.reply_part_max,
            "reply_max": cap.reply_max,
            "channel_read_max": MAX_CHANNEL_READ_BYTES,
        },
    }
