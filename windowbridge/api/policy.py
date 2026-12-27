"""Startup-only native API authorization. None of these values come from an HTTP payload."""

import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass


def parse_lanes(value, *, normalize=False):
    if not isinstance(value, str) or not value.isascii():
        raise ValueError("Invalid lane configuration.")
    if normalize:
        value = value.upper()
    values = tuple(s.strip() for s in value.split(","))
    if (not all(re.fullmatch("[A-Z]", s) for s in values)
            or len(set(values)) != len(values)):
        raise ValueError("Use a comma-separated list of distinct A-Z lane names.")
    return values


def desktop_lanes(profile, override=None):
    """Explicit, transient --lanes > desktop-only preference > A. Never read channel_pool."""
    if override is not None:
        return parse_lanes(override, normalize=True)
    path = profile / "chats.sqlite3"
    if not path.exists():
        return ("A",)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return saved_desktop_lanes(db)


def saved_desktop_lanes(db):
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='api_channel_pool'"
    ).fetchone():
        return ("A",)
    row = db.execute("SELECT lanes FROM api_channel_pool WHERE id=1").fetchone()
    return parse_lanes(row[0]) if row else ("A",)


def save_desktop_lanes(db, value):
    lanes = parse_lanes(value, normalize=True)
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS api_channel_pool (id INTEGER PRIMARY KEY, lanes TEXT NOT NULL)")
        db.execute("INSERT OR REPLACE INTO api_channel_pool VALUES (1,?)", (",".join(lanes),))
    return lanes


@dataclass(frozen=True)
class Policy:
    lanes: tuple
    functions: frozenset
    auto: bool = False

    @classmethod
    def from_env(cls, env, auto=False):
        lane, lanes = (
            env.get("DOTWINDOW_API_LANE", "").strip(),
            env.get("DOTWINDOW_API_LANES", "").strip(),
        )
        if bool(lane) == bool(lanes):
            raise ValueError(
                "Set exactly one of DOTWINDOW_API_LANE or DOTWINDOW_API_LANES."
            )
        values = parse_lanes(lanes or lane)
        names = frozenset(
            s.strip()
            for s in env.get("DOTWINDOW_API_FUNCTIONS", "").split(",")
            if s.strip()
        )
        if any(not re.fullmatch("[a-zA-Z0-9_-]{1,64}", s) for s in names):
            raise ValueError("Invalid startup function allowlist.")
        return cls(values, names, auto)

    def may_publish(self, items):
        return all(
            item.get("name") in self.functions
            for item in items
            if item.get("type") == "function_call"
        )
