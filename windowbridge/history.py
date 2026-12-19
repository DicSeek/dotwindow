"""Encrypted chat history and send eligibility."""

import sqlite3
import time
from pathlib import Path

from .protect import protect, unprotect


class History:
    def __init__(self, path):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        try:
            self.db.execute("""CREATE TABLE IF NOT EXISTS messages (
                lane TEXT, generation TEXT, mid TEXT, side TEXT, body BLOB,
                PRIMARY KEY(lane,generation,mid,side))""")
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

    def items(self, lane, gen):
        for side, body in self.db.execute(
            "SELECT side,body FROM messages WHERE lane=? AND generation=? ORDER BY rowid",
            (lane, gen),
        ):
            yield side, unprotect(body).decode()


def ready(states):
    return all(
        s
        and s.get("passes", 0) >= 2
        and s.get("sessionBound")
        and s.get("expires", 0) > time.time() * 1000
        for s in (states.get("A"), states.get("B"))
    )
