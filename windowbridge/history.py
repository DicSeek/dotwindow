"""Encrypted chat history and send eligibility."""

import json
import sqlite3
import time
from pathlib import Path

from .protect import protect, unprotect

PAGE_SIZE = 40


class History:
    def __init__(self, path):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self._next_optimize = 0.0
        try:
            self.db.execute("""CREATE TABLE IF NOT EXISTS messages (
                lane TEXT, generation TEXT, mid TEXT, side TEXT, body BLOB,
                PRIMARY KEY(lane,generation,mid,side))""")
            # SQLite appends rowid to this index, so both cursor directions
            # can stop after a page without sorting or decrypting older rows.
            self.db.execute("CREATE INDEX IF NOT EXISTS messages_by_chat ON messages(lane,generation)")
            self.db.execute("CREATE TABLE IF NOT EXISTS photos(mid TEXT PRIMARY KEY, data BLOB NOT NULL)")
        except sqlite3.Error:
            self.db.close()
            raise

    def add(self, lane, gen, mid, side, text):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?)",
                (lane, gen, mid, side, protect(text.encode())),
            )
        return self.db.execute("SELECT changes()").fetchone()[0]

    def maintain(self):
        now = time.monotonic()
        if now >= self._next_optimize and not self.db.in_transaction:
            self._next_optimize = now + 3600
            self.db.execute("PRAGMA optimize")

    def items(self, lane, gen):
        for side, body in self.db.execute(
            "SELECT side,body FROM messages WHERE lane=? AND generation=? ORDER BY rowid",
            (lane, gen),
        ):
            yield side, unprotect(body).decode()

    def page(self, lane, gen, *, before=None, after=None):
        """One chronological page and whether more rows exist in that direction."""
        if before is not None and after is not None:
            raise ValueError("Use one history cursor at a time.")
        params = [lane, gen]
        predicate, order = "", "DESC"
        if before is not None:
            predicate = "AND m.rowid < ?"
            params.append(before)
        elif after is not None:
            predicate, order = "AND m.rowid > ?", "ASC"
            params.append(after)
        rows = self.db.execute(
            f"""SELECT m.rowid,m.side,m.body,p.data FROM messages m
                LEFT JOIN photos p ON m.side LIKE '我%' AND p.mid=m.mid
                WHERE m.lane=? AND m.generation=? {predicate}
                ORDER BY m.rowid {order} LIMIT ?""",
            (*params, PAGE_SIZE + 1),
        ).fetchall()
        more = len(rows) > PAGE_SIZE
        page = rows[:PAGE_SIZE]
        if after is None:
            page.reverse()
        return self._decode(page), more

    @staticmethod
    def _decode(page):
        return [
            (rowid, side, unprotect(body).decode(), json.loads(unprotect(photos)) if photos else [])
            for rowid, side, body, photos in page
        ]

    def block(self, lane, gen, first, last):
        """Rehydrate a bounded page by inclusive row IDs, never by global offsets."""
        rows = self.db.execute("""
            SELECT m.rowid,m.side,m.body,p.data FROM messages m
            LEFT JOIN photos p ON m.side LIKE '我%' AND p.mid=m.mid
            WHERE m.lane=? AND m.generation=? AND m.rowid BETWEEN ? AND ?
            ORDER BY m.rowid LIMIT ?
        """, (lane, gen, first, last, PAGE_SIZE + 2)).fetchall()
        if not rows or len(rows) > PAGE_SIZE + 1 or rows[0][0] != first or rows[-1][0] != last:
            raise ValueError("History page changed")
        return self._decode(rows)

    def latest_id(self, lane, gen):
        row = self.db.execute("SELECT max(rowid) FROM messages WHERE lane=? AND generation=?",
                              (lane, gen)).fetchone()
        return row[0]

    def preceding_reply(self, lane, gen, before):
        rows = self.db.execute(
            "SELECT rowid,side,body FROM messages WHERE lane=? AND generation=? "
            "AND rowid < ? ORDER BY rowid DESC LIMIT 2", (lane, gen, before),
        ).fetchall()
        if rows and rows[0][1] == "Dot":
            rowid, side, raw = rows[0]
            return (rowid, side, unprotect(raw).decode(), []), len(rows) > 1
        return None, bool(rows)


def ready(states, lane=None):
    candidates = states.values() if lane is None else (states.get(lane),)
    return any(
        s
        and s.get("passes", 0) >= 2
        and s.get("sessionBound")
        and s.get("expires", 0) > time.time() * 1000
        for s in candidates
    )
