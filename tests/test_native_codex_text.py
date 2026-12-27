"""Selection and denials; scripts/native_codex_probe.py exercises the actual audited stock declaration bytes."""

import copy
import hashlib
import json
import unittest
from unittest.mock import patch

from windowbridge.api import codex_text
from windowbridge.responses_protocol import Invalid, completed


def fixture():
    return {
        "model": "dot-window",
        "store": False,
        "stream": True,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [{"type": "function", "name": "fixture_" + str(i)} for i in range(8)],
        "input": [
            {
                "role": "developer",
                "type": "message",
                "content": "Fixture instructions.",
            },
            {"role": "user", "type": "message", "content": "A synthetic example."},
        ],
        "include": ["reasoning.encrypted_content"],
        "reasoning": {"summary": "auto"},
        "prompt_cache_key": "local-test",
        "client_metadata": {k: "synthetic" for k in codex_text.META},
    }


class NativeCodexTextTests(unittest.TestCase):
    def test_startup_only_default_off_exact_product_and_endpoint(self):
        self.assertFalse(codex_text.enabled_flag({}))
        self.assertFalse(codex_text.enabled_flag({"DOTWINDOW_API_CODEX_TEXT": "0"}))
        self.assertTrue(codex_text.enabled_flag({"DOTWINDOW_API_CODEX_TEXT": "1"}))
        for bad in ("true", "yes", "", True):
            with self.assertRaises(ValueError):
                codex_text.enabled_flag({"DOTWINDOW_API_CODEX_TEXT": bad})
        self.assertTrue(
            codex_text.selected(True, codex_text.PRODUCT + " (local)", "responses")
        )
        for value, agent, wire in [
            (False, codex_text.PRODUCT, "responses"),
            (True, codex_text.PRODUCT + "9", "responses"),
            (True, codex_text.PRODUCT, "chat"),
            (True, "other " + codex_text.PRODUCT, "responses"),
        ]:
            self.assertFalse(codex_text.selected(value, agent, wire))

    def test_exact_default_catalog_cannot_be_replaced(self):
        with self.assertRaises(Invalid) as e:
            codex_text.prepare_text(fixture())
        self.assertEqual((e.exception.status, e.exception.param), (400, "tools"))

    def test_envelope_with_changed_authority_or_unavailable_options_fails_closed(self):
        for key, val in (
            ("background", True),
            ("stream", False),
            ("model", "other"),
            ("store", True),
            ("include", ["logprobs"]),
            ("auto_approve", True),
            ("tool_choice", "required"),
            ("previous_response_id", "resp_old"),
            ("input", "plain"),
            ("client_metadata", {}),
            ("reasoning", {"effort": "high"}),
            ("parallel_tool_calls", False),
        ):
            with self.subTest(key=key), self.assertRaises(Invalid):
                codex_text.prepare_text(fixture() | {key: val})

    def test_test_catalog_only_emits_text_and_stable_scoped_retry_key(self):
        body = fixture()
        sig = hashlib.sha256(
            json.dumps(body["tools"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        # This only swaps in a synthetic, fully matched catalog for this unit test.
        # The opt-in CLI acceptance probe checks the built-in immutable production digest.
        with patch.object(codex_text, "DECLARATIONS_SHA256", sig):
            c = codex_text.prepare_text(body)
            c2 = codex_text.prepare_text(copy.deepcopy(body))
            self.assertEqual(c.native_codex_key, c2.native_codex_key)
            self.assertIn("text-only", c.request.review)
            self.assertNotIn("fixture_3", c.text)
            result = completed(c, '{"name":"fixture_3","arguments":{}}')
            self.assertEqual(result["output"][0]["type"], "message")
            self.assertEqual(result["tools"], [])
            self.assertEqual(result["tool_choice"], "none")
            body["client_metadata"]["turn_id"] = "other-turn"
            self.assertNotEqual(
                c.native_codex_key, codex_text.prepare_text(body).native_codex_key
            )
            body["input"].append(
                {"type": "function_call_output", "call_id": "x", "output": "x"}
            )
            with self.assertRaises(Invalid):
                codex_text.prepare_text(body)

class NativeFunctionProfileTests(unittest.TestCase):
    def test_allowlisted_subset_and_startup_guards(self):
        from windowbridge.responses_api import start
        for kwargs in (dict(native_timeout=601),dict(native_timeout=0),dict(codex_functions=True),dict(codex_functions=True,codex_text=True,allowed_functions=("fixture_1",))):
            with self.assertRaises(ValueError):
                start(0,"t"*48,native=True,**kwargs)
        body=fixture()
        sig=hashlib.sha256(json.dumps(body["tools"],sort_keys=True,separators=(",",":")).encode()).hexdigest()
        with patch.object(codex_text,"DECLARATIONS_SHA256",sig):
            with self.assertRaises(Invalid):codex_text.prepare_functions(body,{"unknown"},b"s"*32)
            call=codex_text.prepare_functions(body,{"fixture_1"},b"s"*32)
            self.assertEqual(set(call.request.native_tools.schemas),{"fixture_1"})
            self.assertNotIn("fixture_2",call.text)
            body["input"].append({"role":"user","content":"new"})
            self.assertNotEqual(call.native_codex_key,codex_text.prepare_functions(body,{"fixture_1"},b"s"*32).native_codex_key)
