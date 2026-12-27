import json
import unittest

from windowbridge.responses_schema import (
    MAX_DEPTH,
    MAX_JSON,
    SchemaError,
    compile_schema,
)


def obj(props):
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


class StrictSchemaTests(unittest.TestCase):
    def test_common_pydantic_nested_model_and_nullable(self):
        schema = obj(
            {
                "customer": {"$ref": "#/$defs/Customer"},
                "tags": {
                    "type": "array",
                    "items": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                },
            }
        )
        schema["$defs"] = {
            "Customer": obj({"name": {"type": "string", "minLength": 2}})
        }
        checker = compile_schema(schema)
        scalar = {"customer": {"name": "Ada"}, "tags": [None, "verified"]}
        self.assertEqual(checker.validate_text(json.dumps(scalar)), scalar)
        self.assertIs(checker.validate_value(scalar), scalar)
        for bad in (
            {"customer": {"name": "A"}, "tags": []},
            {"tags": []},
            {"customer": {"name": "Ada", "extra": 1}, "tags": []},
        ):
            with self.assertRaises(SchemaError):
                checker.validate_value(bad)

    def test_no_coercion_and_nonfinite_are_rejected(self):
        checker = compile_schema(
            obj({"v": {"type": "integer", "minimum": 1, "maximum": 5}})
        )
        self.assertEqual(checker.validate_text('{"v":2.0}'), {"v": 2})
        for raw in (
            '{"v":"2"}',
            '{"v":false}',
            '{"v":0}',
            '{"v":6}',
            '{"v":2.1}',
            '{"v":NaN}',
            '{"v":1e999}',
            '{"v":2,"v":3}',
            '{"v":Infinity}',
            '{"v":true}',
            '{"v":2} trailing',
        ):
            with self.assertRaises(SchemaError):
                checker.validate_text(raw)

    def test_scalar_enum_const_and_numeric_precision(self):
        checker = compile_schema(
            obj(
                {
                    "status": {"type": "string", "enum": ["ok", "no"]},
                    "p": {"type": "number", "maximum": 0.1},
                    "v": {"type": "string", "const": "v1"},
                }
            )
        )
        checker.validate_text('{"status":"ok","p":0.1,"v":"v1"}')
        for src in (
            '{"status":"ok","p":0.10000000000000001,"v":"v1"}',
            '{"status":"maybe","p":0,"v":"v1"}',
        ):
            with self.assertRaises(SchemaError):
                checker.validate_text(src)

    def test_admission_fails_closed(self):
        for s in (
            {"type": "object"},
            {"type": "array", "items": {"type": "string"}},
            obj({"v": {"type": "string", "pattern": "(a+)+$"}}),
            obj({"v": {"type": "string", "pattern": "^a+b?a+b?a+b?c$"}}),
            obj({"v": {"type": "string", "pattern": "(?i:a+)A+"}}),
            obj({"v": {"$ref": "https://example.invalid/schema"}}),
            obj({"v": {"$ref": "file:///hidden"}}),
            obj({"v": {"$ref": "#/$defs/missing"}}),
            obj({"v": {"type": "array"}}),
            obj({"v": {"type": "string", "minLength": -10}}),
            obj({"v": {"type": "string", "oneOf": []}}),
        ):
            with self.assertRaises(SchemaError):
                compile_schema(s)

    def test_local_refs_must_be_acyclic_and_bounded(self):
        s = obj({"v": {"$ref": "#/$defs/L1"}})
        s["$defs"] = {"L1": {"$ref": "#/$defs/L2"}, "L2": {"$ref": "#/$defs/L1"}}
        with self.assertRaises(SchemaError):
            compile_schema(s)
        s["$defs"] = {"L1": {"type": "string"}}
        s["properties"]["v"]["minimum"] = 2
        with self.assertRaises(SchemaError):
            compile_schema(s)

    def test_structural_size_limits(self):
        ch = compile_schema(obj({"v": {"type": "string"}}))
        for bad in (
            '{"v":"' + "x" * MAX_JSON + '"}',
            '{"v":' + "[" * (MAX_DEPTH + 1) + "0" + "]" * (MAX_DEPTH + 1) + "}",
        ):
            with self.assertRaises(SchemaError):
                ch.validate_text(bad)
        s = obj({"v": {"type": "string", "description": "x" * 40_000}})
        with self.assertRaises(SchemaError):
            compile_schema(s)


if __name__ == "__main__":
    unittest.main()
