"""DPAPI-protected, quota-bounded API records, separate from desktop chat history."""

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from ..protect import ProtectionError, protect, unprotect


class ResourceError(ValueError):
    def __init__(self, status, code, message, param=None):
        super().__init__(message)
        self.status, self.code, self.param = status, code, param


def missing():
    return ResourceError(404, "not_found", "Resource not found.")


def encode(value):
    try:
        return json.dumps(
            value, separators=(",", ":"), allow_nan=False, ensure_ascii=False
        ).encode("utf-8")
    except (ValueError, RecursionError, UnicodeError, TypeError):
        raise ResourceError(400, "invalid_request", "Invalid JSON value.") from None


def scope(token, backend="dot"):
    # Input must be taken from server-verified credentials, never from body or headers supplied as scope.
    if (
        not isinstance(token, str)
        or not token
        or not isinstance(backend, str)
        or not backend
    ):
        raise ValueError("Verified credential and route required.")
    return hashlib.sha256(
        encode(["dw-api-resource-owner-v1", backend, token])
    ).hexdigest()


class Ledger:
    APP_ID = 0x44575231
    MAX_ROW = 2 * 1024 * 1024
    MAX_ROWS = 4096
    MAX_BYTES = 128 * 1024 * 1024

    def __init__(self, path, *, clock=time.time, ttl=30 * 86400):
        self.path = Path(path)
        self.clock = clock
        if ttl <= 0 or ttl > 30 * 86400:
            raise ValueError("Invalid resource TTL")
        self.ttl = ttl
        self.lock = RLock()
        self._next_optimize = 0.0
        with self.transaction(init=True):
            pass

    @contextmanager
    def transaction(self, *, init=False):
        with self.lock:
            conn = None
            try:
                conn = sqlite3.connect(self.path, timeout=3)
                conn.execute("PRAGMA trusted_schema=OFF")
                conn.execute("PRAGMA secure_delete=ON")
                conn.execute("BEGIN IMMEDIATE")
                app = conn.execute("PRAGMA application_id").fetchone()[0]
                if (
                    init
                    and app == 0
                    and not conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
                    ).fetchone()
                ):
                    conn.execute(f"PRAGMA application_id={self.APP_ID}")
                    conn.execute("PRAGMA user_version=1")
                    conn.execute("""CREATE TABLE records (
                       sid INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, kind TEXT NOT NULL,
                       rid TEXT NOT NULL, expires INTEGER NOT NULL, data BLOB NOT NULL,
                       UNIQUE(owner,kind,rid))""")
                    conn.execute("CREATE INDEX rec_expiry ON records(expires)")
                elif (
                    app != self.APP_ID
                    or conn.execute("PRAGMA user_version").fetchone()[0] != 1
                ):
                    raise ResourceError(
                        503,
                        "storage_unavailable",
                        "Not a supported API resource database.",
                    )
                if init:
                    # Quotas count encrypted bytes across all owners. Keep
                    # lengths indexed so large blobs stay off the write path.
                    conn.execute("CREATE INDEX IF NOT EXISTS rec_size ON records(length(data))")
                now = int(self.clock())
                conn.execute("DELETE FROM records WHERE expires<=?", (now,))
                # Garbage collection must commit even if the following request is a 404.
                conn.commit()
                if now >= self._next_optimize:
                    conn.execute("PRAGMA optimize")
                    self._next_optimize = now + 3600
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.commit()
            except (sqlite3.Error, OSError, ProtectionError):
                raise ResourceError(
                    503,
                    "storage_unavailable",
                    "Protected local storage is unavailable.",
                ) from None
            finally:
                if conn is not None:
                    conn.close()

    def get(self, db, owner, kind, rid):
        row = db.execute(
            "SELECT data FROM records WHERE owner=? AND kind=? AND rid=?",
            (owner, kind, rid),
        ).fetchone()
        if row is None:
            raise missing()
        try:
            box = json.loads(unprotect(row[0]))
            if (
                not isinstance(box, list)
                or len(box) != 4
                or box[:3] != [owner, kind, rid]
            ):
                raise ValueError
        except (ValueError, ProtectionError, RecursionError):
            raise ResourceError(
                503, "storage_unavailable", "Protected record is unreadable."
            ) from None
        return box[3]

    def put(self, db, owner, kind, rid, doc, *, update=False, expires_at=None):
        record = encode([owner, kind, rid, doc])
        if len(record) > self.MAX_ROW:
            raise ResourceError(
                413,
                "storage_limit",
                "Resource exceeds the local protected record limit.",
            )
        blob = protect(record)
        count, total = db.execute(
            "SELECT COUNT(*),COALESCE(SUM(length(data)),0) FROM records INDEXED BY rec_size"
        ).fetchone()
        old = db.execute(
            "SELECT length(data) FROM records WHERE owner=? AND kind=? AND rid=?",
            (owner, kind, rid),
        ).fetchone()
        if old and not update:
            raise ResourceError(409, "resource_conflict", "Resource ID already exists.")
        if update and not old:
            raise missing()
        if (
            count + (not old) > self.MAX_ROWS
            or total - (old[0] if old else 0) + len(blob) > self.MAX_BYTES
        ):
            raise ResourceError(507, "storage_full", "Local protected storage is full.")
        if update:
            if expires_at is not None:
                raise ValueError("An update cannot extend an existing record's TTL.")
            db.execute(
                "UPDATE records SET data=? WHERE owner=? AND kind=? AND rid=?",
                (blob, owner, kind, rid),
            )
        else:
            deadline = int(self.clock()) + self.ttl
            if expires_at is not None:
                deadline = min(deadline, int(expires_at))
            db.execute(
                "INSERT INTO records(owner,kind,rid,expires,data) VALUES(?,?,?,?,?)",
                (owner, kind, rid, deadline, blob),
            )

    def keys(self, db, owner, kind):
        return [
            r[0]
            for r in db.execute(
                "SELECT rid FROM records WHERE owner=? AND kind=? ORDER BY sid",
                (owner, kind),
            )
        ]

    def remove(self, db, owner, kind, rid):
        if not db.execute(
            "DELETE FROM records WHERE owner=? AND kind=? AND rid=?", (owner, kind, rid)
        ).rowcount:
            raise missing()
