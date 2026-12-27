"""Parity tests for upgraded tool calling, schemas, agent routing, and text continuations."""

from __future__ import annotations

import base64
import hashlib
import json
import time
import unittest
from types import SimpleNamespace

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QColor, QImage

from windowbridge.api.agent_history import CallJournal
from windowbridge.api.agent_turn import (
    ASTRA,
    AgentConfig,
    DesktopContinuations,
    finish_agent,
    prepare_agent,
)
from windowbridge.api.tool_catalog import (
    build_catalog,
    parse_proposal,
    parse_proposal_with_message,
)
from windowbridge.api.tools import (
    extract_native_images,
    make_tool_scope,
    parse_tools,
    tool_output_items,
    tool_prompt,
)
from windowbridge.children import receipt
from windowbridge.responses_api import Call
from windowbridge.responses_protocol import MODEL, Invalid

SCOPE = make_tool_scope("owner-tools-parity")
BEARER = "B" * 48


def _png_data_url(color="#336699"):
    img = QImage(4, 4, QImage.Format_ARGB32)
    img.fill(QColor(color))
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    raw = bytes(buf.data())
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


class NativeToolsParityTests(unittest.TestCase):
    def test_allow_declared_functions_permits_up_to_64_and_keeps_strict_default(self):
        tool_def = {
            "type": "function",
            "name": "custom_weather_lookup",
            "description": "Look up weather.",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string", "minLength": 1}},
                "required": ["city"],
                "additionalProperties": False,
            },
        }
        body = {
            "model": MODEL,
            "input": "Weather in Tokyo?",
            "tools": [tool_def],
            "tool_choice": "auto",
        }
        with self.assertRaises(Invalid) as ctx:
            parse_tools(body, frozenset(), scope=SCOPE)
        self.assertEqual(ctx.exception.code, "tool_not_allowed")
        self.assertEqual(ctx.exception.status, 403)

        req = parse_tools(body, frozenset(), scope=SCOPE, allow_declared=True)
        self.assertIn("custom_weather_lookup", req.native_tools.schemas)

        many_tools = [
            {
                "type": "function",
                "name": f"fn_{i}",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            }
            for i in range(64)
        ]
        req64 = parse_tools(
            {"model": MODEL, "input": "hi", "tools": many_tools, "tool_choice": "auto"},
            frozenset(),
            scope=SCOPE,
            allow_declared=True,
        )
        self.assertEqual(len(req64.native_tools.schemas), 64)

        too_many = many_tools + [
            {
                "type": "function",
                "name": "fn_64",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            }
        ]
        with self.assertRaises(Invalid):
            parse_tools(
                {"model": MODEL, "input": "hi", "tools": too_many, "tool_choice": "auto"},
                frozenset(),
                scope=SCOPE,
                allow_declared=True,
            )

    def test_loose_schema_keywords_and_redos_or_encrypted_rejection(self):
        schema = {
            "type": "object",
            "properties": {
                "code": {"type": "string", "pattern": "^[A-Z]{2}-[0-9]{2}$", "format": "identifier"},
                "mode": {"const": "fast", "default": "fast"},
                "score": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 10},
                "choice": {
                    "oneOf": [
                        {"type": "string", "minLength": 2},
                        {"type": "integer", "minimum": 1},
                    ]
                },
                "merged": {
                    "allOf": [
                        {"type": "object", "properties": {"a": {"type": "integer"}}},
                        {"type": "object", "properties": {"b": {"type": "string"}}},
                    ]
                },
                "either": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
                "meta": {"type": "object", "additionalProperties": {"type": "string"}},
            },
            "required": ["code", "score", "choice"],
            "additionalProperties": False,
        }
        body = {
            "model": MODEL,
            "input": "check schema",
            "tools": [
                {
                    "type": "function",
                    "name": "validate_item",
                    "strict": False,
                    "parameters": schema,
                }
            ],
            "tool_choice": "auto",
        }
        req = parse_tools(body, frozenset({"validate_item"}), scope=SCOPE)
        call = Call(req.text, request=req)
        good_payload = {
            "type": "dotwindow.function.proposal.v2",
            "request_id": call.id,
            "calls": [
                {
                    "name": "validate_item",
                    "arguments": {
                        "code": "AB-12",
                        "mode": "fast",
                        "score": 5.5,
                        "choice": "ok",
                        "merged": {"a": 1, "b": "x"},
                        "either": True,
                        "meta": {"k": "v"},
                    },
                }
            ],
        }
        items = tool_output_items(call, json.dumps(good_payload))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["type"], "function_call")

        # Pattern violation fails closed.
        bad_payload = json.loads(json.dumps(good_payload))
        bad_payload["calls"][0]["arguments"]["code"] = "bad"
        with self.assertRaises(Invalid) as ctx:
            tool_output_items(call, json.dumps(bad_payload))
        self.assertEqual(ctx.exception.status, 502)

        # Exclusive boundary violation fails closed.
        bad_score = json.loads(json.dumps(good_payload))
        bad_score["calls"][0]["arguments"]["score"] = 0
        with self.assertRaises(Invalid):
            tool_output_items(call, json.dumps(bad_score))

        # ReDoS nested repetition pattern rejected at parse time.
        with self.assertRaises(Invalid):
            parse_tools(
                {
                    "model": MODEL,
                    "input": "x",
                    "tools": [
                        {
                            "type": "function",
                            "name": "evil_pat",
                            "strict": False,
                            "parameters": {
                                "type": "object",
                                "properties": {"s": {"type": "string", "pattern": "^(a+)+$"}},
                            },
                        }
                    ],
                },
                frozenset({"evil_pat"}),
                scope=SCOPE,
            )

        # Encrypted protected schema strictly rejected.
        with self.assertRaises(Invalid):
            parse_tools(
                {
                    "model": MODEL,
                    "input": "x",
                    "tools": [
                        {
                            "type": "function",
                            "name": "secret_fn",
                            "strict": False,
                            "parameters": {"type": "object", "encrypted": True},
                        }
                    ],
                },
                frozenset({"secret_fn"}),
                scope=SCOPE,
            )

    def test_mixed_message_and_tool_call_output_and_hmac_replay(self):
        body = {
            "model": MODEL,
            "input": "Read notes then call lookup.",
            "tools": [
                {
                    "type": "function",
                    "name": "lookup_note",
                    "parameters": {
                        "type": "object",
                        "properties": {"key": {"type": "string"}},
                        "required": ["key"],
                        "additionalProperties": False,
                    },
                }
            ],
            "tool_choice": "auto",
        }
        req = parse_tools(body, frozenset({"lookup_note"}), scope=SCOPE)
        call = Call(req.text, request=req)
        proposal = {
            "type": "dotwindow.function.proposal.v2",
            "request_id": call.id,
            "message": "I will look up that note first.",
            "calls": [{"name": "lookup_note", "arguments": {"key": "alpha"}}],
        }
        items = tool_output_items(call, json.dumps(proposal))
        self.assertEqual([it["type"] for it in items], ["message", "function_call"])
        self.assertEqual(items[0]["content"][0]["text"], "I will look up that note first.")
        fc = items[1]

        # Replaying [user, assistant message, function_call, function_call_output] verifies HMAC call_id!
        replay_body = {
            "model": MODEL,
            "input": [
                {"role": "user", "content": "Read notes then call lookup."},
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "I will look up that note first."}],
                },
                {
                    "type": "function_call",
                    "call_id": fc["call_id"],
                    "name": fc["name"],
                    "arguments": fc["arguments"],
                },
                {
                    "type": "function_call_output",
                    "call_id": fc["call_id"],
                    "output": '{"note":"ok"}',
                },
            ],
            "tools": body["tools"],
            "tool_choice": "auto",
        }
        req2 = parse_tools(replay_body, frozenset({"lookup_note"}), scope=SCOPE)
        self.assertTrue(tool_prompt(req2, "resp_next"))

    def test_fenced_json_extraction_gated_by_allow_fenced(self):
        body = {
            "model": MODEL,
            "input": "Call ping.",
            "tools": [
                {
                    "type": "function",
                    "name": "ping_tool",
                    "parameters": {
                        "type": "object",
                        "properties": {"v": {"type": "string"}},
                        "required": ["v"],
                        "additionalProperties": False,
                    },
                }
            ],
            "tool_choice": "auto",
        }
        req_strict = parse_tools(body, frozenset({"ping_tool"}), scope=SCOPE)
        call_strict = Call(req_strict.text, request=req_strict)
        fenced = "```json\n" + json.dumps(
            {
                "type": "dotwindow.function.proposal.v2",
                "request_id": call_strict.id,
                "calls": [{"name": "ping_tool", "arguments": {"v": "hi"}}],
            }
        ) + "\n```"
        # Strict mode ignores fenced block as ordinary text under tool_choice="auto".
        self.assertIsNone(tool_output_items(call_strict, fenced))

        req_resilient = parse_tools(body, frozenset({"ping_tool"}), scope=SCOPE, allow_fenced=True)
        call_resilient = Call(req_resilient.text, request=req_resilient)
        fenced2 = "```json\n" + json.dumps(
            {
                "type": "dotwindow.function.proposal.v2",
                "request_id": call_resilient.id,
                "calls": [{"name": "ping_tool", "arguments": {"v": "hi"}}],
            }
        ) + "\n```"
        items = tool_output_items(call_resilient, fenced2)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "ping_tool")

        # Surrounding prose is rejected / NOT extracted even when allow_fenced=True.
        self.assertIsNone(tool_output_items(call_resilient, "Here:\n" + fenced2))

    def test_extract_native_images_detail_hints_opt_in(self):
        url = _png_data_url()
        body = {
            "model": MODEL,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Inspect"},
                        {"type": "input_image", "image_url": url, "detail": "high"},
                    ],
                }
            ],
        }
        with self.assertRaises(Invalid):
            extract_native_images(body, chat=False)
        cleaned, photos = extract_native_images(body, chat=False, allow_detail_hints=True)
        self.assertEqual(len(photos), 1)
        marker = cleaned["input"][0]["content"][1]["text"]
        self.assertIn("detail_hint=high", marker)


class ToolCatalogAndAgentParityTests(unittest.TestCase):
    def test_catalog_schemas_encrypted_rejection_and_parse_proposal_with_message(self):
        body = {
            "model": MODEL,
            "input": "run",
            "tools": [
                {
                    "type": "function",
                    "name": "search_docs",
                    "strict": False,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "q": {"type": "string", "pattern": "^[a-z]+$", "format": "slug"},
                            "mode": {
                                "oneOf": [{"const": "a"}, {"const": "b"}],
                                "allOf": [{"type": "string"}],
                            },
                        },
                        "required": ["q"],
                        "additionalProperties": False,
                    },
                }
            ],
            "tool_choice": "auto",
        }
        catalog = build_catalog(body, allowed=("search_docs",))
        search_entry = catalog.entries[0]
        raw = json.dumps(
            {
                "type": "dotwindow.agent.proposal.v3",
                "request_id": "req1",
                "catalog_id": catalog.catalog_id,
                "message": "Searching now.",
                "actions": [
                    {
                        "tool_ref": search_entry.ref,
                        "kind": search_entry.kind,
                        "arguments": {"q": "hello", "mode": "a"},
                    }
                ],
            }
        )
        msg, actions = parse_proposal_with_message(raw, request_id="req1", catalog=catalog)
        self.assertEqual(msg, "Searching now.")
        self.assertEqual(len(actions), 1)
        self.assertEqual(parse_proposal(raw, request_id="req1", catalog=catalog), actions)

        fenced = "```json\n" + raw + "\n```"
        # Strict default never treats a Markdown fence as an action.
        self.assertEqual(parse_proposal(fenced, request_id="req1", catalog=catalog), ())
        msg_f, actions_f = parse_proposal_with_message(
            fenced, request_id="req1", catalog=catalog, allow_fenced=True
        )
        self.assertEqual(msg_f, "Searching now.")
        self.assertEqual(len(actions_f), 1)

        with self.assertRaises(Invalid) as ctx:
            build_catalog(
                {
                    "model": MODEL,
                    "input": "run",
                    "tools": [
                        {
                            "type": "function",
                            "name": "enc_fn",
                            "strict": False,
                            "parameters": {"type": "object", "encrypted": True},
                        }
                    ],
                },
                allowed=("enc_fn",),
            )
        self.assertEqual(ctx.exception.code, "unsupported_protected_tool_schema")

    def test_prepare_agent_child_models_finish_agent_message_and_text_continuation(self):
        cfg = AgentConfig(allowed=frozenset({"lookup_item"}))
        journal = CallJournal(ttl=300)
        candidates = (("A", "genA"),)
        tool_spec = {
            "type": "function",
            "name": "lookup_item",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
                "additionalProperties": False,
            },
            "strict": True,
        }
        # gpt-6.3-astra with effort="ultra" works when allowed_models includes it.
        call1 = prepare_agent(
            {
                "model": "gpt-6.3-astra",
                "reasoning": {"effort": "ultra"},
                "store": False,
                "input": [{"role": "user", "content": "Hello first turn"}],
                "tools": [tool_spec],
                "tool_choice": "auto",
            },
            cfg,
            journal,
            "owner1",
            bearer=BEARER,
            candidates=candidates,
            desktop=True,
            allowed_models=(MODEL, ASTRA, "gpt-6.3-astra", "gpt-5.5"),
        )
        self.assertEqual(call1.astra_child["model"], "gpt-6.3-astra")
        self.assertEqual(call1.astra_child["effort"], "ultra")

        # gpt-5.5 supports low/medium/high/xhigh (4 levels) and rejects max.
        with self.assertRaises(Invalid):
            prepare_agent(
                {
                    "model": "gpt-5.5",
                    "reasoning": {"effort": "max"},
                    "store": False,
                    "input": [{"role": "user", "content": "Hello"}],
                },
                cfg,
                journal,
                "owner1",
                bearer=BEARER,
                candidates=candidates,
                desktop=True,
                allowed_models=(MODEL, "gpt-5.5"),
            )

        # Mixed message + action output via finish_agent.
        call1.native_lease = SimpleNamespace(mid="m1")
        call1.route = ("A", "genA", "m1")
        call1.verified_child_handle = "h1"
        lookup_entry = call1.agent_turn[2].entries[0]
        raw_mixed = json.dumps(
            {
                "type": "dotwindow.agent.proposal.v3",
                "request_id": call1.id,
                "catalog_id": call1.agent_turn[2].catalog_id,
                "message": "Looking up item.",
                "actions": [
                    {
                        "tool_ref": lookup_entry.ref,
                        "kind": lookup_entry.kind,
                        "arguments": {"id": "42"},
                    }
                ],
            }
        )
        resp = finish_agent(call1, raw_mixed)
        self.assertEqual([it["type"] for it in resp["output"]], ["message", "function_call"])

        # Plain text multi-turn continuation via DesktopContinuations.
        cont = DesktopContinuations(ttl=300)
        t1 = prepare_agent(
            {
                "model": "gpt-6.3-astra",
                "reasoning": {"effort": "low"},
                "prompt_cache_key": "branch-plain-text",
                "store": False,
                "input": [{"role": "user", "content": "Remember 12345 " + ("x" * 200)}],
            },
            cfg,
            journal,
            "owner1",
            bearer=BEARER,
            route=("A", "genA"),
            desktop=True,
            allowed_models=(MODEL, "gpt-6.3-astra"),
        )
        t1.route = ("A", "genA", "m10")
        t1.verified_child_handle = "h_txt"
        plain_reply = "Noted 12345."
        finish_agent(t1, plain_reply)
        now = time.time()
        cont.remember(t1, (), now, assistant_text=plain_reply)

        t2 = prepare_agent(
            {
                "model": "gpt-6.3-astra",
                "reasoning": {"effort": "low"},
                "prompt_cache_key": "branch-plain-text",
                "store": False,
                "input": [
                    {"role": "user", "content": "Remember 12345 " + ("x" * 200)},
                    {"role": "assistant", "content": plain_reply},
                    {"role": "user", "content": "What did I say?"},
                ],
            },
            cfg,
            journal,
            "owner1",
            bearer=BEARER,
            route=("A", "genA"),
            desktop=True,
            allowed_models=(MODEL, "gpt-6.3-astra"),
        )
        delta = cont.claim(t2, now + 1.0)
        self.assertIsNotNone(delta)
        self.assertIn("What did I say?", delta)
        self.assertEqual(t2.astra_child["handle"], "h_txt")

        # Forked history must NOT reuse the handle.
        t_fork = prepare_agent(
            {
                "model": "gpt-6.3-astra",
                "reasoning": {"effort": "low"},
                "prompt_cache_key": "branch-plain-text",
                "store": False,
                "input": [
                    {"role": "user", "content": "Different prompt"},
                    {"role": "assistant", "content": plain_reply},
                    {"role": "user", "content": "Follow up"},
                ],
            },
            cfg,
            journal,
            "owner1",
            bearer=BEARER,
            route=("A", "genA"),
            desktop=True,
            allowed_models=(MODEL, "gpt-6.3-astra"),
        )
        self.assertIsNone(cont.claim(t_fork, now + 2.0))


if __name__ == "__main__":
    unittest.main()
