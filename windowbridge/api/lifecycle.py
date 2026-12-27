"""Shared foreground deadlines, completion and client disconnect handling."""

from __future__ import annotations

import queue
import select
import socket
import time

from .http_request import json_error


def set_deadline(call, native_timeout, queue_timeout):
    call.deadline = time.monotonic() + (native_timeout if queue_timeout is None else queue_timeout)
    if queue_timeout is not None:
        call.native_exec_timeout = native_timeout


def start_execution(call):
    """Called under the runtime lock when a queued call acquires a lane."""
    budget = getattr(call, "native_exec_timeout", None)
    if (
        budget is not None
        and not call.native_background
        and call.live()
        and not call._disconnected
        and not getattr(call, "native_wait_ended", False)
    ):
        call.deadline = time.monotonic() + budget


class ForegroundWait:
    """Wait on the result future, waking promptly for replies and new deadlines.

    The caller owns the transport. Only an HTTP waiter peeks at a socket. A
    WebSocket has its own frame reader and signals close through an Event.
    Background stream subscribers never own a foreground waiter.
    """

    def __init__(self, pending, owner, call, *, connection=None, closed=None, on_timeout=None):
        self.pending, self.owner, self.call = pending, owner, call
        self.connection, self.closed = connection, closed
        self.on_timeout = on_timeout

    def disconnect(self):
        self.pending.end_wait(self.owner, self.call)

    def _peer_closed(self):
        if self.closed is not None and self.closed.is_set():
            return True
        conn = self.connection
        if conn is not None and select.select([conn], [], [], 0)[0]:
            return not conn.recv(1, socket.MSG_PEEK)
        return False

    def wait(self, *, deltas=None, emit=None, heartbeat=None):
        """Return (status, body) for a result or timeout, None on client close."""
        call = self.call
        next_beat = time.monotonic() + 8
        try:
            while not call.reply.done():
                if self._peer_closed():
                    self.disconnect()
                    return None
                now = time.monotonic()
                remaining = call.deadline - now
                if remaining <= 0:
                    if self.pending.end_wait(self.owner, call, timeout=True):
                        if self.on_timeout:
                            self.on_timeout(self.pending, call, call.native_rid)
                        return 504, json_error(
                            "response_timeout", "No result before deadline; do not resend automatically."
                        )
                    if call.reply.done():
                        break
                    if call.deadline > now:
                        continue  # Reserved just in time, with a new execution budget.
                    return None
                if heartbeat is not None and now >= next_beat:
                    heartbeat()
                    next_beat = now + 8
                # Avoid sleeping through a completed reply. Progressive turns
                # wake on the first chunk instead of delaying it by a full tick.
                delay = min(remaining, 0.05)
                if deltas is None:
                    try:
                        return call.reply.result(timeout=delay)
                    except TimeoutError:
                        continue
                try:
                    chunk = deltas.get(timeout=delay)
                except queue.Empty:
                    continue
                if isinstance(chunk, str) and chunk:
                    emit(chunk)
                    next_beat = time.monotonic() + 8
            return call.reply.result()
        except OSError:
            self.disconnect()
            return None
