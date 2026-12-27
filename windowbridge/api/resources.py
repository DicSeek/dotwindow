"""Owned Responses, Chat and Conversation resources. This module never dispatches to Dot."""

import copy
import hashlib
import re
import time
from dataclasses import dataclass
from threading import RLock
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from .history_summary import FORBIDDEN_OFFICIAL_TYPES, SummaryError, summarize_history
from .ledger import Ledger, ResourceError, encode, missing
from .ledger import scope as owner_scope

SUPPORTED_INCLUDES = frozenset({"message.input_image.image_url"})


def fail(msg, param=None):
    raise ResourceError(400, "invalid_request", msg, param)


def only(obj, allowed):
    if not isinstance(obj, dict):
        fail("Expected a JSON object.")
    extra = obj.keys() - set(allowed)
    if extra:
        fail("Unsupported field or query parameter.", min(extra))


def metadata(obj):
    if obj is None:
        return {}
    if (
        not isinstance(obj, dict)
        or len(obj) > 16
        or any(
            not isinstance(k, str)
            or not 1 <= len(k) <= 64
            or not isinstance(v, str)
            or len(v) > 512
            for k, v in obj.items()
        )
    ):
        fail("Expected up to 16 bounded string metadata pairs.", "metadata")
    return dict(obj)


def ident(v, prefix=None):
    if (
        not isinstance(v, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", v)
        or (prefix and not v.startswith(prefix))
    ):
        fail("Invalid resource identifier.")
    return v


def itemlist(value, *, chat=False, public=False):
    if not chat and isinstance(value, str):
        value = [{"type": "message", "role": "user", "content": value}]
    if not isinstance(value, list) or len(value) > 512:
        fail("Expected a bounded sequence of items.", "messages" if chat else "input")
    result = []
    for raw in value:
        if not isinstance(raw, dict):
            fail("Expected an item object.")
        row = copy.deepcopy(raw)
        if public:
            # Public conversation mutation only accepts the supported input subset.
            kind = row.get("type", "message")
            if kind == "message":
                only(row, ("type", "role", "content"))
                if row.get("role") not in ("developer", "system", "user", "assistant"):
                    fail("Unsupported message role.", "role")
                content = row.get("content")
                if (
                    not isinstance(content, (str, list))
                    or isinstance(content, list)
                    and (
                        not content
                        or any(
                            not isinstance(x, dict)
                            or set(x) != {"type", "text"}
                            or x["type"] not in ("input_text", "output_text")
                            or not isinstance(x["text"], str)
                            for x in content
                        )
                    )
                ):
                    fail(
                        "Only text conversation message parts are supported.", "content"
                    )
            elif kind in ("function_call", "function_call_output"):
                required = (
                    ("call_id", "name", "arguments")
                    if kind == "function_call"
                    else ("call_id", "output")
                )
                only(row, {"type", *required})
                if any(not isinstance(row.get(key), str) for key in required):
                    fail("Invalid function history item.")
                ident(row["call_id"])
            else:
                fail("Unsupported conversation item type.", "type")
        if not chat:
            row.setdefault("type", "message")
        result.append(row)
    return result


def decorated(items, *, chat=False):
    # Presentation IDs are stable once; never allow them to change ownership or authority.
    rows = []
    for item in items:
        x = copy.deepcopy(item)
        if chat:
            v = x.get("content")
            x["content"] = v if isinstance(v, str) else None
            x["content_parts"] = v if isinstance(v, list) else None
        if not chat and x.get("type", "message") == "message":
            x.setdefault("type", "message")
            x.setdefault("status", "completed")
            if isinstance(x.get("content"), str):
                x["content"] = [{"type": "input_text", "text": x["content"]}]
        if not x.get("id"):
            prefix = {
                "message": "msg_",
                "function_call": "fc_",
                "function_call_output": "fco_",
            }.get(x.get("type", "message"), "item_")
            x["id"] = prefix + uuid4().hex
        ident(x["id"])
        rows.append(x)
    return rows


def _validate_include(value):
    if value is None:
        return ()
    if isinstance(value, str):
        if value == "":
            return ()
        items = value.split(",")
    elif isinstance(value, list):
        items = value
    else:
        raise ResourceError(
            400, "unsupported_parameter", "Expected a list of include fields.", "include"
        )
    if len(items) > 16:
        raise ResourceError(
            400, "unsupported_parameter", "Too many include fields requested.", "include"
        )
    for item in items:
        if not isinstance(item, str) or not item or item not in SUPPORTED_INCLUDES:
            raise ResourceError(
                400,
                "unsupported_parameter",
                "Requested include field is not available on the Dot route.",
                "include",
            )
    return tuple(items)


def page_ids(ids, q, default="desc"):
    order = q.get("order", default)
    if order not in ("asc", "desc"):
        fail("Expected order asc or desc.", "order")
    limit = q.get("limit", "20")
    if not isinstance(limit, str) or not re.fullmatch(r"(?:[1-9][0-9]?|100)", limit):
        fail("Expected limit 1 through 100.", "limit")
    if "after" in q and "before" in q:
        fail("after and before are mutually exclusive.", "before")
    seq = list(ids)
    ids = seq if order == "asc" else list(reversed(seq))
    n = int(limit)
    if "after" in q:
        try:
            idx = ids.index(q["after"])
        except ValueError:
            fail("Cursor is not in this collection.", "after")
        tail = ids[idx + 1 :]
        return tail[:n], len(tail) > n
    if "before" in q:
        try:
            idx = ids.index(q["before"])
        except ValueError:
            fail("Cursor is not in this collection.", "before")
        head = ids[:idx]
        return head[-n:], len(head) > n
    return ids[:n], len(ids) > n


def listing(data, more=False):
    return {
        "object": "list",
        "data": data,
        "first_id": data[0]["id"] if data else None,
        "last_id": data[-1]["id"] if data else None,
        "has_more": more,
    }


def page_rows(rows, q, default="desc"):
    only(q, {"limit", "order", "after", "before"})
    index = {x["id"]: x for x in rows}
    ids, more = page_ids(index, q, default)
    out = listing([index[i] for i in ids], more)
    if (
        not ids and default == "desc"
    ):  # ResponseItemList/ConversationItemList use string cursors.
        out.update(first_id="", last_id="")
    return out


def _normalize_compact_item(raw):
    if not isinstance(raw, dict):
        fail("Expected a JSON object item.", "input")
    kind = raw.get("type", "message")
    if kind in FORBIDDEN_OFFICIAL_TYPES or "encrypted_content" in raw:
        raise SummaryError(
            "official_compaction_unsupported",
            "Dot does not provide verifiable official compaction or encrypted reasoning state.",
            400,
        )
    if kind == "message":
        role = raw.get("role")
        if role not in ("system", "developer", "user", "assistant"):
            fail("Unsupported message role.", "input")
        content = raw.get("content")
        if isinstance(content, str):
            if "\x00" in content:
                fail("Message text cannot contain NUL.", "input")
            norm_content = content
        elif isinstance(content, list) and 0 < len(content) <= 128:
            norm_parts = []
            for part in content:
                if not isinstance(part, dict):
                    fail("Expected a content part object.", "input")
                if part.get("type") in FORBIDDEN_OFFICIAL_TYPES or "encrypted_content" in part:
                    raise SummaryError(
                        "official_compaction_unsupported",
                        "Dot does not provide verifiable official compaction or encrypted reasoning state.",
                        400,
                    )
                if "text" in part and isinstance(part["text"], str):
                    if "\x00" in part["text"]:
                        fail("Content text cannot contain NUL.", "input")
                    norm_parts.append(copy.deepcopy(part))
                elif "refusal" in part and isinstance(part["refusal"], str):
                    if "\x00" in part["refusal"]:
                        fail("Refusal text cannot contain NUL.", "input")
                    norm_parts.append(copy.deepcopy(part))
                else:
                    fail("Only text or refusal message parts are supported for local summary.", "input")
            norm_content = norm_parts
        else:
            fail("Expected bounded message content.", "input")
        row = copy.deepcopy(raw)
        row["type"] = "message"
        row["role"] = role
        row["content"] = norm_content
        return row
    if kind in ("function_call", "custom_tool_call"):
        payload_key = "arguments" if kind == "function_call" else "input"
        if (
            not isinstance(raw.get("call_id"), str)
            or not isinstance(raw.get("name"), str)
            or not isinstance(raw.get(payload_key), str)
        ):
            fail("Invalid tool call item in compaction input.", "input")
        ident(raw["call_id"])
        row = copy.deepcopy(raw)
        row["type"] = kind
        return row
    if kind in ("function_call_output", "custom_tool_call_output"):
        if not isinstance(raw.get("call_id"), str):
            fail("Invalid tool call output item in compaction input.", "input")
        ident(raw["call_id"])
        output = raw.get("output")
        if isinstance(output, str):
            if "\x00" in output:
                fail("Tool output cannot contain NUL.", "input")
        elif isinstance(output, list) and all(isinstance(p, dict) for p in output):
            pass
        else:
            fail("Expected bounded string or list tool output.", "input")
        row = copy.deepcopy(raw)
        row["type"] = kind
        return row
    fail("Unsupported item type for local summary compaction.", "input")


def compact_local(body, *, clock=time.time):
    """Opt-in local plaintext history summary for POST /v1/responses/compact.

    Never claims official encrypted compaction or fabricates token usage.
    Refuses if unresolved tool calls exist or official encrypted compaction is requested.
    """
    if not isinstance(body, dict):
        fail("Expected a JSON object.")
    # Reject any request demanding official encrypted compaction or reasoning state.
    if (
        body.get("official_format") is True
        or body.get("official_compaction") is True
        or body.get("encrypted") is True
        or body.get("format") in ("official", "encrypted", "compaction")
    ):
        raise SummaryError(
            "official_compaction_unsupported",
            "Dot does not provide verifiable official compaction or encrypted reasoning state.",
            400,
        )
    inc = body.get("include")
    if inc is not None:
        if not isinstance(inc, list):
            fail("Expected include array.", "include")
        if inc:
            raise SummaryError(
                "official_compaction_unsupported",
                "Dot does not provide verifiable official compaction or encrypted reasoning state.",
                400,
            )
    only(
        body,
        {
            "model",
            "input",
            "instructions",
            "previous_response_id",
            "prompt_cache_key",
            "prompt_cache_retention",
            "keep_tail",
            "official_format",
            "official_compaction",
            "encrypted",
            "format",
            "include",
            "pending_call_ids",
            "unresolved_writes",
            "pending_user_questions",
        },
    )
    if body.get("previous_response_id") is not None:
        raise ResourceError(
            400,
            "unsupported_parameter",
            "Supply explicit input items for local plaintext summary compaction.",
            "previous_response_id",
        )
    model = body.get("model")
    if model is not None and (not isinstance(model, str) or not 1 <= len(model) <= 128):
        fail("Expected a bounded model identifier.", "model")
    instructions = body.get("instructions")
    if instructions is not None and (not isinstance(instructions, str) or "\x00" in instructions):
        fail("Expected bounded UTF-8 instructions.", "instructions")
    cache_key = body.get("prompt_cache_key")
    if cache_key is not None and (not isinstance(cache_key, str) or not 1 <= len(cache_key.encode("utf-8")) <= 256):
        fail("Expected a bounded prompt cache key.", "prompt_cache_key")
    if body.get("prompt_cache_retention") not in (None, "in_memory", "24h"):
        fail("Unsupported prompt_cache_retention.", "prompt_cache_retention")
    pending_call_ids = body.get("pending_call_ids", ())
    if not isinstance(pending_call_ids, (list, tuple)) or any(not isinstance(c, str) for c in pending_call_ids):
        fail("Expected list of pending call IDs.", "pending_call_ids")
    unresolved_writes = body.get("unresolved_writes", False)
    pending_user_questions = body.get("pending_user_questions", False)
    if type(unresolved_writes) is not bool or type(pending_user_questions) is not bool:
        fail("Expected boolean safety gate flags.")

    raw_input = body.get("input")
    if isinstance(raw_input, str):
        raw_items = [{"type": "message", "role": "user", "content": raw_input}]
    elif isinstance(raw_input, list) and 1 <= len(raw_input) <= 512:
        raw_items = raw_input
    else:
        fail("Expected a bounded non-empty input sequence.", "input")

    input_items = [_normalize_compact_item(item) for item in raw_items]
    # Enforce ordered call/output completion before summarizing.
    open_calls = {}
    for item in input_items:
        kind = item["type"]
        if kind in ("function_call", "custom_tool_call"):
            cid = item["call_id"]
            if cid in open_calls:
                raise SummaryError(
                    "pending_tool_calls",
                    "Cannot summarize history with duplicate unresolved tool calls.",
                    409,
                )
            open_calls[cid] = kind
        elif kind in ("function_call_output", "custom_tool_call_output"):
            cid = item["call_id"]
            expected_call = "function_call" if kind == "function_call_output" else "custom_tool_call"
            if open_calls.get(cid) != expected_call:
                raise SummaryError(
                    "pending_tool_calls",
                    "Cannot summarize history with unmatched or out-of-order tool call outputs.",
                    409,
                )
            del open_calls[cid]
    if open_calls:
        raise SummaryError(
            "pending_tool_calls",
            "Cannot summarize history with unmatched tool calls.",
            409,
        )

    norm_items = (
        [{"type": "instructions", "text": instructions}, *input_items]
        if instructions
        else list(input_items)
    )
    if "keep_tail" in body and body["keep_tail"] is not None:
        keep_tail = body["keep_tail"]
    elif len(input_items) < 2:
        keep_tail = len(norm_items)
    else:
        keep_tail = min(4, max(1, len(input_items) // 2))

    history = SimpleNamespace(
        items=tuple(norm_items),
        digest=hashlib.sha256(encode(norm_items)).hexdigest(),
    )
    summary = summarize_history(
        history,
        keep_tail=keep_tail,
        pending_call_ids=tuple(pending_call_ids),
        unresolved_writes=unresolved_writes,
        pending_user_questions=pending_user_questions,
        official_format=False,
    )
    summary_message = {
        "id": "msg_" + uuid4().hex,
        "status": "completed",
        **summary.to_adapter_message(),
    }
    preserved_tail = []
    tool_exchange = []

    def _flush_tools():
        if not tool_exchange:
            return
        lines = []
        for t in tool_exchange:
            tkind = t.get("type")
            cid = t.get("call_id", "")
            if tkind in ("function_call", "custom_tool_call"):
                ns = t.get("namespace")
                name = f"{ns}.{t['name']}" if ns else t.get("name", "")
                raw_arg = t.get("arguments") if tkind == "function_call" else t.get("input", "")
                lines.append(f"CALL {cid} {name}: {str(raw_arg)[:1000]}")
            else:
                out = t.get("output", "")
                if isinstance(out, list):
                    out = "\n".join(
                        str(p.get("text", "")) for p in out if isinstance(p, dict)
                    )
                status = t.get("status")
                tag = f"RESULT {cid}" + (f" ({status})" if status else "")
                lines.append(f"{tag}: {str(out)[:2000]}")
        preserved_tail.append(
            {
                "id": "msg_" + uuid4().hex,
                "status": "completed",
                "type": "message",
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": "[DotWindow Compacted Recent Tool Exchange — context only]\n"
                        + "\n".join(lines),
                    }
                ],
            }
        )
        tool_exchange.clear()

    for item in summary.preserved_tail:
        if item.get("type") in (
            "function_call",
            "custom_tool_call",
            "function_call_output",
            "custom_tool_call_output",
        ):
            tool_exchange.append(item)
        else:
            _flush_tools()
            preserved_tail.append(copy.deepcopy(item))
    _flush_tools()
    return {
        "id": "cmp_" + uuid4().hex,
        "object": "response.compaction",
        "created_at": int(clock()),
        "output": [summary_message, *preserved_tail],
        "usage": None,
        "dotwindow_local_summary": True,
    }


def deleted(uid, typ):
    return {"id": uid, "object": typ + ".deleted", "deleted": True}


@dataclass
class Context:
    wire: str
    scope: str
    store: bool
    meta: dict
    inputs: list
    parent: str | None = None
    conversation: str | None = None
    revision: int | None = None
    parent_route: tuple | None = None
    lease: str | None = None
    source_refs: tuple = ()


class NativeResources:
    """One instance per native HTTP service, only called *after* HTTP authentication."""

    scope = staticmethod(owner_scope)
    compact_local = staticmethod(compact_local)

    def __init__(self, path=None, *, ttl=30 * 86400, clock=time.time):
        self.ledger = Ledger(path, ttl=ttl, clock=clock) if path is not None else None
        self.clock = clock
        self.lock = RLock()
        self.leases = {}

    def close(self):
        with self.lock:
            self.leases.clear()

    def _storage(self):
        if self.ledger is None:
            raise ResourceError(
                400,
                "storage_disabled",
                "Persistent local API storage was not enabled.",
                "store",
            )
        return self.ledger

    def prepare(self, owner, wire, body):
        if wire not in ("responses", "chat") or not isinstance(body, dict):
            fail("Expected a generation request object.")
        retain = body.get("store", False)
        if type(retain) is not bool:
            fail("Expected boolean store.", "store")
        cid, parent = body.get("conversation"), body.get("previous_response_id")
        if isinstance(cid, dict):
            only(cid, {"id"})
            cid = ident(cid.get("id"), "conv_")
        if cid is not None:
            ident(cid, "conv_")
        if parent is not None:
            ident(parent, "resp_")
        if wire == "chat" and (cid is not None or parent is not None):
            fail("Chat history must be supplied in messages.")
        if cid is not None and parent is not None:
            fail("conversation and previous_response_id are mutually exclusive.")
        # Conversation explicitly requests persistent history; distinguish omitted store from false.
        if cid is not None and not retain and "store" in body:
            fail("store:false conflicts with persistent conversation history.", "store")
        src = "messages" if wire == "chat" else "input"
        raw = body.get(src)
        # Stateless generation: simply hand the original typed input to the parser, don't duplicate images.
        inputs = itemlist(raw, chat=wire == "chat") if retain or parent or cid else []
        ctx = Context(
            wire, owner, retain, metadata(body.get("metadata")), inputs, parent, cid
        )
        out = {
            k: v
            for k, v in body.items()
            if k not in ("store", "metadata", "conversation", "previous_response_id")
        }
        if not (retain or parent or cid):
            return ctx, out
        dbs = self._storage()
        history = []
        with self.lock, dbs.transaction() as db:
            if parent:
                seen = set()
                node = parent
                levels = []
                count = size = 0
                while node is not None:
                    if node in seen or len(seen) >= 64:
                        fail(
                            "Response chain exceeds the local depth limit.",
                            "previous_response_id",
                        )
                    seen.add(node)
                    block = dbs.get(db, owner, "responses", node)
                    if node == parent:
                        ctx.parent_route = (
                            tuple(block["route"]) if block.get("route") else None
                        )
                    part = block["raw"] + block["result"]["output"]
                    cid0 = block["result"].get("conversation")
                    if cid0:
                        # Preserve the exact inputs that predated this response, without saving
                        # another retrievable copy of deleted conversation bodies. Never pick up
                        # later edits or newly appended rows when branching from an old snapshot.
                        refs = block.get("source_refs")
                        if refs is None:
                            raise ResourceError(
                                409,
                                "context_unavailable",
                                "Stored conversation history cannot be verified.",
                            )
                        if refs:
                            conv0 = self._conv(db, owner, cid0["id"])
                            by_id = {
                                e["view"]["id"]: e["raw"] for e in conv0["entries"]
                            }
                            base = []
                            for view_id, digest in refs:
                                original = by_id.get(view_id)
                                if (
                                    original is None
                                    or hashlib.sha256(encode(original)).hexdigest()
                                    != digest
                                ):
                                    raise ResourceError(
                                        409,
                                        "context_unavailable",
                                        "A required conversation item is no longer available.",
                                    )
                                base.append(original)
                            part = base + part
                    count += len(part)
                    size += len(encode(part))
                    if count > 512 or size > Ledger.MAX_ROW:
                        fail(
                            "Response ancestry exceeds the local replay budget.",
                            "previous_response_id",
                        )
                    levels.append(part)
                    node = block.get("parent")
                history = [item for group in reversed(levels) for item in group]
            elif cid:
                conv = self._conv(db, owner, cid)
                ctx.revision = conv["rev"]
                ctx.parent_route = tuple(conv["route"]) if conv.get("route") else None
                history = [x["raw"] for x in conv["entries"]]
                ctx.source_refs = tuple(
                    (x["view"]["id"], hashlib.sha256(encode(x["raw"])).hexdigest())
                    for x in conv["entries"]
                )
                self._available(owner, cid)
            if parent or cid:
                expanded = history + inputs
                if len(expanded) > 512 or len(encode(expanded)) > Ledger.MAX_ROW:
                    fail("Expanded input exceeds the local replay budget.", src)
                out[src] = expanded
            if (retain or cid) and len(encode(inputs)) > Ledger.MAX_ROW // 3:
                raise ResourceError(
                    413,
                    "storage_limit",
                    "Input exceeds the protected retention budget.",
                    src,
                )
            if cid:
                key = (owner, cid)
                ctx.lease = uuid4().hex
                self.leases[key] = ctx.lease
        return ctx, out

    def abort(self, ctx):
        if ctx is not None and ctx.lease:
            with self.lock:
                key = (ctx.scope, ctx.conversation)
                if self.leases.get(key) == ctx.lease:
                    del self.leases[key]

    def _available(self, owner, cid):
        if (owner, cid) in self.leases:
            raise ResourceError(
                409,
                "conversation_busy",
                "Conversation already has an active generation.",
            )

    def _conv(self, db, owner, cid):
        c = self.ledger.get(db, owner, "conversations", cid)
        if c.get("deleted"):
            raise missing()
        return c

    def _append(self, conv, raw, views=None):
        if views is None:
            views = decorated(raw)
        keys = {x["view"]["id"] for x in conv["entries"]}
        for src, view in zip(raw, views, strict=True):
            if view["id"] in keys:
                raise ResourceError(
                    409,
                    "duplicate_item",
                    "Item ID already belongs to this conversation.",
                )
            keys.add(view["id"])
            conv["entries"].append({"raw": src, "view": view})
        if len(keys) > 512:
            raise ResourceError(413, "storage_limit", "Conversation exceeds 512 items.")
        conv["rev"] += 1
        return views

    def finish(self, ctx, response_obj, route=None):
        try:
            result = dict(response_obj)
            if ctx.wire == "responses":
                result["store"] = ctx.store
                result["previous_response_id"] = ctx.parent
                if ctx.conversation:
                    result["conversation"] = {"id": ctx.conversation}
                result["metadata"] = ctx.meta
            elif ctx.meta or ctx.store:
                result["metadata"] = ctx.meta
            if not (ctx.store or ctx.conversation):
                return result
            dbs = self._storage()
            uid = ident(
                result.get("id"), "resp_" if ctx.wire == "responses" else "chatcmpl-"
            )
            rows = decorated(ctx.inputs, chat=ctx.wire == "chat")
            with self.lock, dbs.transaction() as db:
                if ctx.parent:
                    # Parent may have been explicitly deleted (or expired) while waiting for the answer.
                    dbs.get(db, ctx.scope, "responses", ctx.parent)
                if ctx.conversation:
                    c = self._conv(db, ctx.scope, ctx.conversation)
                    if (
                        c["rev"] != ctx.revision
                        or self.leases.get((ctx.scope, ctx.conversation)) != ctx.lease
                    ):
                        raise ResourceError(
                            409,
                            "conversation_changed",
                            "Conversation changed during generation.",
                        )
                    outputs = result["output"]
                    self._append(c, ctx.inputs + outputs, rows + decorated(outputs))
                    c["route"] = list(route) if route else None
                    dbs.put(
                        db, ctx.scope, "conversations", ctx.conversation, c, update=True
                    )
                if ctx.store:
                    doc = {
                        "result": result,
                        "raw": ctx.inputs,
                        "rows": rows,
                        "parent": ctx.parent,
                        "source_refs": ctx.source_refs,
                        "route": list(route) if route else None,
                    }
                    dbs.put(db, ctx.scope, ctx.wire, uid, doc)
            return result
        finally:
            self.abort(ctx)

    def dispatch(self, owner, method, path, body=None):
        parts = urlsplit(path)
        if (
            parts.scheme
            or parts.netloc
            or parts.fragment
            or not parts.path.startswith("/v1/")
        ):
            return None
        seg = parts.path[4:].split("/")
        if not seg or seg[0] not in {"responses", "chat", "conversations"}:
            return None
        if seg[0] == "responses" and (
            len(seg) < 2
            or not seg[1].startswith("resp_")
            or (len(seg) == 3 and seg[2] == "cancel")
        ):
            return None
        if seg[0] == "chat" and (
            seg[1:2] != ["completions"] or (len(seg) == 2 and method == "POST")
        ):
            return None
        if method not in ("POST", "GET", "DELETE"):
            return None
        try:
            pairs = parse_qsl(
                parts.query,
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=22,
            )
        except ValueError:
            fail("Invalid resource query.")
        q = {}
        include_vals = []
        has_include = False
        for k, v in pairs:
            if k in ("include", "include[]"):
                has_include = True
                if v:
                    include_vals.extend(v.split(","))
                continue
            if k in q:
                fail("Duplicate resource query parameter.")
            q[k] = v
        if has_include:
            q["include"] = include_vals
        if body is None:
            body = {}
        if not isinstance(body, dict) or (method != "POST" and body):
            fail("Unexpected resource request body.")
        if self.ledger is None:
            if method == "GET" or method == "DELETE":
                raise missing()
            self._storage()
        dbs = self.ledger
        with self.lock, dbs.transaction() as db:
            if seg[0] == "conversations":
                value = self._conversations(db, owner, method, seg[1:], q, body)
            elif seg[0] == "responses":
                value = self._responses(db, owner, method, seg[1:], q)
            else:
                value = self._chat(db, owner, method, seg[2:], q, body)
        return (200, value)

    def _responses(self, db, owner, method, seg, q):
        uid = ident(seg[0], "resp_")
        d = self.ledger.get(db, owner, "responses", uid)
        if len(seg) == 1 and method == "GET":
            only(q, {"stream", "include"})
            _validate_include(q.get("include"))
            if q.get("stream", "false") != "false":
                raise ResourceError(
                    400,
                    "unsupported_parameter",
                    "Use the background event stream for resume.",
                    "stream",
                )
            return d["result"]
        if method == "GET" and seg[1:] == ["input_items"]:
            only(q, {"limit", "order", "after", "before", "include"})
            _validate_include(q.get("include"))
            paging = {k: v for k, v in q.items() if k != "include"}
            return page_rows(d["rows"], paging)
        if len(seg) == 1 and method == "DELETE":
            only(q, {})
            self.ledger.remove(db, owner, "responses", uid)
            db.execute(
                "DELETE FROM records WHERE owner=? AND kind=? AND rid=?",
                (owner, "response_stream_v1", uid),
            )
            return deleted(uid, "response")
        raise missing()

    def _chat(self, db, owner, method, seg, q, body):
        L = self.ledger
        if not seg and method == "GET":
            only(
                q,
                {
                    "limit",
                    "order",
                    "after",
                    "before",
                    "model",
                    *[k for k in q if re.fullmatch(r"metadata\[[^\[\]]{1,64}\]", k)],
                },
            )
            ids = L.keys(db, owner, "chat")
            filters = {k[9:-1]: v for k, v in q.items() if k.startswith("metadata[")}
            if "model" in q or filters:

                def match(rid):
                    obj = L.get(db, owner, "chat", rid)["result"]
                    return ("model" not in q or q["model"] == obj.get("model")) and all(
                        obj.get("metadata", {}).get(k) == v for k, v in filters.items()
                    )

                ids = [i for i in ids if match(i)]
            ids, more = page_ids(ids, q, "asc")
            return listing([L.get(db, owner, "chat", i)["result"] for i in ids], more)
        if not seg:
            raise missing()
        uid = ident(seg[0], "chatcmpl-")
        d = L.get(db, owner, "chat", uid)
        if seg[1:] == ["messages"] and method == "GET":
            return page_rows(d["rows"], q, "asc")
        if len(seg) == 1:
            only(q, {})
            if method == "GET":
                return d["result"]
            if method == "DELETE":
                L.remove(db, owner, "chat", uid)
                return deleted(uid, "chat.completion")
            if method == "POST":
                only(body, {"metadata"})
                if "metadata" not in body:
                    fail("Expected metadata.", "metadata")
                d["result"]["metadata"] = metadata(body["metadata"])
                L.put(db, owner, "chat", uid, d, update=True)
                return d["result"]
        raise missing()

    def _conversations(self, db, owner, method, seg, q, body):
        L = self.ledger

        def items(obj, key="items"):
            data = obj.get(key, [])
            if not isinstance(data, list) or len(data) > 20:
                fail("Expected an array of at most 20 items.", key)
            return itemlist(data, public=True)

        if not seg and method == "POST":
            only(body, {"metadata", "items"})
            only(q, {})
            rid = "conv_" + uuid4().hex
            obj = {
                "id": rid,
                "object": "conversation",
                "metadata": metadata(body.get("metadata")),
                "created_at": int(self.clock()),
            }
            data = {"result": obj, "rev": 0, "route": None, "entries": []}
            self._append(data, items(body))
            L.put(db, owner, "conversations", rid, data)
            return obj
        if not seg:
            raise missing()
        cid = ident(seg[0], "conv_")
        c = self._conv(db, owner, cid)
        if method != "GET":
            self._available(owner, cid)
        if len(seg) == 1:
            only(q, {})
            if method == "GET":
                return c["result"]
            if method == "POST":
                only(body, {"metadata"})
                if "metadata" not in body:
                    fail("Expected metadata.", "metadata")
                c["result"]["metadata"] = metadata(body["metadata"])
                c["rev"] += 1
            elif method == "DELETE":
                # Preserve separately owned item content to the disclosed TTL, but never expose a deleted conversation.
                c["deleted"] = True
                L.put(db, owner, "conversations", cid, c, update=True)
                return deleted(cid, "conversation")
            L.put(db, owner, "conversations", cid, c, update=True)
            return c["result"]
        if seg[1:2] != ["items"]:
            raise missing()
        if len(seg) == 2:
            if method == "GET":
                return page_rows([x["view"] for x in c["entries"]], q)
            if method == "POST":
                only(q, {})
                only(body, {"items"})
                new = items(body)
                if not new:
                    fail("Expected at least one item.", "items")
                views = self._append(c, new)
                L.put(db, owner, "conversations", cid, c, update=True)
                return listing(views)
        if len(seg) == 3:
            only(q, {})
            uid = ident(seg[2])
            for i, pair in enumerate(c["entries"]):
                if pair["view"]["id"] != uid:
                    continue
                if method == "GET":
                    return pair["view"]
                if method == "DELETE":
                    del c["entries"][i]
                    c["rev"] += 1
                    L.put(db, owner, "conversations", cid, c, update=True)
                    return c["result"]
                break
        raise missing()
