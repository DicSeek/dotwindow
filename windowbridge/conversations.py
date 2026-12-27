"""HTTPS transport for paired Dot conversations."""

import atexit
import http.client
import json
import select
import threading
import time
from uuid import uuid4

from .config import load_site

MAX_CHANNEL_READ_BYTES = 327_680


class Channel:
    """One reusable HTTPS connection per lane. Never replay a write."""

    def __init__(self, lane):
        self.lane = lane
        self.idle = None
        self.last_used = 0
        self.lock = threading.Lock()

    def close(self):
        # Do not wait for in-flight daemon threads at process exit.
        if self.lock.acquire(blocking=False):
            try:
                if self.idle is not None:
                    self.idle.close()
                    self.idle = None
            finally:
                self.lock.release()

    def reusable(self, conn):
        if conn.sock is None or time.monotonic() - self.last_used > 45:
            return False
        # Data on an idle HTTP/1.1 connection can signal a server shutdown.
        try:
            return not select.select([conn.sock], [], [], 0)[0]
        except (OSError, ValueError):
            return False

    def exchange(self, conn, body, headers):
        conn.request("POST", "/channels", body, headers)
        with conn.getresponse() as r:
            if r.status != 200:
                raise ConnectionError(r.status)
            raw = r.read(MAX_CHANNEL_READ_BYTES + 1)
            if len(raw) > MAX_CHANNEL_READ_BYTES or not r.isclosed() or r.length:
                raise ValueError("Invalid response length")
            out = json.loads(raw)
            if (
                not isinstance(out, dict)
                or out.get("lane", self.lane) != self.lane
                or out.get("workerVerified")
            ):
                raise ValueError("Unexpected channel response")
            if not r.will_close and conn.sock is not None:
                self.idle = conn
                self.last_used = time.monotonic()
            return out

    def call(self, op, fields):
        body = json.dumps(
            dict(lane=self.lane, op=op, **fields),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        with self.lock:
            host, token, key = load_site()
            headers = {
                "OAI-Sites-Authorization": "Bearer " + token,
                "X-Window-Key": key,
                "Content-Type": "application/json",
            }
            conn, self.idle = self.idle, None
            if conn is not None:
                try:
                    if conn.host == host and self.reusable(conn):
                        try:
                            return self.exchange(conn, body, headers)
                        except (
                            ConnectionResetError,
                            ConnectionAbortedError,
                            BrokenPipeError,
                            http.client.RemoteDisconnected,
                        ):
                            if op != "status":
                                raise
                finally:
                    if self.idle is None:
                        conn.close()
            conn = http.client.HTTPSConnection(host, timeout=25)
            try:
                return self.exchange(conn, body, headers)
            finally:
                if self.idle is None:
                    conn.close()


LANES = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_channels = {lane: Channel(lane) for lane in LANES}
for _channel in _channels.values():
    atexit.register(_channel.close)


def request(lane, op="status", **fields):
    if lane not in _channels:
        raise ValueError()
    channel = _channels[lane]
    state = channel.call(op, fields)
    if (
        op == "status"
        and "replyPartCount" in state
        and not (state.get("stage") == "taken" and state.get("replyPartial") is True)
    ):
        state = _read_reply_parts(lane, state, channel.call)
    return state


def _batches(lane, state, call, *, start=0, partial=False, prefix_bytes=0):
    """Validate contiguous bounded batches, falling back to single-part Workers."""
    count = state.get("replyPartCount")
    size = state.get("replyPartialBytes" if partial else "replyTotalBytes")
    gen, mid = state.get("generation"), state.get("mid")
    if (type(state.get("replyPartsVersion")) is not int or state["replyPartsVersion"] != 1
            or state.get("stage") != ("taken" if partial else "answered")
            or (partial and state.get("replyPartial") is not True)
            or state.get("seen") is not False or state.get("lane") != lane
            or type(count) is not int or not 1 <= count <= (31 if partial else 32)
            or type(start) is not int or not 0 <= start <= count
            or type(size) is not int or not count <= size <= min(16384 * count, 262144 - int(partial))
            or not isinstance(gen, str) or not gen or not isinstance(mid, str) or not mid):
        raise ValueError("Invalid reply fragment manifest")
    if prefix_bytes is not None and (type(prefix_bytes) is not int or not start <= prefix_bytes <= 16384 * start):
        raise ValueError("Invalid reply prefix size")
    # Callers without a prefix (legacy incremental reads) still enforce the
    # minimum possible byte count. The progressive driver always has the prefix.
    total = start if prefix_bytes is None else prefix_bytes
    if start == count and prefix_bytes is not None and total != size:
        raise ValueError("Inconsistent reply watermark")
    index = start
    inline = "replyBatch" in state
    while index < count:
        if index == start and inline:
            rows = state["replyBatch"]
        else:
            fields = {"generation": gen, "mid": mid, "index": index}
            if partial:
                fields["partial"] = True
            if inline:
                fields["batchVersion"] = 1
            reply = call("reply_part", fields)
            if (not isinstance(reply, dict) or reply.get("error") or reply.get("lane") != lane
                    or reply.get("generation") != gen or reply.get("mid") != mid):
                raise ValueError("Reply fragment unavailable")
            rows = reply.get("replyBatch", [reply])
        if not isinstance(rows, list) or not 1 <= len(rows) <= 8:
            raise ValueError("Invalid reply batch")
        if len(rows) > count - index:
            # A newer partial snapshot may already include more text. Only
            # accept the prefix covered by the original authenticated manifest.
            if not partial or index == start and inline:
                raise ValueError("Excess reply fragments")
            rows = rows[:count - index]
        batch, batch_bytes = [], 0
        for item in rows:
            if (not isinstance(item, dict) or item.get("error") or item.get("lane") != lane
                    or item.get("generation") != gen or item.get("mid") != mid
                    or type(item.get("index")) is not int or item["index"] != index
                    or item.get("final") is not (not partial and index == count - 1)
                    or not isinstance(item.get("text"), str)):
                raise ValueError("Reply fragment routing changed")
            text = item["text"]
            length = len(text.encode("utf-8"))
            batch_bytes += length
            total += length
            index += 1
            remaining = count - index
            if (not 1 <= length <= 16384 or batch_bytes > 32768 or total + remaining > size
                    or prefix_bytes is not None and total + remaining * 16384 < size):
                raise ValueError("Reply fragment size mismatch")
            batch.append(text)
        yield batch


def partial_batches(lane, state, start_index=0, *, prefix_bytes=None, call=None):
    """Only the explicitly negotiated direct-text stream may consume this iterator."""
    if type(start_index) is not int or not 0 <= start_index <= 31:
        raise ValueError("Invalid partial fragment index")
    if (not isinstance(state, dict) or state.get("stage") != "taken"
            or state.get("replyPartial") is not True):
        return
    if call is None:
        if lane not in _channels:
            raise ValueError("Unknown lane")
        call = _channels[lane].call
    yield from _batches(lane, state, call, start=start_index, partial=True,
                        prefix_bytes=0 if start_index == 0 else prefix_bytes)


def read_partial_parts(lane, state, start_index=0, *, call=None):
    return [part for batch in partial_batches(lane, state, start_index, call=call) for part in batch]


def _read_reply_parts(lane, state, call):
    """Always verify all final fragments again, even if text has already streamed."""
    answer = "".join(part for batch in _batches(lane, state, call) for part in batch)
    result = dict(state, answer=answer)
    result.pop("replyBatch", None)
    return result


def verify_round(lane, state):
    gen = state["generation"]
    if state["stage"] == "answered" and not state["seen"]:
        if state["kind"] != "test" or not state.get("answer", "").startswith(
            "窗桥 " + lane + " · "
        ):
            return "manual_review"
        request(lane, "ack", generation=gen, mid=state["mid"])
    elif state["stage"] not in ("idle", "answered") and not (
        state.get("cancelVersion") == 1
        and state["stage"] in ("cancelled", "timed_out", "rejected")
    ):
        return state["stage"]
    if state["passes"] >= 2:
        return "verified"
    if state["stage"] == "answered" and not state["sessionBound"]:
        return "session_unavailable"
    return request(lane, "test", generation=gen, mid=str(uuid4()))
