"""Explicit local, bounded ephemeral storage for Responses continuation only."""
import json
import re
import time
from threading import Lock

from .responses_protocol import Invalid, compact
from .responses_sdk import parse_sdk


class Memory:
    def __init__(self, ttl=300, limit=16, byte_limit=196608):
        self.ttl = ttl
        self.limit = limit
        self.byte_limit = byte_limit
        self.records = {}
        self.lock = Lock()
        self.closed = False

    def prune(self):
        with self.lock:
            self._prune(time.monotonic())

    def clear(self):
        with self.lock:
            self.closed = True
            self.records.clear()

    def _prune(self, now):
        for uid in tuple(self.records):
            if self.records[uid][0] <= now:
                del self.records[uid]

    def prepare(self, request):
        if not isinstance(request, dict) or type(request.get("store", False)) is not bool:
            raise Invalid("Expected a request with optional boolean store.")
        previous = request.get("previous_response_id")
        pin = None
        source = request.get("input")
        rows = [{"role": "user", "content": source}] if isinstance(source, str) else source
        if previous is not None:
            if not isinstance(previous, str) or not re.fullmatch(r"resp_[a-f0-9]{32}", previous):
                raise Invalid("Invalid previous response identifier.", "invalid_previous_response")
            with self.lock:
                self._prune(time.monotonic())
                record = self.records.get(previous)
            if record is None:
                raise Invalid("Previous response is unknown, expired or was not stored.",
                              "invalid_previous_response", 404)
            if not isinstance(rows, list) or not rows:
                raise Invalid("A continuation needs new input messages.")
            pin = record[:2]
            rows = json.loads(record[2]) + rows
        req = parse_sdk({**request, "store": False, "previous_response_id": None, "input": rows})
        req.codex_info.update(store=request.get("store", False), previous_response_id=previous)
        if request.get("store", False):
            req.review = (req.text + "\n\nLocal storage requested: keeps history in RAM for up to five minutes.")
        return req, rows if request.get("store", False) else None, pin

    def record(self, call, response):
        answer = response["output"][0]["content"][0]["text"]
        data = compact([*call.snapshot, {"role": "assistant", "content": answer}]).encode("utf-8")
        if len(data) > min(self.byte_limit, 32000):
            return False
        with self.lock:
            if self.closed:
                return False
            now = time.monotonic()
            self._prune(now)
            while self.records and (len(self.records) >= self.limit
                                    or len(data) + sum(len(x[2]) for x in self.records.values()) > self.byte_limit):
                del self.records[next(iter(self.records))]
            self.records[response["id"]] = (now + self.ttl, call.route, data)
        return True
