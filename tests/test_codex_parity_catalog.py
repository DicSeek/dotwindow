"""Isolated protocol tests. All tool proposals here are inert data."""

import copy
import json
import unittest

from windowbridge.api.tool_catalog import (
    MARKER,
    MAX_PROPOSAL_BYTES,
    build_catalog,
    parse_proposal,
)
from windowbridge.responses_protocol import Invalid


def function(name="read", strict=True):
    return {
        "type": "function",
        "name": name,
        "description": "fixture",
        "strict": strict,
        "parameters": {
            "type": "object",
            "properties": {"n": {"type": "integer", "minimum": 1, "maximum": 8}},
            "required": ["n"],
            "additionalProperties": False,
        },
    }


def custom(name="put", fmt=None):
    return {
        "type": "custom",
        "name": name,
        "description": "fixture",
        **({"format": fmt} if fmt else {}),
    }


def namespace(name, *entries):
    return {
        "type": "namespace",
        "name": name,
        "description": name,
        "tools": list(entries),
    }


def extra(*entries):
    return {"type": "additional_tools", "tools": list(entries)}


def make(
    body=None,
    allowed=("alpha.read", "beta.read", "put"),
    parallel_safe=("alpha.read", "beta.read"),
):
    if body is None:
        body = {
            "tools": [custom()],
            "input": [
                extra(namespace("alpha", function()), namespace("beta", function()))
            ],
        }
    return build_catalog(body, allowed=allowed, parallel_safe=parallel_safe)


def proposals(catalog, paths, **overrides):
    by_path = {e.qualified_name: e for e in catalog.entries}
    actions = []
    for path, payload in paths:
        e = by_path[path]
        actions.append(
            {
                "tool_ref": e.ref,
                "kind": e.kind,
                "arguments" if e.kind == "function" else "input": payload,
            }
        )
    return json.dumps(
        dict(
            {
                "type": MARKER,
                "catalog_id": catalog.catalog_id,
                "request_id": "r1",
                "actions": actions,
            },
            **overrides,
        ),
        ensure_ascii=False,
    )


def parse(catalog, raw):
    return parse_proposal(raw, request_id="r1", catalog=catalog)


class CatalogFixture(unittest.TestCase):
    def test_merged_declarations_have_structural_identity_and_sources(self):
        ns = namespace("alpha", function())
        c = make({"tools": [ns], "input": [extra(ns, namespace("beta", function()))]})
        a, b = c.entries
        self.assertEqual(
            (a.namespace, a.name, b.namespace), (("alpha",), "read", ("beta",))
        )
        self.assertNotEqual(a.ref, b.ref)
        self.assertEqual(set(a.sources), {"additional_tools", "tools"})
        raw = proposals(c, [("beta.read", {"n": 2}), ("alpha.read", {"n": 1})])
        intents = parse(c, raw)
        self.assertEqual(
            tuple(i["namespace"] for i in intents), (("beta",), ("alpha",))
        )
        self.assertEqual(intents[1]["arguments"], '{"n":1}')

    def test_removed_snapshot_never_leaks_old_tools_or_names(self):
        c = make(
            {
                "input": [
                    extra(namespace("alpha", function("read"))),
                    extra(namespace("beta", function("read"))),
                ]
            }
        )
        self.assertEqual([e.qualified_name for e in c.entries], ["beta.read"])
        self.assertEqual(c.parallel_safe, {"beta.read"})
        self.assertEqual(
            make({"tools": [custom()], "input": [extra(function()), extra()]})
            .entries[0]
            .qualified_name,
            "put",
        )

    def test_allowlist_intersection_is_exact_never_client_claim(self):
        c = make(
            {
                "tools": [function("read"), custom("put")],
                "client_metadata": {"allow": "read"},
            },
            allowed=["put"],
        )
        self.assertEqual([e.name for e in c.entries], ["put"])
        self.assertEqual(c.excluded, ("read",))
        for allow in (["*"], ["alpha.*"], "put", ["alpha..x"], ["x.y.z"], None):
            with self.subTest(allow=allow), self.assertRaises(Invalid):
                make({}, allowed=allow)

    def test_conflicts_rejected_even_if_tool_not_enabled(self):
        for entries in (
            [function(), custom("read")],
            [function(), dict(function(), strict=False)],
            [
                namespace("alpha", function()),
                dict(namespace("alpha", function()), description="changed"),
            ],
            [custom("put"), namespace("put", function())],
        ):
            with self.subTest(entries=entries), self.assertRaises(Invalid):
                make({"tools": entries}, allowed=[])

    def test_unknown_fields_and_shape_fail_closed(self):
        for body in (
            {"tools": [{"type": "shell", "name": "sh"}]},
            {"tools": [dict(function(), execution="always")]},
            {"input": [dict(extra(custom()), operation="append")]},
            {"input": [dict(extra(custom()), role="user")]},
            {"tools": [namespace("x", namespace("y", function()))]},
            {"tools": [function("a.b")]},
            {"tools": [1]},
            {"tools": [], "parallel_tool_calls": 1},
        ):
            with self.subTest(body=body), self.assertRaises(Invalid):
                make(body)

    def test_declared_schema_and_display_snapshots_do_not_mutate(self):
        spec = function(strict=False)
        c = make({"tools": [spec]}, allowed=["read"])
        sig = c.catalog_id
        spec["parameters"]["properties"] = {}
        p = c.public()
        p[0]["parameters"]["properties"]["n"] = {"type": "string"}
        self.assertEqual(c.catalog_id, sig)
        self.assertEqual(
            c.public()[0]["parameters"]["properties"]["n"]["type"], "integer"
        )
        self.assertEqual(
            parse(c, proposals(c, [("read", {"n": 1})]))[0]["arguments"], '{"n":1}'
        )

    def test_catalog_fingerprint_binds_name_kind_schema_source_policy(self):
        c = make({"tools": [function()]}, allowed=["read"])
        for b, a in (
            ({"tools": [function(strict=False)]}, ["read"]),
            ({"input": [extra(function())]}, ["read"]),
            ({"tools": [function()]}, []),
            ({"tools": [function()], "parallel_tool_calls": False}, ["read"]),
        ):
            other = make(b, allowed=a)
            self.assertNotEqual(other.catalog_id, c.catalog_id)
            with self.assertRaises(Invalid):
                parse(other, proposals(c, [("read", {"n": 1})]))

    def test_malformed_proposal_or_conflicting_id_is_not_a_call(self):
        c = make()
        raw = proposals(c, [("alpha.read", {"n": 1})])
        for text in (
            raw.replace('"r1"', '"r2"'),
            raw.replace('"n": 1', '"n": 1, "n": 2'),
            raw.replace('"actions":', '"unexpected": 1, "actions":'),
            raw[:-1],
            raw.replace('"tool_ref":', '"call_id": "caller_set", "tool_ref":'),
            raw.replace('"function"', '"custom"'),
            raw.replace('"arguments":', '"input":'),
            raw.replace('"type":', '"type":'),
        ):
            if text == raw:
                continue
            with self.subTest(text=text[:60]), self.assertRaises(Invalid) as err:
                parse(c, text)
            self.assertEqual(err.exception.status, 502)

    def test_whole_batch_or_nothing_parallel_reads_only(self):
        c = make()
        for paths in (
            [("alpha.read", {"n": 2}), ("beta.read", {"n": 99})],
            [("alpha.read", {"n": 1}), ("put", "data")],
            [("alpha.read", {"n": 1})] * 17,
        ):
            with self.subTest(paths=paths), self.assertRaises(Invalid):
                parse(c, proposals(c, paths))
        serial = make(
            {"tools": [namespace("alpha", function())], "parallel_tool_calls": False}
        )
        with self.assertRaises(Invalid):
            parse(serial, proposals(serial, [("alpha.read", {"n": 1})] * 2))

    def test_none_required_auto_forced(self):
        base = {"tools": [function(), custom()]}
        for choice, plain in (
            ("auto", True),
            ("none", True),
            ("required", False),
            ({"type": "function", "name": "read"}, False),
        ):
            c = make(dict(base, tool_choice=choice), allowed=["put", "read"])
            if plain:
                self.assertEqual(parse(c, "plain answer"), ())
            else:
                with self.assertRaises(Invalid):
                    parse(c, "plain answer")
            if choice == "none" or isinstance(choice, dict):
                with self.assertRaises(Invalid):
                    parse(c, proposals(c, [("put", "data")]))
        c = make(
            {
                "tools": [namespace("a", function())],
                "tool_choice": {"type": "function", "name": "read", "namespace": "a"},
            },
            allowed=["a.read"],
        )
        self.assertEqual(
            parse(c, proposals(c, [("a.read", {"n": 3})]))[0]["name"], "read"
        )
        with self.assertRaises(Invalid) as err:
            make(
                dict(base, tool_choice={"type": "custom", "name": "put"}),
                allowed=["read"],
            )
        self.assertEqual(err.exception.status, 403)

    def test_custom_text_preserves_all_code_points_and_line_endings(self):
        c = make()
        val = '行一\r\n***\n"漢字" \\😸\t '
        self.assertEqual(
            parse(c, proposals(c, [("put", val)]))[0]["input"].encode(), val.encode()
        )
        for invalid in ("x\x00", "🙂" * 20000):
            with self.assertRaises(Invalid):
                parse(c, proposals(c, [("put", invalid)]))

    def test_strict_and_optional_schema(self):
        c = make({"tools": [function()]}, allowed=["read"])
        for args in ({"n": False}, {"n": 0}, {"n": 1, "x": 2}, {}, [], '{"n":2}'):
            with self.subTest(args=args), self.assertRaises(Invalid):
                parse(c, proposals(c, [("read", args)]))
        spec = function(strict=False)
        spec["parameters"]["required"] = []
        c = make({"tools": [spec]}, allowed=["read"])
        self.assertEqual(parse(c, proposals(c, [("read", {})]))[0]["arguments"], "{}")
        with self.assertRaises(Invalid):
            make({"tools": [dict(spec, strict=True)]}, allowed=["read"])
        for schema in (
            {"type": "object", "$ref": "https://invalid.invalid"},
            {
                "type": "object",
                "properties": {"n": {"type": "string", "pattern": "(a)?a+"}},
            },
        ):
            with self.assertRaises(Invalid):
                make({"tools": [dict(spec, parameters=schema)]}, allowed=["read"])

    def test_protected_argument_annotation_never_converts_to_plaintext(self):
        spec = function(strict=False)
        spec["parameters"]["properties"]["n"]["encrypted"] = True
        with self.assertRaises(Invalid) as err:
            make({"tools": [spec]}, allowed=["read"])
        self.assertEqual(err.exception.code, "unsupported_protected_tool_schema")
        # A literal property named encrypted is distinct from a schema keyword.
        schema = {
            "type": "object",
            "properties": {"encrypted": {"type": "boolean"}},
            "required": ["encrypted"],
        }
        c = make(
            {"tools": [dict(function(strict=False), parameters=schema)]},
            allowed=["read"],
        )
        self.assertEqual(
            parse(c, proposals(c, [("read", {"encrypted": False})]))[0]["arguments"],
            '{"encrypted":false}',
        )

    def test_known_exact_grammar_recognizers_not_parser_execution(self):
        fmt = {"type": "grammar", "syntax": "lark", "definition": 'start: "HELLO"'}
        c = make({"tools": [custom(fmt=fmt)]}, allowed=["put"])
        self.assertEqual(
            parse(c, proposals(c, [("put", "HELLO")]))[0]["input"], "HELLO"
        )
        with self.assertRaises(Invalid):
            parse(c, proposals(c, [("put", "OTHER")]))
        for other in (
            dict(fmt, definition='start: "HELLO"\n%import common.WS'),
            dict(fmt, syntax="regex"),
            {"type": "unknown"},
        ):
            with self.assertRaises(Invalid):
                make({"tools": [custom(fmt=other)]}, allowed=["put"])
        text = make({"tools": [custom(fmt={"type": "text"})]}, allowed=["put"])
        self.assertEqual(parse(text, proposals(text, [("put", "")]))[0]["input"], "")

    def test_observed_stock_windows_cli_exec_grammar(self):
        # Actual isolated CLI 0.179.0-alpha.5.1, recorded by separate client probe.
        definition = (
            "\nstart: pragma_source | plain_source\npragma_source: PRAGMA_LINE NEWLINE SOURCE\n"
            "plain_source: SOURCE\n\nPRAGMA_LINE: /[ \\t]*\\/\\/ @exec:[^\\r\\n]*/\n"
            "NEWLINE: /\\r?\\n/\nSOURCE: /[\\s\\S]+/\n"
        )
        fmt = {"type": "grammar", "syntax": "lark", "definition": definition}
        snap = dict(
            extra(namespace("functions", custom("exec", fmt))),
            role="developer",
            id="fixture",
        )
        c = make({"input": [snap]}, allowed=["functions.exec"])
        raw = "/* synthetic fixture: not executable here */\n'中文';\n"
        self.assertEqual(
            parse(c, proposals(c, [("functions.exec", raw)]))[0]["input"], raw
        )
        with self.assertRaises(Invalid):
            parse(c, proposals(c, [("functions.exec", "")]))
        mutated = copy.deepcopy(snap)
        mutated["tools"][0]["tools"][0]["format"]["definition"] += (
            "\n%import common.WS\n"
        )
        with self.assertRaises(Invalid):
            make({"input": [mutated]}, allowed=["functions.exec"])

    def test_numbers_are_not_silently_rounded_to_fit_a_schema(self):
        c = make()
        raw = proposals(c, [("alpha.read", {"n": 1})])
        for number in ["1.0000000000000001", "1e9999", "9" * 101, "NaN", "Infinity"]:
            with self.subTest(number=number), self.assertRaises(Invalid):
                parse(c, raw.replace('"n": 1', '"n": ' + number))

    def test_only_dedicated_complete_json_is_action(self):
        c = make()
        raw = proposals(c, [("put", "abc")])
        for decorated in (
            f"Example: {raw}",
            f"\x60\x60\x60json\n{raw}\n\x60\x60\x60",
            json.dumps({"tool_output": json.loads(raw)}),
        ):
            self.assertEqual(parse(c, decorated), ())
        with self.assertRaises(Invalid):
            parse(
                c, '{"type":"' + MARKER + '","pad":"' + "x" * MAX_PROPOSAL_BYTES + '"}'
            )

    def test_source_digest_changes_on_snapshot_update_but_repeated_current_is_stable(
        self,
    ):
        c = make(
            {"input": [extra(function()), extra(custom("read"))]}, allowed=["read"]
        )
        self.assertEqual(c.entries[0].kind, "custom")
        same = make({"input": [extra(custom("read"))]}, allowed=["read"])
        self.assertEqual(c.catalog_id, same.catalog_id)
        bad = copy.deepcopy(function())
        bad["description"] = "x" * 300000
        with self.assertRaises(Invalid):
            make({"tools": [bad]})


if __name__ == "__main__":
    unittest.main()
