"""Strict, offline-only schemas for the optional advanced API profile.

No URI resolution: approved simple local definitions are expanded under an
explicit work budget before the established Draft 2020-12 validator runs.
"""

import json
import math
import re
from decimal import Decimal
from fractions import Fraction

from .safe_regex import check_safe_regex


MAX_SCHEMA = 32_768
MAX_JSON = 262_144
MAX_EXPANDED = 256
MAX_NODES = 4096
MAX_DEPTH = 32
MAX_EXPANSION_DEPTH = 20
MAX_ANNOTATION_CHARS = 4096
MAX_EXAMPLES = 8
MAX_BOUND = 1_000_000
MAX_COUNT = 100
MAX_PATH_CHARS = 256
DRAFT_2020_12 = "https://json-schema.org/draft/2020-12/schema"

_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_PATH_SEGMENT = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
_TYPES = {"null", "boolean", "integer", "number", "string", "array", "object"}
_KEYWORDS = frozenset(
    {
        "$schema",
        "$defs",
        "$ref",
        "$comment",
        "type",
        "title",
        "description",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "const",
        "anyOf",
        "oneOf",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "default",
        "examples",
        "deprecated",
        "readOnly",
        "writeOnly",
        "multipleOf",
        "uniqueItems",
        "format",
        "pattern",
        "minProperties",
        "maxProperties",
    }
)
_FORBIDDEN_KEYWORDS = frozenset(
    {
        "$dynamicRef",
        "$dynamicAnchor",
        "$recursiveRef",
        "$recursiveAnchor",
        "$id",
        "$anchor",
        "$vocabulary",
        "definitions",
        "patternProperties",
        "not",
        "if",
        "then",
        "else",
        "allOf",
        "dependentSchemas",
        "dependentRequired",
        "unevaluatedProperties",
        "unevaluatedItems",
        "contains",
        "propertyNames",
        "contentEncoding",
        "contentMediaType",
        "contentSchema",
    }
)
_SAFE_KEYWORDS = _KEYWORDS | _FORBIDDEN_KEYWORDS
_SAFE_FORMATS = frozenset(
    {
        "date",
        "date-time",
        "time",
        "uuid",
        "email",
        "ipv4",
        "ipv6",
        "uri",
        "hostname",
    }
)
_REASONS = frozenset(
    {
        "unsupported_keyword",
        "invalid_ref",
        "cyclic_ref",
        "open_object",
        "invalid_type",
        "budget_exceeded",
        "depth_exceeded",
        "duplicate_key",
        "non_finite_number",
        "size_exceeded",
        "validation_failed",
        "invalid_pattern",
        "invalid_format",
        "dependency_missing",
        "invalid_json",
    }
)
_REF_SIBLINGS = frozenset({"$ref", "title", "description", "$comment"})


class _Diagnostic(dict):
    """Metadata-only diagnostic mapping that may also be called like a method."""

    def __call__(self):
        return dict(self)


def _parse_path(path):
    if not path.startswith("$"):
        return ("<key>",)
    parts = []
    position = 1
    while position < len(path):
        if path[position] == ".":
            end = position + 1
            while end < len(path) and path[end] not in ".[":
                end += 1
            parts.append(path[position + 1 : end])
            position = end
        elif path[position] == "[":
            end = path.find("]", position + 1)
            if end < 0:
                parts.append("<key>")
                break
            token = path[position + 1 : end]
            parts.append(int(token) if token.isdigit() else token)
            position = end + 1
        else:
            parts.append("<key>")
            break
    return tuple(parts)


def _sanitize_path(path):
    if path is None or path == "$":
        return "$"
    if isinstance(path, str):
        parts = _parse_path(path)
    else:
        try:
            parts = tuple(path)
        except TypeError:
            return "$"
    out = "$"
    for part in parts:
        if type(part) is int and 0 <= part <= 999_999:
            piece = f"[{part}]"
        elif type(part) is str and _PATH_SEGMENT.fullmatch(part):
            piece = "." + part
        else:
            piece = ".<key>"
        if len(out) + len(piece) > MAX_PATH_CHARS:
            return out
        out += piece
    return out


def _sanitize_keyword(keyword):
    if type(keyword) is str and keyword in _SAFE_KEYWORDS:
        return keyword
    return "<other>"


def _schema_message(path, keyword, reason):
    return (
        f"Unsupported or invalid strict JSON Schema at {_sanitize_path(path)} "
        f"(keyword '{_sanitize_keyword(keyword)}', reason={reason})."
    )


class SchemaError(ValueError):
    """Invalid, unsupported, oversized, or nonconforming input."""

    def __init__(
        self,
        message="Unsupported or invalid strict JSON Schema.",
        *,
        reason="invalid_json",
        path="$",
        keyword="<other>",
    ):
        if reason not in _REASONS:
            raise ValueError("Unsupported SchemaError reason.")
        if type(message) is not str or not message:
            message = "Unsupported or invalid strict JSON Schema."
        super().__init__(message)
        self.reason = reason
        self.path = _sanitize_path(path)
        self.keyword = _sanitize_keyword(keyword)
        self._diag = _Diagnostic(
            reason=self.reason, path=self.path, keyword=self.keyword
        )

    @property
    def diag(self):
        return _Diagnostic(self._diag)


def _bad(reason="invalid_type", path=(), keyword="<other>"):
    raise SchemaError(
        _schema_message(path, keyword, reason),
        reason=reason,
        path=path,
        keyword=keyword,
    )


def _bad_value(reason, path=(), keyword="<other>"):
    safe_path = _sanitize_path(path)
    safe_keyword = _sanitize_keyword(keyword)
    if reason == "validation_failed":
        message = f"JSON value at {safe_path} failed '{safe_keyword}' constraint."
    else:
        message = (
            f"Invalid JSON value at {safe_path} "
            f"(keyword '{safe_keyword}', reason={reason})."
        )
    raise SchemaError(message, reason=reason, path=path, keyword=keyword)


def _tree_bad(reason, path, keyword, schema):
    if schema:
        _bad(reason, path, keyword)
    _bad_value(reason, path, keyword)


def _pairs(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            _bad_value("duplicate_key", ())
        out[k] = v
    return out


def _finite_number(s):
    if len(s) > 100:
        _bad_value("size_exceeded", ())
    try:
        d = Decimal(s)
    except (ArithmeticError, ValueError):
        _bad_value("invalid_json", ())
    if not d.is_finite() or abs(d.as_tuple().exponent) > 400:
        _bad_value("non_finite_number", ())
    try:
        finite = math.isfinite(float(d))
    except (OverflowError, ValueError):
        finite = False
    if not finite:
        _bad_value("non_finite_number", ())
    if Decimal(str(float(d))) != d:
        _bad_value("invalid_json", ())
    return d


def _bounded_int(s):
    if len(s) > 100:
        _bad_value("size_exceeded", ())
    try:
        return int(s)
    except ValueError:
        _bad_value("invalid_json", ())


def _load(raw, *, schema=False):
    try:
        return json.loads(
            raw,
            object_pairs_hook=_pairs,
            parse_float=_finite_number,
            parse_int=_bounded_int,
            parse_constant=lambda _: _bad_value("non_finite_number", ()),
        )
    except SchemaError as exc:
        if schema:
            raise SchemaError(
                _schema_message(exc.path, exc.keyword, exc.reason),
                reason=exc.reason,
                path=exc.path,
                keyword=exc.keyword,
            ) from exc
        raise
    except RecursionError as exc:
        message = (
            _schema_message("$", "<other>", "depth_exceeded")
            if schema
            else "Invalid JSON value at $ (keyword '<other>', reason=depth_exceeded)."
        )
        raise SchemaError(
            message,
            reason="depth_exceeded",
            path="$",
            keyword="<other>",
        ) from exc
    except (ValueError, TypeError) as exc:
        raise SchemaError(
            "Invalid JSON value at $ (keyword '<other>', reason=invalid_json).",
            reason="invalid_json",
            path="$",
            keyword="<other>",
        ) from exc


def _tree(value, budget, depth=0, path=(), keyword="<other>", *, schema=False):
    budget[0] -= 1
    if depth > MAX_DEPTH:
        _tree_bad("depth_exceeded", path, keyword, schema)
    if budget[0] < 0:
        _tree_bad("budget_exceeded", path, keyword, schema)
    if type(value) is dict:
        for k, v in value.items():
            if type(k) is not str:
                _tree_bad("invalid_type", path + (k,), keyword, schema)
            try:
                k.encode("utf-8")
            except UnicodeError:
                _tree_bad("invalid_type", path + (k,), keyword, schema)
            _tree(v, budget, depth + 1, path + (k,), keyword, schema=schema)
    elif type(value) is list:
        for index, item in enumerate(value):
            _tree(item, budget, depth + 1, path + (index,), keyword, schema=schema)
    elif type(value) is str:
        # json.loads accepts isolated surrogate escapes; they are not valid UTF-8.
        try:
            value.encode("utf-8")
        except UnicodeError:
            _tree_bad("invalid_type", path, keyword, schema)
    elif type(value) in (int, float, Decimal):
        try:
            finite = math.isfinite(float(value))
        except (OverflowError, ValueError, TypeError):
            finite = False
        if not finite:
            _tree_bad("non_finite_number", path, keyword, schema)
    elif value is not None and type(value) is not bool:
        _tree_bad("invalid_type", path, keyword, schema)


def _json_native(value):
    if isinstance(value, Decimal):
        return float(value)
    if type(value) is dict:
        return {k: _json_native(v) for k, v in value.items()}
    if type(value) is list:
        return [_json_native(v) for v in value]
    return value


def _multiple_of(validator, divisor, instance, schema):
    if not validator.is_type(instance, "number"):
        return
    try:
        if isinstance(instance, Decimal) or isinstance(divisor, Decimal):
            failed = (Fraction(instance) / Fraction(divisor)).denominator != 1
        else:
            failed = instance % divisor != 0
    except (ArithmeticError, TypeError, ValueError):
        try:
            failed = (Fraction(instance) / Fraction(divisor)).denominator != 1
        except (ArithmeticError, TypeError, ValueError):
            failed = True
    if failed:
        from jsonschema.exceptions import ValidationError

        yield ValidationError(
            "JSON number is not a multiple of the declared divisor."
        )


def _check_annotation_value(value, path, keyword):
    _tree(value, [MAX_NODES], path=path, keyword=keyword, schema=True)


def _expand(root):
    if type(root) is not dict:
        _bad("invalid_type", (), "<other>")
    defs = root.get("$defs", {})
    if "$defs" in root:
        if type(defs) is not dict:
            _bad("invalid_type", ("$defs",), "$defs")
        if len(defs) > 64:
            _bad("size_exceeded", ("$defs",), "$defs")
        if not all(type(k) is str and _NAME.fullmatch(k) for k in defs):
            _bad("invalid_type", ("$defs",), "$defs")
    remaining = [MAX_EXPANDED]

    def check_annotations(node, jpath):
        if "$comment" in node:
            comment = node["$comment"]
            if type(comment) is not str:
                _bad("invalid_type", jpath, "$comment")
            if len(comment) > MAX_ANNOTATION_CHARS:
                _bad("size_exceeded", jpath, "$comment")
        for text_keyword in ("title", "description"):
            if text_keyword in node and type(node[text_keyword]) is not str:
                _bad("invalid_type", jpath, text_keyword)

    def visit(s, refs=(), jpath=(), depth=0):
        remaining[0] -= 1
        if depth > MAX_EXPANSION_DEPTH:
            _bad("depth_exceeded", jpath, "<other>")
        if remaining[0] < 0:
            _bad("budget_exceeded", jpath, "<other>")
        if type(s) is not dict:
            _bad("invalid_type", jpath, "<other>")
        for key in s:
            if type(key) is not str or key not in _KEYWORDS:
                _bad("unsupported_keyword", jpath, key)
        if "$schema" in s:
            if depth != 0 or refs:
                _bad("unsupported_keyword", jpath, "$schema")
            uri = s["$schema"]
            if type(uri) is not str:
                _bad("invalid_type", jpath, "$schema")
            if uri != DRAFT_2020_12:
                _bad("invalid_format", jpath, "$schema")
        if "$defs" in s and depth != 0:
            _bad("unsupported_keyword", jpath, "$defs")
        check_annotations(s, jpath)
        if "$ref" in s:
            for key in s:
                if key not in _REF_SIBLINGS:
                    _bad("unsupported_keyword", jpath, key)
            ref = s["$ref"]
            if type(ref) is not str:
                _bad("invalid_type", jpath, "$ref")
            if not ref.startswith("#/$defs/"):
                _bad("invalid_ref", jpath, "$ref")
            name = ref[8:]
            if not _NAME.fullmatch(name) or name not in defs:
                _bad("invalid_ref", jpath, "$ref")
            if name in refs:
                _bad("cyclic_ref", jpath, "$ref")
            return visit(defs[name], (*refs, name), jpath, depth + 1)
        if "type" in s:
            typ = s["type"]
            if type(typ) is str:
                types = [typ]
            elif type(typ) is list:
                types = typ
            else:
                _bad("invalid_type", jpath, "type")
            if (
                not 1 <= len(types) <= 2
                or not all(type(t) is str and t in _TYPES for t in types)
                or len(set(types)) != len(types)
                or (len(types) == 2 and "null" not in types)
            ):
                _bad("invalid_type", jpath, "type")
        else:
            types = []
        if not types and "anyOf" not in s and "oneOf" not in s:
            _bad("invalid_type", jpath, "type")
        result = {k: v for k, v in s.items() if k != "$defs"}
        for flag in ("deprecated", "readOnly", "writeOnly"):
            if flag in s and type(s[flag]) is not bool:
                _bad("invalid_type", jpath, flag)
        for numeric in (
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
        ):
            if numeric in s:
                number = s[numeric]
                if type(number) is bool or type(number) not in (int, float, Decimal):
                    _bad("invalid_type", jpath, numeric)
                try:
                    finite = math.isfinite(float(number))
                except (OverflowError, ValueError, TypeError):
                    finite = False
                if not finite:
                    _bad("non_finite_number", jpath, numeric)
        if "multipleOf" in s:
            number = s["multipleOf"]
            if type(number) is bool or type(number) not in (int, float, Decimal):
                _bad("invalid_type", jpath, "multipleOf")
            try:
                finite = math.isfinite(float(number))
            except (OverflowError, ValueError, TypeError):
                finite = False
            if not finite:
                _bad("non_finite_number", jpath, "multipleOf")
            if number <= 0:
                _bad("invalid_type", jpath, "multipleOf")
        for integer in (
            "minLength",
            "maxLength",
            "minItems",
            "maxItems",
            "minProperties",
            "maxProperties",
        ):
            if integer in s:
                bound = s[integer]
                if type(bound) is not int or bound < 0:
                    _bad("invalid_type", jpath, integer)
                if bound > MAX_BOUND:
                    _bad("size_exceeded", jpath, integer)
        for object_keyword in ("minProperties", "maxProperties"):
            if object_keyword in s and "object" not in types:
                _bad("unsupported_keyword", jpath, object_keyword)
        if "uniqueItems" in s:
            if type(s["uniqueItems"]) is not bool:
                _bad("invalid_type", jpath, "uniqueItems")
            if "array" not in types:
                _bad("unsupported_keyword", jpath, "uniqueItems")
        if "format" in s:
            fmt = s["format"]
            if type(fmt) is not str or fmt not in _SAFE_FORMATS:
                _bad("invalid_format", jpath, "format")
        if "pattern" in s:
            if "string" not in types:
                _bad("unsupported_keyword", jpath, "pattern")
            pattern = s["pattern"]
            if type(pattern) is not str:
                _bad("invalid_type", jpath, "pattern")
            try:
                check_safe_regex(
                    pattern,
                    lambda _message: _bad(
                        "invalid_pattern", jpath, "pattern"
                    ),
                )
            except SchemaError:
                raise
            except (re.error, ArithmeticError, ValueError, TypeError, RecursionError):
                _bad("invalid_pattern", jpath, "pattern")
        if "default" in s:
            _check_annotation_value(
                s["default"], (*jpath, "default"), "default"
            )
        if "examples" in s:
            examples = s["examples"]
            if type(examples) is not list:
                _bad("invalid_type", jpath, "examples")
            if len(examples) > MAX_EXAMPLES:
                _bad("size_exceeded", jpath, "examples")
            for index, item in enumerate(examples):
                _check_annotation_value(
                    item, (*jpath, "examples", index), "examples"
                )
        if "enum" in s:
            values = s["enum"]
            if type(values) is not list:
                _bad("invalid_type", jpath, "enum")
            if not 1 <= len(values) <= MAX_COUNT:
                _bad(
                    "size_exceeded" if len(values) > MAX_COUNT else "invalid_type",
                    jpath,
                    "enum",
                )
            if any(type(item) in (dict, list) for item in values):
                _bad("invalid_type", jpath, "enum")
        if "const" in s and type(s["const"]) in (dict, list):
            _bad("invalid_type", jpath, "const")
        if "object" in types:
            props = s.get("properties")
            req = s.get("required")
            if "properties" not in s:
                _bad("open_object", jpath, "properties")
            if type(props) is not dict or not all(type(k) is str for k in props):
                _bad("invalid_type", jpath, "properties")
            if len(props) > MAX_COUNT:
                _bad("size_exceeded", jpath, "properties")
            if "required" not in s:
                _bad("open_object", jpath, "required")
            if type(req) is not list or not all(type(k) is str for k in req):
                _bad("invalid_type", jpath, "required")
            if len(req) > MAX_COUNT:
                _bad("size_exceeded", jpath, "required")
            if len(set(req)) != len(req):
                _bad("invalid_type", jpath, "required")
            if "additionalProperties" not in s:
                _bad("open_object", jpath, "additionalProperties")
            if s["additionalProperties"] is not False:
                _bad("open_object", jpath, "additionalProperties")
            if set(req) != set(props):
                _bad("open_object", jpath, "required")
            result["properties"] = {
                name: visit(value, refs, (*jpath, "properties", name), depth + 1)
                for name, value in props.items()
            }
        elif {"properties", "required", "additionalProperties"} & s.keys():
            for key in ("properties", "required", "additionalProperties"):
                if key in s:
                    _bad("unsupported_keyword", jpath, key)
        if "array" in types:
            if "items" not in s:
                _bad("invalid_type", jpath, "items")
            result["items"] = visit(
                s["items"], refs, (*jpath, "items"), depth + 1
            )
        elif "items" in s:
            _bad("unsupported_keyword", jpath, "items")
        for combiner in ("anyOf", "oneOf"):
            if combiner in s:
                branches = s[combiner]
                if type(branches) is not list:
                    _bad("invalid_type", jpath, combiner)
                if not branches:
                    _bad("invalid_type", jpath, combiner)
                if len(branches) > 8:
                    _bad("size_exceeded", jpath, combiner)
                result[combiner] = [
                    visit(branch, refs, (*jpath, combiner, index), depth + 1)
                    for index, branch in enumerate(branches)
                ]
        return result

    out = visit(root)
    for name, definition in defs.items():
        visit(definition, (name,), ("$defs", name), 1)
    if out.get("type") != "object":
        _bad("invalid_type", (), "type")
    for combiner in ("anyOf", "oneOf"):
        if combiner in out:
            _bad("unsupported_keyword", (), combiner)
    return out


def _draft_schema_error(exc):
    raw_path = tuple(getattr(exc, "path", ()) or ())
    raw_keyword = getattr(exc, "validator", None)
    if (
        raw_path
        and type(raw_path[-1]) is str
        and raw_path[-1] in _SAFE_KEYWORDS
        and (len(raw_path) == 1 or raw_path[-2] not in ("properties", "$defs"))
    ):
        keyword = raw_path[-1]
        path = raw_path[:-1]
    elif type(raw_keyword) is str and raw_keyword in _SAFE_KEYWORDS:
        keyword = raw_keyword
        path = raw_path
    else:
        keyword = "<other>"
        path = raw_path
    return SchemaError(
        _schema_message(path, keyword, "invalid_type"),
        reason="invalid_type",
        path=path,
        keyword=keyword,
    )


class _Compiled:
    def __init__(self, validator):
        self._validator = validator

    def validate_text(self, raw):
        try:
            if not isinstance(raw, str):
                _bad_value("invalid_type", (), "<other>")
            try:
                encoded = raw.encode("utf-8")
            except UnicodeError as exc:
                raise SchemaError(
                    "Invalid JSON value at $ (keyword '<other>', reason=invalid_type).",
                    reason="invalid_type",
                    path="$",
                    keyword="<other>",
                ) from exc
            if len(encoded) > MAX_JSON:
                _bad_value("size_exceeded", (), "<other>")
            parsed = _load(raw)
            _tree(parsed, [MAX_NODES], path=(), keyword="<other>", schema=False)
            error = next(self._validator.iter_errors(parsed), None)
            if error is not None:
                path = tuple(getattr(error, "absolute_path", ()) or ())
                keyword = _sanitize_keyword(getattr(error, "validator", None))
                safe_path = _sanitize_path(path)
                raise SchemaError(
                    f"JSON value at {safe_path} failed '{keyword}' constraint.",
                    reason="validation_failed",
                    path=path,
                    keyword=keyword,
                )
            return _json_native(parsed)
        except SchemaError:
            raise
        except (ArithmeticError, ValueError, TypeError, RecursionError) as exc:
            raise SchemaError(
                "Invalid JSON value at $ (keyword '<other>', reason=invalid_json).",
                reason="invalid_json",
                path="$",
                keyword="<other>",
            ) from exc

    def validate_value(self, value):
        try:
            _tree(value, [MAX_NODES], path=(), keyword="<other>", schema=False)
            raw = json.dumps(
                _json_native(value), ensure_ascii=False, allow_nan=False
            )
            self.validate_text(raw)
            return value
        except SchemaError:
            raise
        except RecursionError as exc:
            raise SchemaError(
                "Invalid JSON value at $ (keyword '<other>', reason=depth_exceeded).",
                reason="depth_exceeded",
                path="$",
                keyword="<other>",
            ) from exc
        except (ArithmeticError, ValueError, TypeError, OverflowError) as exc:
            raise SchemaError(
                "Invalid JSON value at $ (keyword '<other>', reason=invalid_json).",
                reason="invalid_json",
                path="$",
                keyword="<other>",
            ) from exc


def compile_schema(schema_dict):
    """Compile a bounded, closed-object, strict Draft 2020-12 schema."""
    try:
        from jsonschema import Draft202012Validator, validators
        from jsonschema.exceptions import SchemaError as DraftSchemaError
    except ImportError as exc:
        raise SchemaError(
            "The JSON Schema dependency is not installed.",
            reason="dependency_missing",
            path="$",
            keyword="<other>",
        ) from exc
    try:
        if type(schema_dict) is not dict:
            _bad("invalid_type", (), "<other>")
        _tree(schema_dict, [MAX_NODES], path=(), keyword="<other>", schema=True)
        try:
            raw = json.dumps(
                _json_native(schema_dict), ensure_ascii=False, allow_nan=False
            )
        except (ValueError, TypeError, RecursionError, OverflowError) as exc:
            raise SchemaError(
                "Invalid JSON value at $ (keyword '<other>', reason=invalid_json).",
                reason="invalid_json",
                path="$",
                keyword="<other>",
            ) from exc
        try:
            encoded = raw.encode("utf-8")
        except UnicodeError:
            _bad("invalid_type", (), "<other>")
        if len(encoded) > MAX_SCHEMA:
            _bad("size_exceeded", (), "<other>")
        out = _expand(_load(raw, schema=True))
        try:
            Draft202012Validator.check_schema(out)
        except DraftSchemaError as exc:
            raise _draft_schema_error(exc) from exc
        tc = Draft202012Validator.TYPE_CHECKER
        int_orig = tc.is_type
        tc = tc.redefine(
            "integer",
            lambda checker, value: (
                value == value.to_integral_value()
                if isinstance(value, Decimal)
                else int_orig(value, "integer")
            ),
        )
        return _Compiled(
            validators.extend(
                Draft202012Validator,
                type_checker=tc,
                validators={"multipleOf": _multiple_of},
            )(out)
        )
    except SchemaError:
        raise
    except DraftSchemaError as exc:
        raise _draft_schema_error(exc) from exc
    except (
        ValueError,
        TypeError,
        RecursionError,
        ArithmeticError,
    ) as exc:
        raise SchemaError(
            "Unsupported or invalid strict JSON Schema at $ "
            "(keyword '<other>', reason=invalid_json).",
            reason="invalid_json",
            path="$",
            keyword="<other>",
        ) from exc
