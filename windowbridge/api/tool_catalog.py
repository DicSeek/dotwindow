"""Bounded Codex declaration and model-proposal contracts. No calls are executed here.

Only an authenticated caller's *local* exact path allowlist confers eligibility.
Namespaces and sources are structural; caller-supplied metadata never grants scope.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from ..responses_protocol import Invalid, _pairs, compact
from ..responses_schema import (
    SchemaError as StrictSchemaError,
    _bounded_int,
    _finite_number,
    compile_schema,
)
from .tools import (
    _FORMAT,
    _check_safe_regex,
    _extract_single_fenced_json,
    _has_encrypted_keyword,
)

MARKER = "dotwindow.agent.proposal.v3"
MAX_TOOLS = 128
MAX_CATALOG_BYTES = 262_144
MAX_PROPOSAL_BYTES = 262_144
MAX_ACTION_BYTES = 65_536
MAX_ACTIONS = 16
_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")


def _bad(msg, param="tools", code="invalid_tool_catalog", status=400, diag=None):
    e = Invalid(msg, code, status)
    e.param = param
    if diag is not None:
        e.diag = diag
    raise e


def _prop(msg="Invalid or mismatched model proposal.", diag=None):
    _bad(msg, "output", "invalid_tool_proposal", 502, diag=diag)


def _string(v, limit, param, *, empty=False):
    if type(v) is not str or (not empty and not v) or "\x00" in v:
        _bad("Expected bounded text.", param)
    try:
        size = len(v.encode("utf-8"))
    except UnicodeError:
        _bad("Invalid Unicode.", param)
    if size > limit:
        _bad(
            "Text exceeds the supported byte budget.",
            param,
            "context_length_exceeded",
            413,
        )
    return v


def _dump(v, limit, param):
    try:
        raw = json.dumps(
            v,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (ValueError, RecursionError, OverflowError, TypeError):
        _bad("Expected bounded JSON.", param)
    return _string(raw, limit, param)


def _keys(obj, allowed, required, param):
    if (
        type(obj) is not dict
        or obj.keys() - set(allowed)
        or not set(required) <= obj.keys()
    ):
        _bad("Unexpected or missing declaration field.", param)


def _seg(v, param):
    if type(v) is not str or not _NAME.fullmatch(v):
        _bad("Expected an unambiguous tool name segment.", param)
    return v


def _perm(values):
    if values is None or isinstance(values, (str, bytes)):
        _bad("Require a local collection of exact tool names.", "policy")
    try:
        vals = frozenset(values)
    except (TypeError, ValueError):
        _bad("Invalid local tool allowlist.", "policy")
    for name in vals:
        if (
            type(name) is not str
            or not all(_NAME.fullmatch(s) for s in name.split("."))
            or name.count(".") > 1
        ):
            _bad("Invalid or wildcard local tool permission.", "policy")
    return vals


def _digest(value):
    return hashlib.sha256(compact(value).encode("utf8")).hexdigest()


# No supplied grammar, regex, Python or shell is evaluated. Only these exact
# productions are understood. Unsupported grammars never degrade to free text.
_CODEMODES = {
    (
        "start: pragma_source | plain_source\npragma_source: PRAGMA_LINE NEWLINE SOURCE\n"
        "plain_source: SOURCE\n\nPRAGMA_LINE: /[ \\t]*\\/\\/ @exec:[^\\r\\n]*/\n"
        "NEWLINE: /\\r?\\n/\nSOURCE: /[\\s\\S]+/"
    ),
}


def _grammar(fmt, param):
    if fmt is None or fmt == {"type": "text"}:
        return lambda text: True
    _keys(
        fmt, ("type", "syntax", "definition"), ("type", "syntax", "definition"), param
    )
    definition = _string(fmt["definition"], 16384, param)
    if fmt["type"] != "grammar":
        _bad("Unknown custom tool format.", param, "unsupported_tool_format")
    definition = definition.replace("\r\n", "\n").strip()
    if fmt["syntax"] == "lark":
        # The exact single SOURCE alternative accepts any nonempty source.
        # Match the complete grammar, not just a suggestively named rule.
        if definition in _CODEMODES or definition in {
            r"start: /[\s\S]+/",
            r"start: /(?s:.+)/",
            r"start: /(.|\n)+/",
        }:
            return lambda text: bool(text)
        if definition.startswith("start: "):
            try:
                literal = json.loads(definition[7:])
            except ValueError:
                literal = None
            if type(literal) is str:
                return lambda text: text == literal
    _bad(
        "This custom grammar has no validated local recognizer.",
        param,
        "unsupported_tool_format",
    )


def _function(schema, strict, param):
    """Do not normalize away optional properties, silently weaken strict, or resolve URIs."""
    if type(schema) is not dict or schema.get("type") != "object":
        _bad("Function parameters must declare an object.", param, "unsupported_schema")
    if _has_encrypted_keyword(schema):
        _bad(
            "This tool requires a protected argument contract not supported by this route.",
            param,
            "unsupported_protected_tool_schema",
        )
    if strict is True:
        try:
            compiled = compile_schema(schema)
        except StrictSchemaError as exc:
            _bad(str(exc), param, "unsupported_schema", diag=exc.diag)
        except (ValueError, TypeError, RecursionError):
            _bad(
                "Invalid or unsupported strict function schema.",
                param,
                "unsupported_schema",
            )
        return compiled.validate_value
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError

    permitted = {
        "type",
        "description",
        "title",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "const",
        "anyOf",
        "oneOf",
        "allOf",
        "maximum",
        "minimum",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "maxLength",
        "minLength",
        "maxItems",
        "minItems",
        "default",
        "pattern",
        "format",
    }
    budget = [256]

    def inspect(node, depth):
        budget[0] -= 1
        # Undocumented client protection annotations have no negotiated opaque
        # transport here. In particular, never strip them and forward plaintext.
        if type(node) is dict and "encrypted" in node:
            _bad(
                "This tool requires a protected argument contract not supported by this route.",
                param,
                "unsupported_protected_tool_schema",
            )
        if (
            depth > 16
            or budget[0] < 0
            or type(node) is not dict
            or node.keys() - permitted
        ):
            _bad(
                "Unsupported function schema keyword, depth, or size.",
                param,
                "unsupported_schema",
            )
        if "pattern" in node:
            _check_safe_regex(
                node["pattern"], lambda msg: _bad(msg, param, "unsupported_schema")
            )
        if "format" in node:
            fmt = node["format"]
            if type(fmt) is not str or not _FORMAT.fullmatch(fmt):
                _bad("Unsupported schema format.", param, "unsupported_schema")
        props = node.get("properties", {})
        if type(props) is not dict or len(props) > 100:
            _bad("Invalid function property map.", param, "unsupported_schema")
        for child in props.values():
            inspect(child, depth + 1)
        if "items" in node:
            inspect(node["items"], depth + 1)
        if type(node.get("additionalProperties", True)) is not bool:
            inspect(node["additionalProperties"], depth + 1)
        for comb in ("anyOf", "oneOf", "allOf"):
            if comb in node:
                alts = node[comb]
                if type(alts) is not list or not 1 <= len(alts) <= 8:
                    _bad("Unsupported schema alternatives.", param, "unsupported_schema")
                for child in alts:
                    inspect(child, depth + 1)

    try:
        inspect(schema, 0)
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
    except (SchemaError, TypeError, RecursionError):
        _bad("Malformed function schema.", param, "unsupported_schema")

    def validate(value):
        # Bound potential validator work even for arrays with nested anyOf.
        pending, count = [(value, 0)], 0
        while pending:
            obj, depth = pending.pop()
            count += 1
            if count > 4096 or depth > 24:
                raise ValueError("Arguments exceed structural limits.")
            if type(obj) in (dict, list):
                pending.extend(
                    (x, depth + 1) for x in (obj.values() if type(obj) is dict else obj)
                )
        if type(value) is not dict or not validator.is_valid(value):
            raise ValueError("Arguments do not satisfy the declared schema.")

    return validate


@dataclass(frozen=True)
class Tool:
    ref: str
    namespace: tuple[str, ...]
    name: str
    kind: str
    sources: tuple[str, ...]
    wire_json: str
    namespace_description: str
    validate: object = field(compare=False, repr=False)
    deferred: bool = False
    asynchronous: bool = False
    allowed_callers: tuple[str, ...] = ("direct",)
    output_schema: str | None = None

    @property
    def qualified_name(self):
        return ".".join((*self.namespace, self.name))

    def public(self):
        if self.deferred or "direct" not in self.allowed_callers:
            return None
        out = dict(
            json.loads(self.wire_json),
            tool_ref=self.ref,
            namespace=list(self.namespace),
        )
        if self.namespace_description:
            out["namespace_description"] = self.namespace_description
        return out


@dataclass(frozen=True)
class Catalog:
    catalog_id: str
    entries: tuple[Tool, ...]
    choice: str
    parallel: bool
    parallel_safe: frozenset[str]
    excluded: tuple[str, ...]

    def public(self):
        return [value for entry in self.entries if (value := entry.public()) is not None]


def _invocation(entry, param):
    for key in ("async", "defer_loading"):
        if key in entry and type(entry[key]) is not bool:
            _bad("Expected boolean tool invocation metadata.", param)
    callers = entry.get("allowed_callers")
    if callers is None:
        callers = ["direct"]
    if (
        type(callers) is not list
        or not 1 <= len(callers) <= 2
        or len(set(callers)) != len(callers)
        or any(value not in ("direct", "programmatic") for value in callers)
    ):
        _bad("Invalid tool invocation context.", param)
    schema = entry.get("output_schema")
    if schema is not None:
        if type(schema) is not dict:
            _bad("Expected an output JSON Schema object.", param)
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError

        try:
            _dump(schema, 32_768, param)
            Draft202012Validator.check_schema(schema)
        except (SchemaError, ValueError, TypeError, RecursionError):
            _bad("Invalid output JSON Schema.", param, "unsupported_schema")
        schema = _dump(schema, 32_768, param)
    return (
        entry.get("defer_loading", False),
        entry.get("async", False),
        tuple(sorted(callers)),
        schema,
    )


def build_catalog(body, *, allowed=(), parallel_safe=()):
    """Merge top-level + the current additional_tools snapshot; never union removed history.

    Input snapshots reset only the input source. Repeated declarations across current
    sources must be equivalent. Mutation deltas/new contract forms are rejected rather
    than guessed. A qualified allowlist filters model-visible names (see .excluded).
    """
    allow = _perm(allowed)
    parallel_safe = _perm(parallel_safe) & allow
    if type(body) is not dict:
        _bad("Expected a Responses body.")
    top = body.get("tools", [])
    rows = body.get("input", [])
    if type(rows) is str:
        rows = []
    if type(rows) is not list or len(rows) > 2048:
        _bad("Invalid or too many input items.", "input")
    additional = []
    for row in rows:
        if type(row) is dict and row.get("type") == "additional_tools":
            _keys(
                row,
                ("type", "id", "role", "tools"),
                ("tools", "type"),
                "input.additional_tools",
            )
            if "role" in row and row["role"] != "developer":
                _bad(
                    "Unsupported declaration role on the additional_tools carrier.",
                    "input.additional_tools.role",
                )
            if type(row["tools"]) is not list or len(row["tools"]) > MAX_TOOLS:
                _bad("Invalid additional tool snapshot.", "input.additional_tools")
            additional = row["tools"]
    if type(top) is not list or len(top) > MAX_TOOLS:
        _bad("Invalid top-level tool list.")
    _dump([top, additional], MAX_CATALOG_BYTES, "tools")
    named, seen_ns, visits = {}, {}, [0]

    def visit(entry, ns, desc, src, param):
        visits[0] += 1
        if visits[0] > 2 * MAX_TOOLS + 32 or type(entry) is not dict:
            _bad("Invalid or excessive tool entries.", param)
        kind = entry.get("type")
        name = _seg(entry.get("name"), param)
        path = (*ns, name)
        description = _string(
            entry.get("description", ""), 64 * 1024, param, empty=True
        )
        if kind == "namespace":
            _keys(
                entry,
                ("type", "name", "description", "tools"),
                ("type", "name", "tools"),
                param,
            )
            children = entry["tools"]
            if (
                ns
                or type(children) is not list
                or len(children) > MAX_TOOLS
                or path in named
            ):
                _bad("Invalid, colliding, or unsupported nested namespace.", param)
            if path in seen_ns and seen_ns[path] != description:
                _bad("Conflicting namespace declarations.", param)
            seen_ns[path] = description
            for child in children:
                visit(child, path, description, src, param)
            return
        if kind not in ("function", "custom") or path in seen_ns:
            _bad(
                "Unsupported client tool type or collision.", param, "unsupported_tool"
            )
        params = ("parameters", "strict", "output_schema") if kind == "function" else ("format",)
        _keys(
            entry,
            (
                "type",
                "name",
                "description",
                "allowed_callers",
                "async",
                "defer_loading",
                *params,
            ),
            ("type", "name"),
            param,
        )
        invocation = _invocation(entry, param)
        raw = _dump(entry, 98_304, param)
        if path in named:
            old, old_src, _ = named[path]
            if old != raw:
                _bad(
                    "Conflicting definitions for one qualified tool name.",
                    param,
                    "tool_catalog_conflict",
                )
            old_src.add(src)
        else:
            named[path] = raw, {src}, desc

    for source, entries, param in (
        ("tools", top, "tools"),
        ("additional_tools", additional, "input.additional_tools"),
    ):
        for row in entries:
            visit(row, (), "", source, param)
    if len(named) > MAX_TOOLS:
        _bad("Too many distinct tools.")
    result, excluded = [], []
    for path in sorted(named):
        title = ".".join(path)
        if title not in allow:
            excluded.append(title)
            continue
        raw, sources, ns_desc = named[path]
        entry = json.loads(raw)
        kind = entry["type"]
        if kind == "custom":
            check = _grammar(entry.get("format"), "tools.format")
        else:
            strict = entry.get("strict")
            if strict is not None and type(strict) is not bool:
                _bad("strict must be boolean or null.", "tools.strict")
            schema = entry.get("parameters")
            if schema is None:
                schema = {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                }
            _dump(schema, 32_768, "tools.parameters")
            check = _function(schema, strict, "tools.parameters")
        invocation = _invocation(entry, "tools")
        result.append(
            Tool(
                f"t{len(result) + 1:02d}",
                path[:-1],
                path[-1],
                kind,
                tuple(sorted(sources)),
                raw,
                ns_desc,
                check,
                *invocation,
            )
        )

    # Do not reveal names removed by the latest snapshot in model-facing hints.
    parallel_safe = parallel_safe.intersection(tool.qualified_name for tool in result)
    choice = body.get("tool_choice", "auto" if result else "none")
    if type(choice) is dict:
        _keys(choice, ("type", "name", "namespace"), ("type", "name"), "tool_choice")
        name = _seg(choice["name"], "tool_choice")
        namespace = (
            (_seg(choice["namespace"], "tool_choice"),) if "namespace" in choice else ()
        )
        match = next(
            (
                e
                for e in result
                if not e.deferred
                and "direct" in e.allowed_callers
                and (e.kind, e.namespace, e.name)
                == (choice["type"], namespace, name)
            ),
            None,
        )
        if not match:
            _bad(
                "Forced tool not declared or not permitted.",
                "tool_choice",
                "tool_not_allowed",
                403,
            )
        choice = match.ref
    elif type(choice) is not str or choice not in ("auto", "none", "required"):
        _bad("Unsupported tool selection.", "tool_choice")
    if choice == "required" and not result:
        _bad(
            "No eligible tool for required selection.",
            "tool_choice",
            "tool_not_allowed",
            403,
        )
    parallel = body.get("parallel_tool_calls", True)
    if type(parallel) is not bool:
        _bad("Expected boolean parallel_tool_calls.", "parallel_tool_calls")
    identity = [
        [[*p], named[p][0], named[p][2], sorted(named[p][1])] for p in sorted(named)
    ]
    snapshot = _digest(
        [identity, sorted(allow), choice, parallel, sorted(parallel_safe)]
    )
    return Catalog(
        "catalog_" + snapshot,
        tuple(result),
        choice,
        parallel,
        parallel_safe,
        tuple(excluded),
    )


def parse_proposal_with_message(
    raw_text, *, request_id, catalog, allow_fenced=False
) -> tuple[str | None, tuple[dict, ...]]:
    """Return (optional_message, validated_actions), or (None, ()) for permitted ordinary replies.

    Caller must verify the authenticated upstream receipt before calling. IDs, journal
    writes, result bindings, and SSE output are owned by the caller, not the model.
    """
    if (
        not isinstance(catalog, Catalog)
        or type(request_id) is not str
        or not _ID.fullmatch(request_id)
        or type(allow_fenced) is not bool
    ):
        raise ValueError("Missing verified local proposal context.")
    if type(raw_text) is not str:
        _prop()
    # A marker quoted in an ordinary paragraph or Markdown fence cannot create an action
    # unless single-fenced extraction is explicitly opted in (and even then, zero surrounding prose).
    candidate = raw_text
    if allow_fenced and not re.match(r"^\s*\{", raw_text):
        extracted = _extract_single_fenced_json(raw_text)
        if extracted is not None:
            candidate = extracted
    hint = bool(re.match(r"^\s*\{", candidate))
    value = None
    if hint:
        try:
            if len(raw_text.encode("utf-8")) > MAX_PROPOSAL_BYTES:
                if MARKER in candidate:
                    _prop("Tool proposal exceeds output budget.")
            else:
                value = json.loads(
                    candidate,
                    object_pairs_hook=_pairs,
                    parse_int=_bounded_int,
                    parse_float=lambda n: float(_finite_number(n)),
                    parse_constant=lambda _n: _prop("Expected finite JSON numbers."),
                )
        except (Invalid, UnicodeError, ValueError, RecursionError):
            if MARKER in candidate:
                _prop("Malformed JSON tool proposal.")
    if type(value) is not dict or value.get("type") != MARKER:
        if catalog.choice not in ("none", "auto"):
            _prop("A required tool proposal was not provided.")
        return None, ()
    if catalog.choice == "none":
        _prop("Tool choice none forbids all actions.")
    keys = set(value)
    if (
        not {"type", "request_id", "catalog_id", "actions"} <= keys
        or keys - {"type", "request_id", "catalog_id", "actions", "message"}
        or value["request_id"] != request_id
        or value["catalog_id"] != catalog.catalog_id
    ):
        _prop()
    message = None
    if "message" in value:
        message = value["message"]
        if type(message) is not str or not message.strip() or "\x00" in message:
            _prop("Invalid assistant message in tool proposal.")
        try:
            if len(message.encode("utf-8")) > MAX_PROPOSAL_BYTES:
                _prop("Assistant message in tool proposal exceeds output budget.")
        except UnicodeError:
            _prop("Invalid assistant message in tool proposal.")
    actions = value["actions"]
    if (
        type(actions) is not list
        or not 1 <= len(actions) <= MAX_ACTIONS
        or (len(actions) > 1 and not catalog.parallel)
    ):
        _prop("Invalid number of proposed actions.")
    lookup = {
        entry.ref: entry
        for entry in catalog.entries
        if not entry.deferred and "direct" in entry.allowed_callers
    }
    validated = []
    for action in actions:
        if type(action) is not dict or type(action.get("tool_ref")) is not str:
            _prop()
        entry = lookup.get(action["tool_ref"])
        if (
            not entry
            or action.get("kind") != entry.kind
            or catalog.choice not in ("auto", "required", entry.ref)
        ):
            _prop("Proposed tool is not eligible for this response.")
        if len(actions) > 1 and entry.qualified_name not in catalog.parallel_safe:
            _prop("Batch may contain a write or nonparallel tool; propose it alone.")
        key = "arguments" if entry.kind == "function" else "input"
        if set(action) != {"tool_ref", "kind", key}:
            _prop()
        arg = action[key]
        try:
            if entry.kind == "function":
                if type(arg) is not dict:
                    _prop("Expected arguments as JSON object.")
                arg = _dump(arg, MAX_ACTION_BYTES, "output")
                entry.validate(json.loads(arg))
            else:
                _string(arg, MAX_ACTION_BYTES, "output", empty=True)
                if not entry.validate(arg):
                    _prop("Input does not satisfy the custom grammar.")
        except StrictSchemaError as exc:
            _prop(str(exc), diag=exc.diag)
        except (ValueError, RecursionError, OverflowError, UnicodeError):
            _prop("Input does not match the declared schema, format, or size.")
        validated.append(
            dict(
                tool_ref=entry.ref,
                kind=entry.kind,
                name=entry.name,
                namespace=entry.namespace,
                **{key: arg},
            )
        )
    return message, tuple(validated)


def parse_proposal(raw_text, *, request_id, catalog, allow_fenced=False):
    """Return an all-or-nothing tuple of validated intents, () for permitted ordinary replies.

    Caller must verify the authenticated upstream receipt before calling. IDs, journal
    writes, result bindings, and SSE output are owned by the caller, not the model.
    """
    _, actions = parse_proposal_with_message(
        raw_text, request_id=request_id, catalog=catalog, allow_fenced=allow_fenced
    )
    return actions
