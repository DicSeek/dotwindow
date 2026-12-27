import copy
import json
import unittest

from windowbridge.api.tool_catalog import build_catalog
from windowbridge.api.tools import _decls
from windowbridge.responses_advanced import parse_advanced
from windowbridge.responses_protocol import Invalid
from windowbridge.responses_schema import (
    DRAFT_2020_12,
    MAX_DEPTH,
    SchemaError,
    compile_schema,
)
from windowbridge.responses_sdk import parse_sdk


def obj(props, **extra):
    schema = {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }
    schema.update(extra)
    return schema


def ref_chain(levels):
    defs = {
        f"D{index}": (
            {"type": "string"}
            if index == levels - 1
            else {"$ref": f"#/$defs/D{index + 1}"}
        )
        for index in range(levels)
    }
    return obj({"v": {"$ref": "#/$defs/D0"}}, **{"$defs": defs})


class AcceptedKeywordTests(unittest.TestCase):
    def test_safe_draft_2020_12_keywords_compile_and_validate(self):
        schema = obj(
            {
                "name": {
                    "type": "string",
                    "pattern": "^[a-z][a-z0-9-]{0,15}$",
                    "format": "hostname",
                    "default": "example",
                    "examples": ["a", "b-c"],
                    "$comment": "bounded annotation",
                    "deprecated": True,
                    "readOnly": False,
                    "writeOnly": False,
                },
                "qty": {"type": "number", "multipleOf": 0.5},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "uniqueItems": True,
                },
                "choice": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
            },
            **{
                "$schema": DRAFT_2020_12,
                "minProperties": 4,
                "maxProperties": 4,
            },
        )
        checker = compile_schema(schema)
        value = {
            "name": "abc-1",
            "qty": 1.5,
            "tags": ["x", "y"],
            "choice": "z",
        }
        self.assertEqual(checker.validate_text(json.dumps(value)), value)
        self.assertIs(checker.validate_value(value), value)
        alternate = {**value, "qty": 2.0, "choice": 7}
        self.assertEqual(checker.validate_text(json.dumps(alternate)), alternate)

        for bad, keyword in (
            ({**value, "name": "INVALID!"}, "pattern"),
            ({**value, "qty": 0.75}, "multipleOf"),
            ({**value, "tags": ["x", "x"]}, "uniqueItems"),
            ({**value, "choice": []}, "oneOf"),
        ):
            with self.subTest(keyword=keyword), self.assertRaises(SchemaError) as ctx:
                checker.validate_value(bad)
            self.assertEqual(ctx.exception.reason, "validation_failed")
            self.assertEqual(ctx.exception.keyword, keyword)

    def test_format_is_annotation_only(self):
        for fmt in (
            "date",
            "date-time",
            "time",
            "uuid",
            "email",
            "ipv4",
            "ipv6",
            "uri",
            "hostname",
        ):
            with self.subTest(format=fmt):
                compile_schema(obj({"v": {"type": "string", "format": fmt}}))
        checker = compile_schema(obj({"email": {"type": "string", "format": "email"}}))
        self.assertEqual(
            checker.validate_text('{"email":"not an email"}'),
            {"email": "not an email"},
        )

    def test_default_examples_and_flags_are_bounded_annotations(self):
        schema = obj(
            {
                "v": {
                    "type": "string",
                    "default": {"nested": [1, 2.5, None, True]},
                    "examples": ["example"] * 8,
                    "deprecated": False,
                    "readOnly": True,
                    "writeOnly": True,
                }
            }
        )
        checker = compile_schema(schema)
        self.assertEqual(checker.validate_text('{"v":"ok"}'), {"v": "ok"})

    def test_min_and_max_properties_validate_objects(self):
        checker = compile_schema(obj({}, minProperties=1, maxProperties=2))
        with self.assertRaises(SchemaError) as ctx:
            checker.validate_text("{}")
        self.assertEqual(ctx.exception.keyword, "minProperties")
        checker = compile_schema(
            obj({"a": {"type": "string"}, "b": {"type": "string"}}, maxProperties=1)
        )
        with self.assertRaises(SchemaError) as ctx:
            checker.validate_text('{"a":"x","b":"y"}')
        self.assertEqual(ctx.exception.keyword, "maxProperties")

    def test_expansion_depth_twenty_is_accepted(self):
        compile_schema(ref_chain(19))


class RejectedKeywordTests(unittest.TestCase):
    def compile_error(self, schema):
        with self.assertRaises(SchemaError) as ctx:
            compile_schema(schema)
        return ctx.exception

    def test_unsafe_patterns_are_rejected(self):
        unsafe = (
            r"(a)\1",
            r"(?=a)a",
            r"(?<=a)a",
            r"(a+)+$",
            r"(?:a+)+$",
            r"(a{1,2}){1,2}",
            r"a+a+",
            "a" * 300,
            "a{300}",
        )
        for pattern in unsafe:
            with self.subTest(pattern=pattern):
                exc = self.compile_error(
                    obj({"v": {"type": "string", "pattern": pattern}})
                )
                self.assertEqual(exc.reason, "invalid_pattern")
                self.assertEqual(exc.path, "$.properties.v")
                self.assertEqual(exc.keyword, "pattern")
                self.assertNotIn(pattern, str(exc))

    def test_pattern_type_and_placement(self):
        exc = self.compile_error(obj({"v": {"type": "integer", "pattern": "^a$"}}))
        self.assertEqual((exc.reason, exc.keyword), ("unsupported_keyword", "pattern"))
        exc = self.compile_error(obj({"v": {"type": "string", "pattern": 1}}))
        self.assertEqual((exc.reason, exc.keyword), ("invalid_type", "pattern"))

    def test_non_allowlisted_formats_are_rejected(self):
        for fmt in ("credit-card", "regex", "uri-reference", "", "EMAIL", 7, None):
            with self.subTest(format=fmt):
                exc = self.compile_error(
                    obj({"v": {"type": "string", "format": fmt}})
                )
                self.assertEqual(exc.reason, "invalid_format")
                self.assertEqual(exc.path, "$.properties.v")
                self.assertEqual(exc.keyword, "format")

    def test_schema_uri_is_exact_and_root_only(self):
        for uri in (
            "http://json-schema.org/draft/2020-12/schema",
            "https://json-schema.org/draft/2019-09/schema",
            "https://json-schema.org/draft/2020-12/schema#",
            "",
            7,
            None,
        ):
            with self.subTest(uri=uri):
                exc = self.compile_error(
                    obj({"v": {"type": "string"}}, **{"$schema": uri})
                )
                self.assertIn(exc.reason, ("invalid_format", "invalid_type"))
                self.assertEqual(exc.keyword, "$schema")
        for schema in (
            obj({"v": {"type": "string", "$schema": DRAFT_2020_12}}),
            obj(
                {"v": {"type": "string"}},
                **{
                    "$defs": {
                        "D": {"type": "string", "$schema": DRAFT_2020_12}
                    }
                },
            ),
        ):
            exc = self.compile_error(schema)
            self.assertEqual(exc.reason, "unsupported_keyword")
            self.assertEqual(exc.keyword, "$schema")

    def test_external_and_forbidden_refs_are_rejected(self):
        for ref in (
            "https://example.invalid/schema",
            "file:///hidden",
            "#/definitions/X",
            "#/$defs/",
            "#/$defs/bad/name",
            "#/$defs/Missing",
            "/relative",
            "",
            42,
        ):
            with self.subTest(ref=ref):
                exc = self.compile_error(obj({"v": {"$ref": ref}}))
                self.assertIn(exc.reason, ("invalid_ref", "invalid_type"))
                self.assertEqual(exc.keyword, "$ref")
        exc = self.compile_error(
            obj({"v": {"$ref": "#/$defs/A", "minimum": 1}}, **{"$defs": {"A": {"type": "string"}}})
        )
        self.assertEqual(exc.reason, "unsupported_keyword")
        self.assertEqual(exc.keyword, "minimum")

    def test_forbidden_draft_keywords_are_rejected(self):
        forbidden = (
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
        )
        for keyword in forbidden:
            with self.subTest(keyword=keyword):
                exc = self.compile_error(
                    obj({"v": {"type": "string", keyword: "x"}})
                )
                self.assertEqual(exc.reason, "unsupported_keyword")
                self.assertEqual(exc.path, "$.properties.v")
                self.assertEqual(exc.keyword, keyword)

    def test_cyclic_defs_and_depth_budget(self):
        for defs in (
            {"A": {"$ref": "#/$defs/A"}},
            {"A": {"$ref": "#/$defs/B"}, "B": {"$ref": "#/$defs/A"}},
        ):
            with self.subTest(defs=defs):
                exc = self.compile_error(
                    obj({"v": {"$ref": "#/$defs/A"}}, **{"$defs": defs})
                )
                self.assertEqual(exc.reason, "cyclic_ref")
                self.assertEqual(exc.keyword, "$ref")
        exc = self.compile_error(ref_chain(25))
        self.assertEqual(exc.reason, "depth_exceeded")

    def test_open_objects_remain_strict(self):
        base = obj({"v": {"type": "string"}})
        mutations = (
            ("additionalProperties", True, "open_object", "additionalProperties"),
            ("required", [], "open_object", "required"),
            ("required", ["v", "extra"], "open_object", "required"),
            ("required", ["v", "v"], "invalid_type", "required"),
            ("additionalProperties", 0, "open_object", "additionalProperties"),
        )
        for key, value, reason, keyword in mutations:
            schema = copy.deepcopy(base)
            schema[key] = value
            with self.subTest(key=key, value=value):
                exc = self.compile_error(schema)
                self.assertEqual(exc.reason, reason)
                self.assertEqual(exc.keyword, keyword)
        schema = copy.deepcopy(base)
        del schema["additionalProperties"]
        exc = self.compile_error(schema)
        self.assertEqual((exc.reason, exc.keyword), ("open_object", "additionalProperties"))
        nested = obj(
            {
                "nested": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": True,
                }
            }
        )
        exc = self.compile_error(nested)
        self.assertEqual(exc.reason, "open_object")
        self.assertEqual(exc.path, "$.properties.nested")
        self.assertEqual(
            self.compile_error(
                obj({"v": {"type": "string", "properties": {}}})
            ).reason,
            "unsupported_keyword",
        )

    def test_keyword_value_types_and_placements(self):
        for value in (True, 0, -1, "0.5"):
            with self.subTest(multipleOf=value):
                exc = self.compile_error(
                    obj({"v": {"type": "number", "multipleOf": value}})
                )
                self.assertEqual(exc.reason, "invalid_type")
                self.assertEqual(exc.keyword, "multipleOf")
        for value in (float("nan"), float("inf")):
            exc = self.compile_error(
                obj({"v": {"type": "number", "multipleOf": value}})
            )
            self.assertEqual(exc.reason, "non_finite_number")

        exc = self.compile_error(
            obj({"v": {"type": "array", "items": {"type": "string"}, "uniqueItems": 1}})
        )
        self.assertEqual((exc.reason, exc.keyword), ("invalid_type", "uniqueItems"))
        exc = self.compile_error(
            obj({"v": {"type": "string", "uniqueItems": True}})
        )
        self.assertEqual((exc.reason, exc.keyword), ("unsupported_keyword", "uniqueItems"))

        for value in (-1, True, "1", 1_000_001):
            exc = self.compile_error(
                obj(
                    {
                        "a": {"type": "string"},
                    },
                    minProperties=value,
                )
            )
            self.assertEqual(exc.keyword, "minProperties")
            self.assertIn(exc.reason, ("invalid_type", "size_exceeded"))
        exc = self.compile_error(
            obj({"v": {"type": "string", "minProperties": 0}})
        )
        self.assertEqual((exc.reason, exc.keyword), ("unsupported_keyword", "minProperties"))
        exc = self.compile_error(
            obj({"v": {"type": "string", "maxProperties": 0}})
        )
        self.assertEqual((exc.reason, exc.keyword), ("unsupported_keyword", "maxProperties"))

        for flag in ("deprecated", "readOnly", "writeOnly"):
            with self.subTest(flag=flag):
                exc = self.compile_error(
                    obj({"v": {"type": "string", flag: 1}})
                )
                self.assertEqual((exc.reason, exc.keyword), ("invalid_type", flag))

        for comment in (1, "x" * 4097):
            with self.subTest(comment_type=type(comment).__name__):
                exc = self.compile_error(
                    obj({"v": {"type": "string", "$comment": comment}})
                )
                self.assertIn(exc.reason, ("invalid_type", "size_exceeded"))
                self.assertEqual(exc.keyword, "$comment")

        exc = self.compile_error(
            obj({"v": {"type": "string", "examples": "nope"}})
        )
        self.assertEqual((exc.reason, exc.keyword), ("invalid_type", "examples"))
        exc = self.compile_error(
            obj({"v": {"type": "string", "examples": ["x"] * 9}})
        )
        self.assertEqual((exc.reason, exc.keyword), ("size_exceeded", "examples"))
        exc = self.compile_error(obj({"v": {"type": "string", "oneOf": []}}))
        self.assertEqual((exc.reason, exc.keyword), ("invalid_type", "oneOf"))
        exc = self.compile_error(
            obj({"v": {"type": "string", "oneOf": [{"type": "string"}] * 9}})
        )
        self.assertEqual((exc.reason, exc.keyword), ("size_exceeded", "oneOf"))

    def test_default_and_examples_are_checked_by_tree(self):
        too_deep = 0
        for _ in range(MAX_DEPTH + 2):
            too_deep = [too_deep]
        exc = self.compile_error(
            obj({"v": {"type": "string", "default": too_deep}})
        )
        self.assertEqual(exc.reason, "depth_exceeded")
        exc = self.compile_error(
            obj({"v": {"type": "string", "examples": [float("nan")]}})
        )
        self.assertEqual(exc.reason, "non_finite_number")

    def test_schema_byte_limit(self):
        exc = self.compile_error(
            obj({"v": {"type": "string", "description": "x" * 40_000}})
        )
        self.assertEqual(exc.reason, "size_exceeded")


class DiagnosticLeakTests(unittest.TestCase):
    def compile_error(self, schema):
        with self.assertRaises(SchemaError) as ctx:
            compile_schema(schema)
        return ctx.exception

    def test_diag_is_compact_metadata_only_and_safe(self):
        exc = self.compile_error(
            obj(
                {
                    "SECRET KEY": {
                        "type": "string",
                        "pattern": r"(?=TOP_SECRET_PATTERN)a",
                    }
                }
            )
        )
        self.assertEqual(exc.reason, "invalid_pattern")
        self.assertEqual(exc.path, "$.properties.<key>")
        self.assertEqual(exc.keyword, "pattern")
        self.assertEqual(
            exc.diag,
            {
                "reason": "invalid_pattern",
                "path": "$.properties.<key>",
                "keyword": "pattern",
            },
        )
        self.assertEqual(exc.diag(), dict(exc.diag))
        self.assertNotIn("SECRET", str(exc))
        self.assertNotIn("SECRET", repr(exc.diag))
        self.assertNotIn("TOP_SECRET_PATTERN", str(exc))
        self.assertIn("Unsupported or invalid strict JSON Schema at $.properties.<key>", str(exc))
        self.assertIn("keyword 'pattern'", str(exc))
        self.assertIn("reason=invalid_pattern", str(exc))

        original = exc.diag
        original["reason"] = "tampered"
        self.assertEqual(exc.diag["reason"], exc.reason)

    def test_schema_diagnostics_never_echo_unknown_content(self):
        cases = (
            (
                obj({"v": {"type": "string", "TOP_SECRET_KEYWORD": "TOP_SECRET_VALUE"}}),
                "unsupported_keyword",
                "<other>",
            ),
            (
                obj({"v": {"type": "string", "format": "TOP_SECRET_FORMAT"}}),
                "invalid_format",
                "format",
            ),
            (
                obj({"v": {"$ref": "https://TOP_SECRET_HOST/schema"}}),
                "invalid_ref",
                "$ref",
            ),
            (
                obj(
                    {"v": {"type": "string"}},
                    **{"$schema": "https://TOP_SECRET_HOST/schema"},
                ),
                "invalid_format",
                "$schema",
            ),
        )
        for schema, reason, keyword in cases:
            with self.subTest(reason=reason):
                exc = self.compile_error(schema)
                self.assertEqual(exc.reason, reason)
                self.assertEqual(exc.keyword, keyword)
                self.assertEqual(exc.path, "$.properties.v" if keyword != "$schema" else "$")
                self.assertNotIn("TOP_SECRET", str(exc))
                self.assertNotIn("TOP_SECRET", repr(exc.diag))

    def test_validate_text_reports_path_and_keyword_without_payload(self):
        checker = compile_schema(
            obj({"password": {"type": "string", "pattern": "^[a-z]+$"}})
        )
        secret = "TOP_SECRET_PAYLOAD_42"
        with self.assertRaises(SchemaError) as ctx:
            checker.validate_text(json.dumps({"password": secret}))
        exc = ctx.exception
        self.assertEqual(exc.reason, "validation_failed")
        self.assertEqual(exc.path, "$.password")
        self.assertEqual(exc.keyword, "pattern")
        self.assertEqual(str(exc), "JSON value at $.password failed 'pattern' constraint.")
        self.assertNotIn(secret, str(exc))
        self.assertNotIn(secret, repr(exc.diag))

        checker = compile_schema(
            obj({"password": {"type": "string", "minLength": 50}})
        )
        with self.assertRaises(SchemaError) as ctx:
            checker.validate_text('{"password":"SHORT_SECRET"}')
        exc = ctx.exception
        self.assertEqual(exc.reason, "validation_failed")
        self.assertEqual(exc.path, "$.password")
        self.assertEqual(exc.keyword, "minLength")
        self.assertNotIn("SHORT_SECRET", str(exc))
        self.assertNotIn("50", str(exc))

        checker = compile_schema(
            obj({"count": {"type": "integer", "minimum": 987654321}})
        )
        with self.assertRaises(SchemaError) as ctx:
            checker.validate_text('{"count":3}')
        exc = ctx.exception
        self.assertEqual(exc.path, "$.count")
        self.assertEqual(exc.keyword, "minimum")
        self.assertNotIn("987654321", str(exc))
        self.assertNotIn("987654321", repr(exc.diag))

        checker = compile_schema(obj({"password": {"type": "string"}}))
        with self.assertRaises(SchemaError) as ctx:
            checker.validate_text('{"password":987654321}')
        exc = ctx.exception
        self.assertEqual(exc.path, "$.password")
        self.assertEqual(exc.keyword, "type")
        self.assertNotIn("987654321", str(exc))

    def test_validate_text_sanitizes_unsafe_instance_keys(self):
        checker = compile_schema(obj({"TOP SECRET KEY": {"type": "string"}}))
        with self.assertRaises(SchemaError) as ctx:
            checker.validate_text('{"TOP SECRET KEY":987654321}')
        exc = ctx.exception
        self.assertEqual(exc.reason, "validation_failed")
        self.assertEqual(exc.path, "$.<key>")
        self.assertEqual(exc.keyword, "type")
        self.assertNotIn("TOP SECRET KEY", str(exc))
        self.assertNotIn("987654321", str(exc))
        self.assertIn("$.<key>", str(exc))
        self.assertIn("'type'", str(exc))

        checker = compile_schema(obj({}))
        with self.assertRaises(SchemaError) as ctx:
            checker.validate_text('{"TOP SECRET KEY":"TOP SECRET VALUE"}')
        exc = ctx.exception
        self.assertEqual(exc.path, "$")
        self.assertEqual(exc.keyword, "additionalProperties")
        self.assertNotIn("TOP SECRET", str(exc))

    def test_validate_text_invalid_json_and_duplicate_keys_do_not_leak(self):
        checker = compile_schema(obj({"password": {"type": "string"}}))
        cases = (
            ('{"password":"TOP_SECRET_VALUE"', "invalid_json"),
            ('{"password":"TOP_SECRET_VALUE"} trailing', "invalid_json"),
            (
                '{"password":"TOP_SECRET_VALUE","password":"SECOND_SECRET"}',
                "duplicate_key",
            ),
            ('{"password":"TOP_SECRET_VALUE","n":NaN}', "non_finite_number"),
        )
        for raw, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(SchemaError) as ctx:
                checker.validate_text(raw)
            exc = ctx.exception
            self.assertEqual(exc.reason, reason)
            self.assertNotIn("TOP_SECRET_VALUE", str(exc))
            self.assertNotIn("SECOND_SECRET", str(exc))
            self.assertNotIn("TOP_SECRET_VALUE", repr(exc.diag))

    def test_validate_value_reports_safe_diagnostics_without_payload(self):
        checker = compile_schema(
            obj({"password": {"type": "string", "pattern": "^[a-z]+$"}})
        )
        secret = "TOP_SECRET_PAYLOAD_99"
        with self.assertRaises(SchemaError) as ctx:
            checker.validate_value({"password": secret})
        exc = ctx.exception
        self.assertEqual(exc.reason, "validation_failed")
        self.assertEqual(exc.path, "$.password")
        self.assertEqual(exc.keyword, "pattern")
        self.assertNotIn(secret, str(exc))
        self.assertNotIn(secret, repr(exc.diag))

        for value, reason in (
            ({"password": float("nan")}, "non_finite_number"),
            ({"password": object()}, "invalid_type"),
        ):
            with self.subTest(reason=reason), self.assertRaises(SchemaError) as ctx:
                checker.validate_value(value)
            self.assertEqual(ctx.exception.reason, reason)
            self.assertNotIn("object at", str(ctx.exception))

    def test_callers_preserve_safe_message_and_diag(self):
        bad = obj({"v": {"type": "string", "format": "TOP_SECRET_FORMAT"}})
        tool = {"type": "function", "name": "f", "strict": True, "parameters": bad}
        callers = (
            (
                "sdk",
                lambda: parse_sdk(
                    {
                        "model": "dot-window",
                        "input": "hi",
                        "text": {
                            "format": {
                                "type": "json_schema",
                                "name": "x",
                                "strict": True,
                                "schema": bad,
                            }
                        },
                    },
                    advanced=True,
                ),
            ),
            (
                "advanced",
                lambda: parse_advanced(
                    {"model": "dot-window", "input": "hi", "tools": [tool]},
                    {"f"},
                ),
            ),
            (
                "catalog",
                lambda: build_catalog(
                    {"tools": [tool], "input": []}, allowed=["f"]
                ),
            ),
            (
                "tools",
                lambda: _decls([tool], {"f"}, False),
            ),
        )
        for name, caller in callers:
            with self.subTest(caller=name), self.assertRaises(Invalid) as ctx:
                caller()
            exc = ctx.exception
            self.assertEqual(exc.code, "unsupported_schema")
            self.assertIn("$.properties.v", str(exc))
            self.assertIn("keyword 'format'", str(exc))
            self.assertIn("reason=invalid_format", str(exc))
            self.assertNotIn("TOP_SECRET_FORMAT", str(exc))
            self.assertEqual(
                getattr(exc, "diag", None),
                {
                    "reason": "invalid_format",
                    "path": "$.properties.v",
                    "keyword": "format",
                },
            )


if __name__ == "__main__":
    unittest.main()
