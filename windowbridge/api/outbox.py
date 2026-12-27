"""DPAPI-protected, pre-dispatch native requests. No headers or executable objects."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from ..protect import ProtectionError, protect, unprotect
from ..responses_protocol import compact
from .scheduler import ScheduleError

# Bind each blob to its durable identity and to the original admission budget.
_IDENTITY = ("id", "owner", "operation", "digest", "idem", "lanes", "size", "bg", "created", "priority")


def digest(value):
    return hashlib.sha256(compact(value).encode("utf-8")).hexdigest()


def preparation(call):
    """A changed attachment, conversation revision or parser result requires review."""
    ctx = call.native_ctx
    return digest([call.text, call.photos, ctx.parent_route, ctx.revision, ctx.source_refs,
                   getattr(call, "agent_route", None), getattr(call, "astra_child", None)])


@dataclass(frozen=True)
class Outbox:
    body: dict
    policy: str
    pins: dict
    prepared: str
    expires: float

    def seal(self, row):
        envelope = ["dotwindow.queue.v1", [row[key] for key in _IDENTITY], self.expires,
                    self.policy, self.pins, self.prepared, self.body]
        raw = compact(envelope).encode("utf-8")
        if len(raw) > 4 * 1024 * 1024:
            raise ScheduleError("protected_queue_too_large", 413)
        try:
            return self.expires, protect(raw)
        except (ProtectionError, OSError):
            raise ScheduleError("protected_queue_unavailable", 503) from None


@dataclass(frozen=True)
class Restored:
    id: str
    operation: str
    created: float
    size: int
    priority: int
    lanes: str
    data: Outbox

    @property
    def call_id(self):
        return self.id.removeprefix("resp_").removeprefix("chatcmpl-")


def unseal(row, expires, box):
    try:
        version, identity, deadline, policy, pins, prepared, body = json.loads(unprotect(box))
        if (version != "dotwindow.queue.v1" or identity != [row[key] for key in _IDENTITY]
                or deadline != expires or not isinstance(body, dict) or digest(body) != row["digest"]
                or not isinstance(pins, dict) or not set(pins) <= set(row["lanes"])):
            raise ValueError
    except (ValueError, TypeError, OSError, ProtectionError, RecursionError):
        raise ScheduleError("protected_queue_invalid", 503) from None
    if row["lane"]:
        if pins and pins.get(row["lane"]) != row["gen"]:
            raise ScheduleError("queue_binding_changed", 409)
        pins = {row["lane"]: row["gen"]}
    return Restored(row["id"], row["operation"], row["created"], row["size"], row["priority"],
                    row["lanes"], Outbox(body, policy, pins, prepared, expires))
