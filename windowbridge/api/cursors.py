"""Resumable Responses event records for opted-in stored background streams.

The first events are frozen on admission. Final-only Dot output is appended in
one transaction after validating the entire answer; there is no per-token claim.
Cursor numbers in this module, unlike internal scheduler events, are wire IDs.
"""

import threading
import time

from ..responses_protocol import final_events
from .ledger import ResourceError, missing

KIND = "response_stream_v1"


class StreamJournal:
    def __init__(self, ledger, *, live_ttl=600):
        self.ledger = ledger
        self.live_ttl = live_ttl
        self.cv = threading.Condition()
        self.closed = False
        self.slots = threading.BoundedSemaphore(8)

    @staticmethod
    def _frames(start, entries):
        return [
            {"type": name, "sequence_number": i, **body}
            for i, (name, body) in enumerate(entries, start)
        ]

    def _ready(self):
        if self.closed:
            raise ResourceError(503, "service_stopping", "Stream service shut down.")
        if self.ledger is None:
            raise missing()

    def create(self, owner, rid, queued, *, resumable=True):
        if queued.get("id") != rid or queued.get("status") != "queued":
            raise ValueError("expected queued response with matching ID")
        with self.cv:
            self._ready()
            with self.ledger.transaction() as db:
                frames = self._frames(
                    0,
                    [
                        ("response.created", {"response": queued}),
                        ("response.queued", {"response": queued}),
                    ],
                )
                self.ledger.put(
                    db,
                    owner,
                    KIND,
                    rid,
                    {"frames": frames, "sealed": False, "resumable": resumable},
                )
                # In-flight streams that never receive a durable result must not outlive
                # their documented recovery window, even after an unclean shutdown.
                db.execute(
                    "UPDATE records SET expires=min(expires,?) WHERE owner=? AND kind=? AND rid=?",
                    (int(self.ledger.clock()) + self.live_ttl, owner, KIND, rid),
                )
            self.cv.notify_all()

    def initial(self, owner, rid):
        """Frozen initial Response; shared ownership, quota and expiry with resources."""
        with self.cv:
            self._ready()
            with self.ledger.transaction() as db:
                data = self.ledger.get(db, owner, KIND, rid)
                return data["frames"][0]["response"], data.get("resumable", True)

    def delete_unstored(self, owner, rid):
        with self.cv:
            self._ready()
            with self.ledger.transaction() as db:
                self.ledger.remove(db, owner, KIND, rid)
            self.cv.notify_all()

    def commit(self, owner, rid, obj):
        if obj.get("id") != rid:
            raise ValueError("wrong response")
        status = obj.get("status")
        if status not in ("completed", "incomplete", "failed", "cancelled"):
            raise ValueError("not a terminal response")
        with self.cv:
            self._ready()
            with self.ledger.transaction() as db:
                data = self.ledger.get(db, owner, KIND, rid)
                if not data.get("resumable", True):
                    return False
                if data["sealed"]:
                    return False
                if status == "completed":
                    entries = list(final_events(obj))
                elif status == "cancelled":
                    # The pinned wire union has no response.cancelled event. Report
                    # stream termination, not fabricated output or a completed response.
                    entries = [
                        (
                            "error",
                            {
                                "code": "response_cancelled",
                                "message": "Background response cancelled.",
                                "param": None,
                            },
                        )
                    ]
                else:
                    entries = [("response." + status, {"response": obj})]
                data["frames"].extend(self._frames(len(data["frames"]), entries))
                data["sealed"] = True
                self.ledger.put(db, owner, KIND, rid, data, update=True)
                # Same lifecycle as a stored response; if no resource was written
                # (pre-dispatch cancellation/error), retain only a short-lived journal.
                db.execute(
                    """UPDATE records SET expires=coalesce((SELECT expires FROM records
                    WHERE owner=? AND kind='responses' AND rid=?), expires)
                    WHERE owner=? AND kind=? AND rid=?""",
                    (owner, rid, owner, KIND, rid),
                )
            self.cv.notify_all()
            return True

    def read(self, owner, rid, after=-1, wait=0):
        if type(after) is not int or not -1 <= after < 2**63:
            raise ResourceError(
                400, "invalid_cursor", "Invalid event cursor.", "starting_after"
            )
        end = time.monotonic() + min(max(wait, 0), 10)
        with self.cv:
            while True:
                self._ready()
                with self.ledger.transaction() as db:
                    data = self.ledger.get(db, owner, KIND, rid)
                    if not data.get("resumable", True):
                        raise missing()
                    rows = data["frames"]
                    if after >= len(rows):
                        raise ResourceError(
                            400,
                            "invalid_cursor",
                            "Cursor does not refer to an emitted event.",
                            "starting_after",
                        )
                    if (
                        data["sealed"]
                        or after + 1 < len(rows)
                        or time.monotonic() >= end
                    ):
                        return rows[after + 1 :], data["sealed"]
                self.cv.wait(max(0, end - time.monotonic()))

    def close(self):
        with self.cv:
            self.closed = True
            self.cv.notify_all()
