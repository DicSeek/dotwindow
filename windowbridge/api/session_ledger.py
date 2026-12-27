"""Content-free Codex session/turn lineage, separate from physical lane leases.

Records are encrypted by Ledger. They aid diagnostics and route verification;
they never authorize a result without the existing authenticated CallJournal.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
from threading import RLock

from .ledger import ResourceError, encode

KIND = "codex-desktop-turn-v1"
TERMINALS = frozenset({"completed", "failed", "cancelled", "incomplete"})
STATES = frozenset({"admitted", "reserved", *TERMINALS})


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def identity(scope):
    """A stable session key plus a distinct model/tool/routing branch key."""
    if (
        not isinstance(scope, tuple)
        or len(scope) < 5
        or any(not isinstance(part, str) or not part for part in scope[:5])
    ):
        raise ValueError("Verified agent scope required.")
    owner, branch = scope[:2]
    return "dws_" + digest(["session-v1", owner, branch]), digest(scope)


@dataclass(frozen=True)
class Turn:
    session_id: str
    response_id: str
    branch_digest: str
    history_digest: str
    parent_digest: str | None
    catalog_digest: str
    state: str
    lane: str | None = None
    generation: str | None = None
    mid: str | None = None
    action_count: int = 0
    action_digest: str | None = None
    result_count: int = 0
    result_digest: str | None = None
    items_digest: str | None = None
    parent_response_id: str | None = None
    forked_from: str | None = None


class SessionLedger:
    def __init__(self, ledger=None, *, capacity=2048):
        if not 1 <= capacity <= 4096:
            raise ValueError("Invalid session ledger capacity.")
        self.ledger = ledger
        self.capacity = capacity
        self.rows = {}
        self._terminal_cache = OrderedDict()
        self.lock = RLock()

    def _get(self, db, owner, rid):
        if db is None:
            row = self.rows.get((owner, rid))
            return Turn(**row) if row is not None else None
        try:
            return Turn(**self.ledger.get(db, owner, KIND, rid))
        except ResourceError as exc:
            if exc.status == 404:
                return None
            raise

    def _put(self, db, owner, turn, update):
        value = asdict(turn)
        if db is None:
            self.rows[(owner, turn.response_id)] = value
        else:
            self.ledger.put(
                db, owner, KIND, turn.response_id, value, update=update
            )

    def _turns(self, db, owner):
        """Read live rows in insertion order. Only immutable terminal metadata is cached."""
        if db is None:
            return [Turn(**row) for (key, _), row in self.rows.items() if key == owner]
        result = []
        for sid, rid in db.execute(
            "SELECT sid,rid FROM records WHERE owner=? AND kind=? ORDER BY sid", (owner, KIND)
        ):
            key = owner, sid, rid
            turn = self._terminal_cache.get(key)
            if turn is None:
                turn = self._get(db, owner, rid)
                if turn.state in TERMINALS:
                    self._terminal_cache[key] = turn
                    if len(self._terminal_cache) > self.capacity:
                        self._terminal_cache.popitem(last=False)
            result.append(turn)
        return result

    def turns(self, owner):
        with self.lock:
            if self.ledger is None:
                return tuple(self._turns(None, owner))
            with self.ledger.transaction() as db:
                return tuple(self._turns(db, owner))

    def _make_room(self, db, owner, turns):
        # Lineage is for diagnostics. Never evict an active turn, stored
        # response, issued action receipt or another credential's data.
        size = len(self.rows) if db is None else len(turns)
        if size < self.capacity:
            return
        for t in turns:
            if t.state not in TERMINALS:
                continue
            if db is None:
                self.rows.pop((owner, t.response_id))
            else:
                self.ledger.remove(db, owner, KIND, t.response_id)
            size -= 1
            if size < self.capacity:
                return
        raise ResourceError(429, "session_ledger_full", "Session metadata is full.")

    @staticmethod
    def _parent_items(items):
        if not items:
            return ()
        last = items[-1].get("type")
        if last in {"function_call_output", "custom_tool_call_output"}:
            idx = len(items)
            outs = set()
            while idx > 0 and items[idx - 1].get("type") in {
                "function_call_output",
                "custom_tool_call_output",
            }:
                idx -= 1
                outs.add(items[idx].get("call_id"))
            while (
                idx > 0
                and outs
                and items[idx - 1].get("type") in {"function_call", "custom_tool_call"}
                and items[idx - 1].get("call_id") in outs
            ):
                idx -= 1
                outs.discard(items[idx].get("call_id"))
            return items[:idx]
        return items[:-1]

    def begin(self, owner, call):
        if not getattr(call, "agent_turn", None):
            return None
        scope, history, catalog = call.agent_turn
        session_id, branch_digest = identity(scope)
        rid = "resp_" + call.id
        previous = self._parent_items(history.items)
        parent_digest = digest(previous)
        turn = Turn(
            session_id=session_id,
            response_id=rid,
            branch_digest=branch_digest,
            history_digest=history.digest,
            parent_digest=parent_digest,
            catalog_digest=catalog.catalog_id.removeprefix("catalog_"),
            state="admitted",
            items_digest=digest(history.items),
        )
        with self.lock:
            if self.ledger is None:
                if (owner, rid) in self.rows:
                    raise ValueError("Response lineage already exists.")
                turns = self._turns(None, owner)
                siblings = [t for t in turns if t.session_id == session_id]
                turn = self._link_parent(self._link_results(turn, history), siblings)
                self._make_room(None, owner, turns)
                self._put(None, owner, turn, False)
                return turn
            with self.ledger.transaction() as db:
                if self._get(db, owner, rid) is not None:
                    raise ValueError("Response lineage already exists.")
                turns = self._turns(db, owner)
                siblings = [t for t in turns if t.session_id == session_id]
                turn = self._link_parent(self._link_results(turn, history), siblings)
                self._make_room(db, owner, turns)
                self._put(db, owner, turn, False)
        return turn

    @staticmethod
    def _link_parent(turn, siblings):
        parent_rid = None
        forked_from = None
        for prior in reversed(siblings):
            if prior.items_digest == turn.parent_digest:
                parent_rid = prior.response_id
                break
        if parent_rid is None:
            for prior in reversed(siblings):
                if (
                    prior.parent_digest == turn.parent_digest
                    and prior.history_digest != turn.history_digest
                ):
                    forked_from = prior.response_id
                    parent_rid = prior.parent_response_id
                    break
        else:
            for prior in reversed(siblings):
                if (
                    prior.parent_response_id == parent_rid
                    and prior.history_digest != turn.history_digest
                ):
                    forked_from = prior.response_id
                    break
        if parent_rid is None and forked_from is None:
            return turn
        return replace(turn, parent_response_id=parent_rid, forked_from=forked_from)

    @staticmethod
    def _link_results(turn, history):
        action_count = result_count = 0
        action_digest = result_digest = None
        for item in history.items:
            kind = item.get("type")
            if kind in {"function_call", "custom_tool_call"}:
                action_count += 1
                action_digest = digest([
                    action_digest, item["call_id"], item,
                ])
            elif kind in {"function_call_output", "custom_tool_call_output"}:
                result_count += 1
                result_digest = digest([
                    result_digest, item["call_id"],
                    history.result_digests[item["call_id"]],
                ])
        if result_count > action_count or len(history.result_digests) > result_count:
            raise ValueError("Result lineage does not match the verified action group.")
        return replace(
            turn, action_count=action_count, action_digest=action_digest,
            result_count=result_count, result_digest=result_digest,
        )

    def publish(self, owner, call, actions):
        if not actions:
            return None
        rid = "resp_" + call.id
        turn = self.get(owner, rid)
        if turn is None or turn.state in TERMINALS:
            raise ValueError("An active admitted turn is required to publish actions.")
        if any(item.get("type") not in {"function_call", "custom_tool_call"}
               for item in actions):
            raise ValueError("Invalid issued action.")
        action_digest = digest([
            turn.action_digest, [[item["call_id"], item] for item in actions],
        ])
        return self._update(
            owner, rid, action_count=turn.action_count + len(actions),
            action_digest=action_digest,
        )

    def reserve(self, owner, call):
        lease = call.native_lease
        _, branch_digest = identity(call.agent_turn[0])
        return self._update(
            owner,
            "resp_" + call.id,
            state="reserved",
            branch_digest=branch_digest,
            catalog_digest=call.agent_turn[2].catalog_id.removeprefix("catalog_"),
            lane=lease.lane,
            generation=lease.generation,
            mid=lease.mid,
        )

    def finish(self, owner, call, state):
        if state not in TERMINALS:
            raise ValueError("Invalid terminal state.")
        rid = getattr(call, "native_rid", None)
        if rid is None:
            if isinstance(call, str):
                rid = call
            else:
                rid = call.id if call.id.startswith("resp_") else "resp_" + call.id
        return self._update(owner, rid, state=state)

    def _update(self, owner, rid, **changes):
        with self.lock:
            if self.ledger is None:
                old = self._get(None, owner, rid)
                if old is None:
                    return None
                new = self._checked(old, changes)
                self._put(None, owner, new, True)
                return new
            with self.ledger.transaction() as db:
                old = self._get(db, owner, rid)
                if old is None:
                    return None
                new = self._checked(old, changes)
                self._put(db, owner, new, True)
                return new

    @staticmethod
    def _checked(old, changes):
        state = changes.get("state", old.state)
        if state not in STATES:
            raise ValueError("Invalid lineage state.")
        if old.state in TERMINALS:
            if state != old.state or any(
                key in changes and changes[key] != getattr(old, key)
                for key in (
                    "lane", "generation", "mid", "action_count",
                    "action_digest", "result_count", "result_digest",
                )
            ):
                raise ValueError("A terminal turn is immutable.")
            return old
        if old.state == "reserved" and state == "admitted":
            raise ValueError("A reserved turn cannot move backwards.")
        for key in ("lane", "generation", "mid"):
            if key in changes and getattr(old, key) not in (None, changes[key]):
                raise ValueError("A turn cannot change its verified physical route.")
        if (
            "branch_digest" in changes
            and old.lane is not None
            and changes["branch_digest"] != old.branch_digest
        ):
            raise ValueError("A turn cannot change its verified agent route.")
        return replace(old, **changes)

    def get(self, owner, rid):
        with self.lock:
            if self.ledger is None:
                return self._get(None, owner, rid)
            with self.ledger.transaction() as db:
                return self._get(db, owner, rid)

    def session_turns(self, owner, session_id):
        return tuple(turn for turn in self.turns(owner) if turn.session_id == session_id)

    def summary(self, owner):
        rows = self.turns(owner)
        sessions = {row.session_id for row in rows}
        return {
            "sessions": len(sessions),
            "turns": len(rows),
            "active": sum(row.state not in TERMINALS for row in rows),
            "terminals": {
                state: sum(row.state == state for row in rows)
                for state in sorted(TERMINALS)
            },
        }
