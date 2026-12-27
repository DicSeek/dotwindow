"""Native text streaming. SSE and WebSocket use identical Responses events."""

from __future__ import annotations

import json
import queue
from copy import deepcopy

from ..responses_protocol import MODEL, response
from .http_request import json_error
from .response_events import response_frames


def progressive_eligible(call):
    """Only direct plain text can be exposed before the whole reply is checked."""
    if (
        call is None
        or getattr(call, "agent_turn", None) is not None
        or getattr(call, "astra_child", None)
        or getattr(call, "project_route", None) is not None
        or getattr(call, "native_background", False)
    ):
        return False
    if getattr(getattr(call, "native_controls", None), "stop", ()):
        return False
    request = getattr(call, "request", None)
    return getattr(request, "stream", True) is True and not any(
        getattr(request, field, None)
        for field in ("native_tools", "tool", "advanced_tools", "output_schema", "json_object")
    )


def failed_response(call, status, result):
    err = result.get("error") if isinstance(result, dict) else None
    err = err if isinstance(err, dict) else {}
    return response(
        call,
        "failed",
        failure={
            "code": "invalid_prompt" if 400 <= status < 500 else "server_error",
            "message": f"{err.get('code', 'error')}: {err.get('message', 'Request failed.')}",
        },
    )


def _text_item(result):
    items = result.get("output") if isinstance(result, dict) else None
    if not isinstance(items, list) or len(items) != 1:
        return None
    item = items[0]
    if not isinstance(item, dict) or item.get("type") != "message" or not item.get("id"):
        return None
    content = item.get("content")
    if not isinstance(content, list) or len(content) != 1:
        return None
    part = content[0]
    if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str):
        return item
    return None


def progressive(waiter, wire, deltas, emit, *, heartbeat=None):
    """Send direct-lane fragments once, validating the final text against the prefix."""
    call = waiter.call
    emitted = []
    responses = wire == "responses"
    item_id = "msg_" + call.id
    if responses:
        initial = response(call, "in_progress")
        ctx = getattr(call, "native_ctx", None)
        if ctx is not None:
            initial.update(store=bool(ctx.store), metadata=dict(ctx.meta))
        emit("response.created", {"response": initial})
        emit("response.in_progress", {"response": deepcopy(initial)})
        emit(
            "response.output_item.added",
            {
                "output_index": 0,
                "item": {
                    "id": item_id,
                    "type": "message",
                    "status": "in_progress",
                    "role": "assistant",
                    "content": [],
                },
            },
        )
        emit(
            "response.content_part.added",
            {
                "output_index": 0,
                "item_id": item_id,
                "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": [], "logprobs": []},
            },
        )
    else:
        envelope = {
            "id": "chatcmpl-" + call.id,
            "object": "chat.completion.chunk",
            "created": call.created_at,
            "model": (getattr(call, "astra_child", None) or {}).get("model", MODEL),
        }
        include_usage = bool(getattr(call, "_include_usage", False))

        def chat(delta, finish=None):
            emit(
                None,
                {
                    **envelope,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    **({"usage": None} if include_usage else {}),
                },
            )

        chat({"role": "assistant"})

    def send_delta(chunk):
        emitted.append(chunk)
        if responses:
            emit(
                "response.output_text.delta",
                {
                    "output_index": 0,
                    "item_id": item_id,
                    "content_index": 0,
                    "delta": chunk,
                    "logprobs": [],
                },
            )
        else:
            chat({"content": chunk})

    def fail(status, result):
        if responses:
            emit("response.failed", {"response": failed_response(call, status, result)})
        else:
            emit(None, result)

    outcome = waiter.wait(deltas=deltas, emit=send_delta, heartbeat=heartbeat)
    if outcome is None:
        return False
    status, result = outcome
    if status != 200:
        fail(status, result)
        return False
    if isinstance(result, dict) and result.get("status") == "cancelled":
        emit(
            "error" if responses else None,
            {
                "code": "response_cancelled",
                "message": "Response cancelled.",
                "param": None,
            },
        )
        return False
    final_item = _text_item(result)
    if final_item is None:
        fail(502, json_error("invalid_backend_reply", "Unexpected output item for progressive stream."))
        return False
    final_part = final_item["content"][0]
    full_text = final_part["text"]
    prefix = "".join(emitted)
    if not full_text.startswith(prefix):
        fail(502, json_error("invalid_backend_reply", "Streamed partial text did not match final reply."))
        return False
    # The final future and the last queued fragment may become ready together.
    offset = len(prefix)
    while True:
        try:
            chunk = deltas.get_nowait()
        except queue.Empty:
            break
        if isinstance(chunk, str) and chunk and full_text.startswith(chunk, offset):
            send_delta(chunk)
            offset += len(chunk)
    if offset < len(full_text) or (responses and not emitted):
        send_delta(full_text[offset:])
    if responses:
        pos = {"output_index": 0, "item_id": final_item["id"], "content_index": 0}
        emit(
            "response.output_text.done",
            {**pos, "text": full_text, "logprobs": final_part.get("logprobs", [])},
        )
        emit("response.content_part.done", {**pos, "part": final_part})
        emit("response.output_item.done", {"output_index": 0, "item": final_item})
        emit("response.completed", {"response": result})
    else:
        chat({}, "stop")
        usage = getattr(call, "_chat_usage", None)
        if include_usage and usage is not None:
            emit(None, {**envelope, "choices": [], "usage": usage})
    return True


class Delivery:
    """Track content only, excluding stream setup, queue notices and heartbeats."""

    def __init__(self, pending, owner, rid):
        self.pending, self.owner, self.rid = pending, owner, rid
        self.first = None

    def frame(self, kind, item):
        if self.first is not None:
            return
        if kind is None:
            payload = any(
                choice.get("delta", {}).get("content") or choice.get("delta", {}).get("tool_calls")
                for choice in item.get("choices", ())
            )
        else:
            payload = kind.endswith(".delta") and item.get("delta")
        if payload:
            self.first = self.pending.scheduler.clock()

    def finish(self):
        self.pending.written(self.owner, self.rid, self.first)


class EventStream:
    """Frame one HTTP server-sent event stream. Background replay has its own journal."""

    def __init__(self, handler, delivery):
        self.handler = handler
        self.delivery = delivery
        self.seq = 0

    def open(self, call=None):
        h = self.handler
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        if getattr(call, "_local_bypass", None):
            h.send_header("X-DotWindow-Local-Bypass", call._local_bypass)
        h.send_header("Connection", "close")
        h.close_connection = True
        h.end_headers()

    def emit(self, kind, item):
        header = ""
        if kind is not None:
            item = {"type": kind, "sequence_number": self.seq, **item}
            header = f"event: {kind}\n"
        self.seq += 1
        data = json.dumps(item, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        self.handler.wfile.write(f"{header}data: {data}\n\n".encode("ascii"))
        self.handler.wfile.flush()
        self.delivery.frame(kind, item)

    def _heartbeat(self, waiter):
        if getattr(waiter.call, "native_lease", None) is not None:
            note = b": waiting for upstream\n\n"
        elif waiter.pending.lanes == ("A",):
            note = b": queued on lane A\n\n"
        else:
            note = b": queued\n\n"
        self.handler.wfile.write(note)
        self.handler.wfile.flush()

    def _done(self):
        self.handler.wfile.write(b"data: [DONE]\n\n")
        self.handler.wfile.flush()

    def frames(self, wire, frames):
        self.open()
        for kind, item in frames:
            self.emit(kind, item)
        if wire == "chat":
            self._done()
        self.delivery.finish()

    def progressive(self, waiter, wire, deltas):
        self.handler._streaming_header = "progressive-parts"
        try:
            self.open(waiter.call)
            ok = progressive(waiter, wire, deltas, self.emit, heartbeat=lambda: self._heartbeat(waiter))
            if ok and wire == "chat":
                self._done()
            if ok:
                self.delivery.finish()
        except OSError:
            waiter.disconnect()

    def agent(self, waiter):
        call = waiter.call
        initial = response(call, "in_progress")
        try:
            self.open(call)
            self.emit("response.created", {"response": initial})
            self.emit("response.in_progress", {"response": initial})
            outcome = waiter.wait(heartbeat=lambda: self._heartbeat(waiter))
            if outcome is None:
                return
            status, result = outcome
            if status == 200:
                frames = getattr(call, "agent_frames", None) or response_frames(result)
            else:
                terminal = response(call, "failed", failure=result["error"])
                frames = response_frames(terminal)
            for kind, item in frames[2:]:
                self.emit(kind, item)
            if status == 200:
                self.delivery.finish()
        except OSError:
            waiter.disconnect()
