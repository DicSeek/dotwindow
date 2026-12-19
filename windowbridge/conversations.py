"""HTTPS transport for the two paired Dot conversations."""

import atexit
import http.client
import json
import select
import threading
import time
from uuid import uuid4

from .config import load_site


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
            raw = r.read(100001)
            if len(raw) > 100000 or not r.isclosed() or r.length:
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


_channels = {lane: Channel(lane) for lane in "AB"}
for _channel in _channels.values():
    atexit.register(_channel.close)


def request(lane, op="status", **fields):
    if lane not in _channels:
        raise ValueError()
    return _channels[lane].call(op, fields)


def verify_round(lane, state):
    gen = state["generation"]
    if state["stage"] == "answered" and not state["seen"]:
        if state["kind"] != "test" or not state.get("answer", "").startswith(
            "窗桥 " + lane + " · "
        ):
            return "manual_review"
        request(lane, "ack", generation=gen, mid=state["mid"])
    elif state["stage"] not in ("idle", "answered"):
        return state["stage"]
    if state["passes"] >= 2:
        return "verified"
    if state["stage"] == "answered" and not state["sessionBound"]:
        return "session_unavailable"
    return request(lane, "test", generation=gen, mid=str(uuid4()))
