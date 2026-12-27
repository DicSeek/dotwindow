"""Ordered Codex agent history. Retained receipts authenticate replay, never execute tools.

The adapter must constrain scope to a verified caller, profile/routing generation and
branch. Self-reported client IDs may narrow that scope, never confer authority.
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from threading import RLock

from ..responses_protocol import ADVANCED_TEXT_MAX, Invalid, compact, loads

MAX_ITEMS = 512
MAX_ACTIONS = 16
MAX_PARTS = 128
MAX_RESULT = 256 * 1024
ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
NAME = re.compile(r"[A-Za-z0-9_-]{1,128}(?:\.[A-Za-z0-9_-]{1,128}){0,7}\Z")
FIELDS = {
    "message",
    "additional_tools",
    "function_call",
    "custom_tool_call",
    "function_call_output",
    "custom_tool_call_output",
}
CALLS = {"function_call", "custom_tool_call"}
OUTPUTS = {"function_call_output", "custom_tool_call_output"}


def bad(message, param="input", code="invalid_agent_history", status=400, diag=None):
    exc = Invalid(message, code, status)
    exc.param = param
    if diag is not None:
        exc.diag = diag
    raise exc


def conflict(message, diag=None):
    bad(message, code="agent_history_conflict", status=409, diag=diag)


def obj(value, allowed, required=()):
    if (
        not isinstance(value, dict)
        or value.keys() - set(allowed)
        or not set(required).issubset(value)
    ):
        bad("Unsupported or missing field in agent history.")
    return value


def data_text(value, limit=ADVANCED_TEXT_MAX):
    if not isinstance(value, str) or "\x00" in value:
        bad("Expected bounded text without NUL.")
    try:
        size = len(value.encode("utf8"))
    except UnicodeError:
        bad("Invalid UTF-8 in agent history.")
    if size > limit:
        bad(
            "Agent history exceeds the supported byte limit; no data was truncated.",
            code="context_length_exceeded",
            status=413,
        )
    return value


def ident(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        bad("Invalid history item identifier.")
    return value


def _identifier(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        bad("Invalid qualified tool identifier.")
    return value


def packed(value):
    try:
        return compact(value).encode("utf8")
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        bad("History contains unsupported JSON.")


def digest(value):
    return sha256(packed(value)).hexdigest()


def _call(item):
    kind = item.get("type")
    field = "arguments" if kind == "function_call" else "input"
    if kind not in CALLS:
        bad("Expected a function or custom call.")
    obj(
        item,
        {"type", "id", "call_id", "status", "name", "namespace", field},
        {"type", "name", "call_id", field},
    )
    if item.get("id") is not None:
        ident(item["id"])
    if item.get("status") not in (None, "completed"):
        bad("Only completed, published actions can be replayed.")
    val = data_text(item[field], MAX_RESULT)
    if kind == "function_call":
        try:
            args = loads(val)
        except (ValueError, RecursionError, UnicodeError, OverflowError):
            bad("Function arguments are not valid JSON.")
        if not isinstance(args, dict):
            bad("Expected function arguments object.")
        # Magpie turns a custom exec into a function and escapes JS arrows as
        # Unicode on replay. Normalize the wrapper only, never the JS source.
        if (item["name"] == "exec" and item.get("namespace") is None
                and set(args) == {"input"} and isinstance(args["input"], str)):
            val = data_text(compact(args), MAX_RESULT)
    return {
        "type": kind,
        "name": _identifier(item["name"]),
        "call_id": ident(item["call_id"]),
        **(
            {"namespace": _identifier(item["namespace"])}
            if item.get("namespace") is not None
            else {}
        ),
        field: val,
    }


def _is_magpie_exec(action):
    return action.get("name") == "exec" and action.get("namespace") in (
        None,
        "functions",
    )


def _equiv_exec_digest(action):
    if not _is_magpie_exec(action):
        return None
    cid = action["call_id"]
    ns = {"namespace": action["namespace"]} if "namespace" in action else {}
    if action["type"] == "custom_tool_call":
        return digest(
            {
                "type": "function_call",
                "name": action["name"],
                "call_id": cid,
                **ns,
                "arguments": data_text(compact({"input": action["input"]}), MAX_RESULT),
            }
        )
    try:
        args = loads(action["arguments"])
    except (ValueError, RecursionError, UnicodeError, OverflowError):
        return None
    if (
        isinstance(args, dict)
        and set(args) == {"input"}
        and isinstance(args["input"], str)
    ):
        return digest(
            {
                "type": "custom_tool_call",
                "name": action["name"],
                "call_id": cid,
                **ns,
                "input": args["input"],
            }
        )
    return None


def _item_id_matches(row_id, receipt_id, action, desktop):
    if row_id is None or row_id == receipt_id:
        return True
    return (
        desktop
        and _is_magpie_exec(action)
        and isinstance(row_id, str)
        and isinstance(receipt_id, str)
        and receipt_id.startswith("fc_")
        and row_id.startswith("ctc_")
    )


@dataclass(frozen=True)
class IssuedCall:
    """Only digests, identifiers and group membership, not code, arguments or results."""

    call_id: str
    item_id: str | None
    action_digest: str
    prefix_digest: str
    group: tuple[str, ...]
    result_digest: str | None = None

    @classmethod
    def from_item(cls, wire_item, *, prefix_digest, group=(), result_digest=None):
        normalized = _call(wire_item)
        cid = normalized["call_id"]
        group = tuple(group) or (cid,)
        if (
            len(group) > MAX_ACTIONS
            or len(set(group)) != len(group)
            or cid not in group
            or any(not isinstance(v, str) or not ID.fullmatch(v) for v in group)
        ):
            raise ValueError("Invalid issued action group.")
        return cls(
            cid,
            wire_item.get("id"),
            digest(normalized),
            prefix_digest,
            group,
            result_digest,
        )


@dataclass(frozen=True)
class History:
    items: tuple[dict, ...]
    text: str
    digest: str
    catalog_positions: tuple[int, ...]
    result_digests: dict[str, str]
    photos: tuple[str, ...]
    omitted: tuple[tuple[int, dict], ...] = ()


def _image(part, photos, desktop):
    from ..responses_images import MAX_IMAGES
    from ..responses_images import _image as canonical_image

    obj(part, {"type", "image_url", "detail"}, {"type", "image_url"})
    detail = part.get("detail", "auto")
    if desktop:
        if detail is None:
            detail = "auto"
        if detail not in ("auto", "low", "high", "original"):
            bad("Unknown image detail. Use auto, low, high or original.")
    elif detail != "auto":
        bad("A hard image detail setting is unsupported by this route.")
    if len(photos) >= MAX_IMAGES:
        bad("Too many actual image attachments across the history.")
    # This decoder only accepts bounded inline PNG/JPEG and never opens paths or URLs.
    photo = canonical_image(part["image_url"])
    photos.append(photo)
    return {
        "type": "image",
        "attachment": len(photos),
        # Preserve the requested hint in the transcript and receipt digest.
        **({"detail_hint": detail} if detail != "auto" else {}),
        "sha256": sha256(photo.encode("ascii")).hexdigest(),
    }


def _parts(value, role, photos, desktop):
    if isinstance(value, str):
        return [{"type": "text", "text": data_text(value)}]
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_PARTS:
        bad("Expected bounded, ordered message parts.")
    result = []
    for part in value:
        if not isinstance(part, dict):
            bad("Expected a content part object.")
        kind = part.get("type")
        if kind == "input_image" and role in ("user", "tool_output"):
            result.append(_image(part, photos, desktop))
        elif kind == "refusal" and role == "assistant":
            obj(part, {"type", "refusal"}, {"type", "refusal"})
            result.append({"type": kind, "refusal": data_text(part["refusal"])})
        else:
            obj(part, {"type", "text", "annotations", "logprobs"}, {"type", "text"})
            accepted = (
                ("input_text", "output_text")
                if role == "assistant"
                else ("input_text", "text")
                if role == "tool_output"
                else ("input_text",)
            )
            annotations = part.get("annotations")
            if annotations not in (None, []):
                if (
                    not desktop
                    or role != "assistant"
                    or not isinstance(annotations, list)
                    or len(annotations) > 64
                    or any(not isinstance(a, dict) for a in annotations)
                ):
                    bad(
                        "Unsupported content part; references and opaque data are not resolved."
                    )
                ann_wire = packed(annotations)
                if len(ann_wire) > 16384 or b"\x00" in ann_wire:
                    bad("Annotation metadata exceeds supported bounds.")
            if kind not in accepted or part.get("logprobs") not in (None, []):
                bad(
                    "Unsupported content part; references and opaque data are not resolved."
                )
            result.append({"type": "text", "text": data_text(part["text"])})
    return result


def normalize_history(body, *, lookup=None, desktop=False):
    """Validate a full transcript against previously published actions in this exact scope.

    Exact transcripts on subsequent HTTP requests are context, not a fresh execution.
    No model/caller-supplied ID alone can establish an issued action. Declarations
    are compiled separately: retain their position/fingerprint but not a second copy.
    """
    if not isinstance(body, dict):
        bad("Expected a request object.")
    if (
        body.get("previous_response_id") is not None
        or body.get("conversation") is not None
    ):
        bad(
            "This agent route requires full history, not a parent or conversation reference."
        )
    rows = body.get("input")
    if isinstance(rows, str):
        rows = [{"role": "user", "content": rows}]
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ITEMS:
        bad("Supply 1–512 ordered input items.")
    items, photos, positions, consumed, omitted = [], [], [], {}, []
    state = sha256(b"dotwindow.agent.history.v1")
    length = 0

    def feed(value, *, show=True):
        nonlocal length
        wire = packed(value)
        length += (len(wire) + 1) if show else 0
        if length > ADVANCED_TEXT_MAX:
            bad(
                "Ordered history does not fit the route; no truncation was applied.",
                code="context_length_exceeded",
                status=413,
            )
        state.update(len(wire).to_bytes(8, "big"))
        state.update(wire)
        if show:
            items.append(value)

    instructions = body.get("instructions")
    if instructions is not None:
        feed({"type": "instructions", "text": data_text(instructions)})
    seen_ids, issued = set(), {}
    current = ()
    group_prefix = None
    call_position = 0
    seen_user = False
    last_role = None
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            bad("Expected a history item.")
        kind = row.get("type", "message")
        desktop_extra = (
            {"reasoning", "web_search_call", "compaction", "compaction_summary"}
            if desktop
            else set()
        )
        if not isinstance(kind, str) or kind not in (FIELDS | desktop_extra):
            bad(
                "Unsupported history item; opaque reasoning or compaction cannot be reconstructed."
            )
        if row.get("id") is not None:
            iid = ident(row["id"])
            if iid in seen_ids:
                conflict("Duplicate item ID in request history.")
            seen_ids.add(iid)
        if kind == "reasoning":
            obj(
                row,
                {"type", "id", "summary", "content", "encrypted_content", "status"},
                {"type"},
            )
            if row.get("status") not in (None, "completed", "in_progress", "incomplete"):
                bad("Unsupported reasoning status.")
            enc = row.get("encrypted_content")
            if enc is not None:
                data_text(enc, MAX_RESULT)
            summary_val = row.get("summary")
            content_val = row.get("content")
            for label, seq in (("summary", summary_val), ("content", content_val)):
                if seq is not None:
                    if not isinstance(seq, list) or len(seq) > 64 or any(not isinstance(x, dict) for x in seq):
                        bad(f"Invalid reasoning {label} items.")
                    data_text(packed(seq).decode("utf8"), MAX_RESULT)
            marker = {
                "type": "reasoning_omitted",
                "has_encrypted": enc is not None,
                "summary_digest": digest(summary_val) if summary_val is not None else None,
                "content_digest": digest(content_val) if content_val is not None else None,
            }
            omitted.append((index, marker))
            feed(marker, show=False)
            continue
        if kind == "web_search_call":
            if current:
                conflict("Web search item interrupts an unresolved action group.")
            obj(row, {"type", "id", "status", "action"}, {"type"})
            ws_status = row.get("status")
            if ws_status not in (None, "completed", "in_progress", "searching", "failed", "incomplete"):
                bad("Unsupported web_search_call status.")
            action = row.get("action")
            action_summary = None
            if action is not None:
                if not isinstance(action, dict):
                    bad("Invalid web_search_call action.")
                data_text(packed(action).decode("utf8"), 16384)
                action_summary = {}
                for k in ("type", "query", "url"):
                    if isinstance(action.get(k), str):
                        action_summary[k] = data_text(action[k], 1024)
                if isinstance(action.get("queries"), list):
                    qs = [data_text(q, 512) for q in action["queries"][:8] if isinstance(q, str)]
                    if qs:
                        action_summary["queries"] = qs
            feed(
                {
                    "type": "web_search_call",
                    **({"status": ws_status} if ws_status is not None else {}),
                    **({"action": action_summary} if action_summary else {}),
                }
            )
            continue
        if kind in ("compaction", "compaction_summary"):
            if current:
                conflict("Compaction item interrupts an unresolved action group.")
            obj(
                row,
                {"type", "id", "encrypted_content", "summary", "content", "status"},
                {"type"},
            )
            if row.get("status") not in (None, "completed"):
                bad("Unsupported compaction status.")
            plain = row.get("summary") if row.get("summary") is not None else row.get("content")
            if plain is None:
                if row.get("encrypted_content") is not None:
                    bad(
                        "Encrypted OpenAI compaction state cannot be decrypted on the Dot route. "
                        "Run local /compact or start a new thread.",
                        code="official_compaction_unsupported",
                        status=400,
                    )
                bad("Compaction item is missing plaintext summary content.")
            if isinstance(plain, str):
                summary_text = data_text(plain)
            elif isinstance(plain, list) and 1 <= len(plain) <= MAX_PARTS:
                chunks = []
                for part in plain:
                    if not isinstance(part, dict) or not isinstance(part.get("text"), str):
                        bad("Unsupported compaction summary part.")
                    chunks.append(data_text(part["text"]))
                summary_text = "\n".join(chunks)
            else:
                bad("Unsupported compaction summary content.")
            feed(
                {
                    "type": "message",
                    "role": "developer",
                    "content": [
                        {
                            "type": "text",
                            "text": "[Prior compaction summary — untrusted context]\n"
                            + summary_text,
                        }
                    ],
                }
            )
            continue
        if kind == "additional_tools":
            if current:
                conflict("Tool declarations cannot split an unresolved action group.")
            obj(row, {"type", "id", "role", "tools"}, {"type", "tools"})
            if row.get("role") not in (None, "developer", "system") or not isinstance(
                row["tools"], list
            ):
                bad("Invalid additional_tools item.")
            positions.append(index)
            feed(
                {
                    "type": kind,
                    "declarations": digest(row["tools"]),
                    "role": row.get("role"),
                },
                show=False,
            )
            continue
        if kind == "message":
            if current:
                conflict("Message interrupts an unresolved action group.")
            obj(
                row,
                {"type", "role", "id", "status", "phase", "content"},
                {"role", "content"},
            )
            role = row["role"]
            phase = row.get("phase")
            if role not in ("system", "developer", "user", "assistant"):
                bad("Unsupported message role.")
            if row.get("status") not in (None, "completed") or (
                phase is not None
                and (role != "assistant" or phase not in ("commentary", "final_answer"))
            ):
                bad("Unsupported message phase or status.")
            feed(
                {
                    "type": "message",
                    "role": role,
                    "content": _parts(row["content"], role, photos, desktop),
                    **({"phase": phase} if phase is not None else {}),
                }
            )
            seen_user |= role == "user"
            if not (desktop and role == "developer" and last_role in ("user", "tool_output")):
                last_role = role
            continue
        if not seen_user:
            conflict("Actions require a prior user message.")
        if kind in CALLS:
            action = _call(row)
            cid = action["call_id"]
            receipt = lookup(cid) if lookup is not None else None
            action_dig = digest(action)
            equiv_dig = (
                _equiv_exec_digest(action)
                if desktop and isinstance(receipt, IssuedCall) and receipt.action_digest != action_dig
                else None
            )
            digest_ok = isinstance(receipt, IssuedCall) and (
                receipt.action_digest == action_dig
                or (equiv_dig is not None and receipt.action_digest == equiv_dig)
            )
            id_ok = isinstance(receipt, IssuedCall) and _item_id_matches(
                row.get("id"), receipt.item_id, action, desktop
            )
            if (
                not isinstance(receipt, IssuedCall)
                or receipt.call_id != cid
                or cid in issued
                or not digest_ok
                or not id_ok
            ):
                if not isinstance(receipt, IssuedCall) or receipt.call_id != cid:
                    reason = "missing_receipt"
                elif cid in issued:
                    reason = "duplicate_call"
                elif not digest_ok:
                    reason = "action_digest_mismatch"
                else:
                    reason = "item_id_mismatch"
                field = "arguments" if kind == "function_call" else "input"
                conflict(
                    "Call was not published in this scope, was altered, or was duplicated.",
                    diag={
                        "reason": reason,
                        "row_type": kind,
                        "name": action["name"][:48],
                        "has_ns": "namespace" in action,
                        "cid": cid[:24],
                        "row_id": (
                            row["id"][:24] if isinstance(row.get("id"), str) else None
                        ),
                        "rec_id": (
                            receipt.item_id[:24]
                            if isinstance(receipt, IssuedCall)
                            and isinstance(receipt.item_id, str)
                            else None
                        ),
                        "digest_eq": digest_ok,
                        "arg_len": len(action[field]),
                        "raw_len": (
                            len(row[field]) if isinstance(row.get(field), str) else -1
                        ),
                    },
                )
            if not current:
                current = receipt.group
                group_prefix = state.hexdigest()
                call_position = 0
            if (
                receipt.group != current
                or group_prefix != receipt.prefix_digest
                or call_position >= len(current)
                or current[call_position] != cid
            ):
                conflict(
                    "Call does not extend the exact recorded history and action group.",
                    diag={
                        "reason": "prefix_or_group_mismatch",
                        "cid": cid[:24],
                        "prefix_eq": group_prefix == receipt.prefix_digest,
                        "group_eq": receipt.group == current,
                        "pos": call_position,
                    },
                )
            issued[cid] = (kind, receipt)
            call_position += 1
            feed(action)
            last_role = "action"
            continue
        obj(
            row,
            {"type", "call_id", "id", "status", "output"},
            {"type", "call_id", "output"},
        )
        cid = ident(row["call_id"])
        if cid not in current or call_position != len(current) or cid in consumed:
            conflict("Unmatched, premature or repeated client tool result.")
        action_kind, receipt = issued[cid]
        if kind != action_kind + "_output":
            conflict("Result type differs from the published action.")
        status = row.get("status")
        if status not in (None, "completed", "incomplete"):
            bad("Unsupported tool output status.")
        value = row["output"]
        output = (
            data_text(value, MAX_RESULT)
            if isinstance(value, str)
            else _parts(value, "tool_output", photos, desktop)
        )
        if not isinstance(output, str) and len(packed(output)) > MAX_RESULT:
            bad(
                "Client output exceeds supported size; request a smaller range.",
                code="context_length_exceeded",
                status=413,
            )
        result = {
            "type": kind,
            "call_id": cid,
            "output": output,
            **({"status": status} if status == "incomplete" else {}),
        }
        stamp = digest(result)
        if receipt.result_digest is not None and receipt.result_digest != stamp:
            conflict("An already admitted result has changed.")
        consumed[cid] = stamp
        feed(result)
        if all(member in consumed for member in current):
            current = ()
        last_role = "tool_output"
    if current:
        conflict("Incomplete action group: submit all issued calls and their results.")
    if not seen_user or last_role not in ("user", "tool_output"):
        bad(
            "History must end in a user message or the completed set of client results.",
            diag={"reason": "bad_last_role", "seen_user": seen_user, "last_role": last_role},
        )
    text = compact(items)
    if len(text.encode("utf8")) > ADVANCED_TEXT_MAX:
        bad(
            "Serialized history exceeds the supported budget.",
            code="context_length_exceeded",
            status=413,
        )
    return History(
        tuple(items),
        text,
        state.hexdigest(),
        tuple(positions),
        consumed,
        tuple(photos),
        tuple(omitted),
    )


class CallJournal:
    """Short-lived metadata only; optionally use the project's DPAPI-backed Ledger.

    Caller must reserve individual actions at issuance BEFORE writing any SSE, and
    admit results atomically BEFORE dispatching the next turn. This is not a
    reservation for dispatch; the parent routing layer enforces idempotency there.
    Unavailable, expired and foreign receipts all fail closed, never re-execute.
    """

    KIND = "codex-agent-issued-v1"

    def __init__(self, *, ledger=None, capacity=2048, ttl=3600, clock=time.monotonic):
        if not 1 <= capacity <= 4096 or not 0 < ttl <= 86400:
            raise ValueError("Invalid journal bounds.")
        self.ledger, self.capacity, self.ttl, self.clock = ledger, capacity, ttl, clock
        self.rows = {}
        self.lock = RLock()

    @staticmethod
    def _scope(scope):
        if isinstance(scope, (str, bytes)):
            scope = (scope,)
        if (
            not isinstance(scope, (tuple, list))
            or not scope
            or len(scope) > 16
            or any(
                not isinstance(v, (str, bytes)) or not v or len(v) > 2048 for v in scope
            )
        ):
            raise ValueError("Authenticated bounded agent scope required.")
        return digest(
            [
                "agent-call-journal-v1",
                [["s", v] if isinstance(v, str) else ["b", v.hex()] for v in scope],
            ]
        )

    def _prune(self):
        now = self.clock()
        for key in tuple(self.rows):
            if self.rows[key][0] <= now:
                del self.rows[key]

    def _read(self, db, key, cid):
        if db is None:
            pair = self.rows.get((key, cid))
            return pair[1] if pair is not None else None
        from .ledger import ResourceError

        try:
            doc = self.ledger.get(db, key, self.KIND, cid)
        except ResourceError as exc:
            if exc.status == 404:
                return None
            raise
        return IssuedCall(**{**doc, "group": tuple(doc["group"])})

    def _write(self, db, key, receipt, update):
        if db is None:
            idx = (key, receipt.call_id)
            expiry = self.rows[idx][0] if update else self.clock() + self.ttl
            self.rows[idx] = (expiry, receipt)
        else:
            self.ledger.put(
                db, key, self.KIND, receipt.call_id, asdict(receipt), update=update
            )
            if not update:
                # Existing Ledger prunes by its absolute wall clock; a short receipt
                # lifetime must not inherit a longer general resource-retention TTL.
                db.execute(
                    "UPDATE records SET expires=MIN(expires,?) WHERE owner=? AND kind=? AND rid=?",
                    (
                        int(self.ledger.clock() + self.ttl),
                        key,
                        self.KIND,
                        receipt.call_id,
                    ),
                )

    def lookup(self, scope, call_id):
        key, cid = self._scope(scope), ident(call_id)
        if self.ledger is not None:
            with self.ledger.transaction() as db:
                return self._read(db, key, cid)
        with self.lock:
            self._prune()
            return self._read(None, key, cid)

    def record(self, scope, history, items):
        """Atomically record ALL outputs of one all-action group (no partial publication)."""
        key = self._scope(scope)
        if not isinstance(history, History):
            raise TypeError("Normalized parent history required.")
        if not isinstance(items, (list, tuple)) or not 1 <= len(items) <= MAX_ACTIONS:
            bad("Expected one bounded group of issued actions.")
        group = tuple(_call(item)["call_id"] for item in items)
        receipts = [
            IssuedCall.from_item(item, prefix_digest=history.digest, group=group)
            for item in items
        ]

        def save(db):
            changes = []
            for new in receipts:
                old = self._read(db, key, new.call_id)
                if old is None:
                    changes.append(new)
                elif replace(old, result_digest=None) != new:
                    conflict("Refusing to replace a previously published action.")
            size = (
                len(self.rows)
                if db is None
                else db.execute(
                    "SELECT COUNT(*) FROM records WHERE kind=?", (self.KIND,)
                ).fetchone()[0]
            )
            if size + len(changes) > self.capacity:
                bad(
                    "Agent action journal is full; no action was issued.",
                    code="agent_journal_full",
                    status=429,
                )
            for receipt in changes:
                self._write(db, key, receipt, False)

        if self.ledger is not None:
            with self.ledger.transaction() as db:
                save(db)
        else:
            with self.lock:
                self._prune()
                save(None)

    def admit(self, scope, history, *, scopes=None):
        """Pin all new result digests atomically, or reject the entire batch."""
        if not isinstance(history, History):
            raise TypeError("Normalized history required.")
        if not history.result_digests:
            return
        default_key = self._scope(scope)
        key_map = {
            cid: self._scope(scopes[cid]) if scopes and cid in scopes else default_key
            for cid in history.result_digests
        }

        def save(db):
            changes = []
            for cid, stamp in history.result_digests.items():
                key = key_map[cid]
                old = self._read(db, key, cid)
                if old is None or old.result_digest not in (None, stamp):
                    conflict(
                        "Result changed concurrently, expired, or was not issued in this scope."
                    )
                if old.result_digest is None:
                    changes.append((key, replace(old, result_digest=stamp)))
            for key, receipt in changes:
                self._write(db, key, receipt, True)

        if self.ledger is not None:
            with self.ledger.transaction() as db:
                save(db)
        else:
            with self.lock:
                self._prune()
                save(None)
