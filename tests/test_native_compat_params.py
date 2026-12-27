"""Unit & contract tests for OpenAI compat parameter parsing, child-model efforts,
offline token estimation, usage schemas, and Chat stop sequences.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

from jsonschema import Draft202012Validator

from windowbridge import children
from windowbridge.api import usage_estimate
from windowbridge.api.capabilities import (
    CHAT,
    CHAT_LOCAL,
    RESPONSES,
    RESPONSES_LOCAL,
    NativeControls,
    native_fields,
    parse_native_controls,
)
from windowbridge.api.usage_estimate import (
    USAGE_HEADER,
    apply_stop_sequences,
    estimate_input_tokens,
    estimate_tokens,
    estimate_usage,
    input_tokens_response,
)
from windowbridge.responses_api import Call
from windowbridge.responses_protocol import MODEL, Invalid, completed, response
from windowbridge.responses_sdk import chat_frames, parse_sdk

OPENAPI_FIXTURE = Path(__file__).parent / "contract" / "m0-openapi.json.gz"
OPENAPI_DIGEST = "e851c44a0d75bdf0a51f5dc7e6676132e6529bfdc6cd98c1ae79c71ea8e299a7"


class StrictBackwardCompatTests(unittest.TestCase):
    def test_defaults_match_strict_native_fields(self):
        self.assertEqual((len(RESPONSES), len(CHAT)), (35, 37))
        for chat in (False, True):
            base = (
                {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
                if chat
                else {"model": MODEL, "input": "hi"}
            )
            cleaned, controls = parse_native_controls(base, chat)
            self.assertEqual(cleaned, base)
            self.assertEqual(controls, NativeControls())
            self.assertEqual(native_fields(base, chat), base)

    def test_strict_rejects_compat_params_when_flags_off(self):
        responses_strict = [
            ("temperature", 0.5),
            ("top_p", 0.9),
            ("max_output_tokens", 128),
            ("prompt_cache_retention", "24h"),
            ("service_tier", "auto"),
            ("user", "u1"),
            ("safety_identifier", "s1"),
            ("reasoning", {"effort": "high"}),
        ]
        for key, val in responses_strict:
            with self.subTest(wire="responses", key=key):
                with self.assertRaises(Invalid) as exc:
                    parse_native_controls({"model": "gpt-6.2-astra", "input": "hi", key: val}, False)
                self.assertEqual((exc.exception.status, exc.exception.code, exc.exception.param),
                                 (400, "unsupported_parameter", key))

        chat_strict = [
            ("temperature", 0.5),
            ("top_p", 0.9),
            ("frequency_penalty", 0.1),
            ("presence_penalty", -0.1),
            ("seed", 42),
            ("max_completion_tokens", 128),
            ("max_tokens", 128),
            ("prompt_cache_retention", "in_memory"),
            ("service_tier", "default"),
            ("stop", "END"),
            ("verbosity", "low"),
            ("user", "u1"),
            ("safety_identifier", "s1"),
            ("reasoning_effort", "high"),
        ]
        for key, val in chat_strict:
            with self.subTest(wire="chat", key=key):
                with self.assertRaises(Invalid) as exc:
                    parse_native_controls({"model": "gpt-6.2-astra", "messages": [], key: val}, True)
                self.assertEqual((exc.exception.status, exc.exception.code, exc.exception.param),
                                 (400, "unsupported_parameter", key))

    def test_non_dict_body_rejected(self):
        for bad in (None, [], "hello", 123):
            with self.assertRaises(Invalid) as exc:
                parse_native_controls(bad, False)
            self.assertEqual(exc.exception.status, 400)


class CompatHintsParamTests(unittest.TestCase):
    def test_responses_compat_hints_accepted_and_disclosed(self):
        original = {
            "model": MODEL,
            "input": "hello",
            "temperature": 0.7,
            "top_p": 0.95,
            "max_output_tokens": 512,
            "prompt_cache_retention": "24h",
            "service_tier": "auto",
            "truncation": "auto",
            "text": {"format": {"type": "json_object"}, "verbosity": "low"},
            "user": "user-123",
            "safety_identifier": "safe-456",
            "prompt_cache_key": "cache-k",
        }
        snapshot = json.dumps(original, sort_keys=True)
        cleaned, controls = parse_native_controls(original, False, compat_hints=True)
        # Caller input (including nested text dict) is never mutated.
        self.assertEqual(json.dumps(original, sort_keys=True), snapshot)
        self.assertEqual(
            cleaned,
            {"model": MODEL, "input": "hello", "text": {"format": {"type": "json_object"}}},
        )
        self.assertEqual(
            controls.ignored_parameters,
            (
                "max_output_tokens",
                "prompt_cache_retention",
                "service_tier",
                "temperature",
                "top_p",
                "truncation",
            ),
        )
        self.assertEqual(controls.max_tokens_hint, 512)
        self.assertEqual(controls.verbosity, "low")
        self.assertEqual(controls.user, "user-123")
        self.assertEqual(controls.safety_identifier, "safe-456")
        self.assertEqual(controls.stop, ())
        self.assertIsNone(controls.reasoning_effort)
        self.assertFalse(controls.include_usage)

    def test_responses_truncation_disabled_not_ignored(self):
        cleaned, controls = parse_native_controls(
            {"model": MODEL, "input": "hi", "truncation": "disabled"},
            False,
            compat_hints=True,
        )
        self.assertEqual(cleaned["truncation"], "disabled")
        self.assertEqual(controls.ignored_parameters, ())

    def test_responses_text_only_verbosity_strips_empty_text(self):
        cleaned, controls = parse_native_controls(
            {"model": MODEL, "input": "hi", "text": {"verbosity": "high"}},
            False,
            compat_hints=True,
        )
        self.assertNotIn("text", cleaned)
        self.assertEqual(controls.verbosity, "high")
        self.assertEqual(controls.ignored_parameters, ())

    def test_chat_compat_hints_accepted_and_disclosed(self):
        body = {
            "model": MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "temperature": 0,
            "top_p": 0,
            "frequency_penalty": -2.0,
            "presence_penalty": 2.0,
            "seed": 0,
            "max_completion_tokens": 1024,
            "prompt_cache_retention": "in_memory",
            "service_tier": "default",
            "stop": ["\n\n", "END"],
            "verbosity": "medium",
            "user": "u-chat",
            "safety_identifier": "sid-chat",
        }
        cleaned, controls = parse_native_controls(body, True, compat_hints=True)
        self.assertEqual(cleaned, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(
            controls.ignored_parameters,
            (
                "frequency_penalty",
                "max_completion_tokens",
                "presence_penalty",
                "prompt_cache_retention",
                "seed",
                "service_tier",
                "temperature",
                "top_p",
            ),
        )
        self.assertEqual(controls.max_tokens_hint, 1024)
        self.assertEqual(controls.stop, ("\n\n", "END"))
        self.assertEqual(controls.verbosity, "medium")
        self.assertEqual(controls.user, "u-chat")
        self.assertEqual(controls.safety_identifier, "sid-chat")

    def test_chat_max_tokens_and_conflict_rejection(self):
        cleaned, controls = parse_native_controls(
            {"model": MODEL, "messages": [], "max_tokens": 64},
            True,
            compat_hints=True,
        )
        self.assertEqual(controls.max_tokens_hint, 64)
        self.assertEqual(controls.ignored_parameters, ("max_tokens",))
        self.assertNotIn("max_tokens", cleaned)

        # Explicit null for one does not conflict with the other.
        _, controls_null = parse_native_controls(
            {"model": MODEL, "messages": [], "max_tokens": None, "max_completion_tokens": 256},
            True,
            compat_hints=True,
        )
        self.assertEqual(controls_null.max_tokens_hint, 256)
        self.assertEqual(controls_null.ignored_parameters, ("max_completion_tokens",))

        # Both non-null MUST be rejected with 400 + param.
        with self.assertRaises(Invalid) as exc:
            parse_native_controls(
                {"model": MODEL, "messages": [], "max_tokens": 64, "max_completion_tokens": 128},
                True,
                compat_hints=True,
            )
        self.assertEqual(exc.exception.status, 400)
        self.assertEqual(exc.exception.param, "max_tokens")

    def test_null_compat_params_not_recorded_as_ignored(self):
        body = {
            "model": MODEL,
            "messages": [],
            "temperature": None,
            "top_p": None,
            "frequency_penalty": None,
            "presence_penalty": None,
            "seed": None,
            "max_completion_tokens": None,
            "prompt_cache_retention": None,
            "service_tier": None,
            "stop": None,
            "verbosity": None,
            "user": None,
            "safety_identifier": None,
        }
        cleaned, controls = parse_native_controls(body, True, compat_hints=True)
        self.assertEqual(cleaned, {"model": MODEL, "messages": []})
        self.assertEqual(controls, NativeControls())

    def test_out_of_range_and_wrong_type_rejected_with_param(self):
        chat_cases = [
            ("temperature", -0.01),
            ("temperature", 2.01),
            ("temperature", True),
            ("temperature", False),
            ("temperature", float("nan")),
            ("temperature", float("inf")),
            ("temperature", "1.0"),
            ("top_p", -0.1),
            ("top_p", 1.1),
            ("top_p", True),
            ("top_p", float("nan")),
            ("frequency_penalty", -2.1),
            ("frequency_penalty", 2.1),
            ("frequency_penalty", False),
            ("presence_penalty", -2.1),
            ("presence_penalty", 2.1),
            ("presence_penalty", float("-inf")),
            ("seed", True),
            ("seed", 1.5),
            ("seed", "42"),
            ("seed", 2**63),
            ("seed", -(2**63) - 1),
            ("max_tokens", 0),
            ("max_tokens", -5),
            ("max_tokens", True),
            ("max_tokens", 1.5),
            ("max_tokens", 2**31),
            ("max_completion_tokens", 0),
            ("max_completion_tokens", "100"),
            ("prompt_cache_retention", "7d"),
            ("prompt_cache_retention", 24),
            ("service_tier", "flex"),
            ("service_tier", "priority"),
            ("service_tier", 1),
            ("stop", ""),
            ("stop", []),
            ("stop", ["a", "b", "c", "d", "e"]),
            ("stop", ["ok", ""]),
            ("stop", ["a\x00b"]),
            ("stop", "x" * 257),
            ("stop", 123),
            ("verbosity", "verbose"),
            ("verbosity", 1),
            ("user", ""),
            ("user", "x" * 257),
            ("user", "bad\nline"),
            ("user", "bad\x00null"),
            ("user", 123),
            ("safety_identifier", ""),
            ("safety_identifier", "y" * 257),
            ("safety_identifier", "bad\rline"),
            ("safety_identifier", True),
        ]
        for key, bad in chat_cases:
            with self.subTest(wire="chat", key=key, bad=bad):
                with self.assertRaises(Invalid) as exc:
                    parse_native_controls(
                        {"model": MODEL, "messages": [], key: bad},
                        True,
                        compat_hints=True,
                    )
                self.assertEqual(exc.exception.status, 400)
                self.assertEqual(exc.exception.param, key)

        responses_cases = [
            ("max_output_tokens", 0, "max_output_tokens"),
            ("max_output_tokens", True, "max_output_tokens"),
            ("truncation", "smart", "truncation"),
            ("truncation", True, "truncation"),
            ("text", {"verbosity": "extreme"}, "text.verbosity"),
            ("text", {"verbosity": 3}, "text.verbosity"),
            ("service_tier", "priority", "service_tier"),
        ]
        for key, bad, expected_param in responses_cases:
            with self.subTest(wire="responses", key=key, bad=bad):
                with self.assertRaises(Invalid) as exc:
                    parse_native_controls(
                        {"model": MODEL, "input": "hi", key: bad},
                        False,
                        compat_hints=True,
                    )
                self.assertEqual(exc.exception.status, 400)
                self.assertEqual(exc.exception.param, expected_param)

    def test_chat_stop_single_string_and_four_strings(self):
        _, c1 = parse_native_controls(
            {"model": MODEL, "messages": [], "stop": "STOP"},
            True,
            compat_hints=True,
        )
        self.assertEqual(c1.stop, ("STOP",))
        self.assertEqual(c1.ignored_parameters, ())

        seqs = ["\n", "###", "结束", "END"]
        _, c4 = parse_native_controls(
            {"model": MODEL, "messages": [], "stop": seqs},
            True,
            compat_hints=True,
        )
        self.assertEqual(c4.stop, tuple(seqs))

    def test_route_specific_and_unsupported_params_still_rejected(self):
        # Chat-only params rejected on Responses even with compat_hints=True.
        for key in ("stop", "frequency_penalty", "presence_penalty", "seed", "max_tokens", "max_completion_tokens", "verbosity", "reasoning_effort"):
            with self.subTest(wire="responses", key=key):
                with self.assertRaises(Invalid) as exc:
                    parse_native_controls({"model": MODEL, "input": "hi", key: "x"}, False, compat_hints=True)
                self.assertEqual((exc.exception.status, exc.exception.code, exc.exception.param),
                                 (400, "unsupported_parameter", key))

        # Responses-only params rejected on Chat even with compat_hints=True.
        for key in ("max_output_tokens", "truncation", "reasoning"):
            with self.subTest(wire="chat", key=key):
                with self.assertRaises(Invalid) as exc:
                    parse_native_controls({"model": MODEL, "messages": [], key: "x"}, True, compat_hints=True)
                self.assertEqual((exc.exception.status, exc.exception.code, exc.exception.param),
                                 (400, "unsupported_parameter", key))

        # Un-enforceable dangerous/unsupported controls remain strictly rejected.
        for key in ("logit_bias", "logprobs", "top_logprobs", "modalities", "audio", "prediction", "web_search_options"):
            with self.subTest(chat_rejected=key):
                with self.assertRaises(Invalid) as exc:
                    parse_native_controls({"model": MODEL, "messages": [], key: 1}, True, compat_hints=True)
                self.assertEqual((exc.exception.status, exc.exception.code, exc.exception.param),
                                 (400, "unsupported_parameter", key))


class ChildModelReasoningTests(unittest.TestCase):
    def test_every_child_model_efforts_on_responses_and_chat(self):
        for model in children.MODELS:
            if model == children.AUTO:
                continue
            valid = children.choices(model)
            for effort in valid:
                with self.subTest(model=model, effort=effort):
                    cleaned_r, ctrl_r = parse_native_controls(
                        {"model": model, "input": "hi", "reasoning": {"effort": effort}},
                        False,
                        allow_child_models=True,
                    )
                    self.assertEqual(cleaned_r, {"model": model, "input": "hi"})
                    self.assertEqual(ctrl_r.reasoning_effort, effort)
                    self.assertEqual(ctrl_r.ignored_parameters, ())

                    cleaned_c, ctrl_c = parse_native_controls(
                        {"model": model, "messages": [], "reasoning_effort": effort},
                        True,
                        allow_child_models=True,
                    )
                    self.assertEqual(cleaned_c, {"model": model, "messages": []})
                    self.assertEqual(ctrl_c.reasoning_effort, effort)

    def test_effort_exceeding_model_capability_rejected(self):
        # gpt-5.5 supports up to xhigh (not max/ultra/persistent)
        for bad in ("max", "ultra", "persistent", "invalid"):
            with self.subTest(bad=bad):
                with self.assertRaises(Invalid) as exc_r:
                    parse_native_controls(
                        {"model": "gpt-5.5", "input": "hi", "reasoning": {"effort": bad}},
                        False,
                        allow_child_models=True,
                    )
                self.assertEqual((exc_r.exception.status, exc_r.exception.param), (400, "reasoning.effort"))

                with self.assertRaises(Invalid) as exc_c:
                    parse_native_controls(
                        {"model": "gpt-5.5", "messages": [], "reasoning_effort": bad},
                        True,
                        allow_child_models=True,
                    )
                self.assertEqual((exc_c.exception.status, exc_c.exception.param), (400, "reasoning_effort"))

        # gpt-6.2-astra supports up to ultra, NOT persistent; gpt-6.3-astra DOES support persistent.
        with self.assertRaises(Invalid) as exc:
            parse_native_controls(
                {"model": "gpt-6.2-astra", "input": "hi", "reasoning": {"effort": "persistent"}},
                False,
                allow_child_models=True,
            )
        self.assertEqual((exc.exception.status, exc.exception.param), (400, "reasoning.effort"))

        _, ctrl63 = parse_native_controls(
            {"model": "gpt-6.3-astra", "input": "hi", "reasoning": {"effort": "persistent"}},
            False,
            allow_child_models=True,
        )
        self.assertEqual(ctrl63.reasoning_effort, "persistent")

    def test_auto_and_dot_window_reject_reasoning_even_when_enabled(self):
        for model in (MODEL, children.AUTO, "unknown-model"):
            with self.subTest(model=model):
                with self.assertRaises(Invalid) as exc_r:
                    parse_native_controls(
                        {"model": model, "input": "hi", "reasoning": {"effort": "low"}},
                        False,
                        allow_child_models=True,
                        compat_hints=True,
                    )
                self.assertEqual((exc_r.exception.status, exc_r.exception.param), (400, "reasoning"))

                with self.assertRaises(Invalid) as exc_c:
                    parse_native_controls(
                        {"model": model, "messages": [], "reasoning_effort": "low"},
                        True,
                        allow_child_models=True,
                        compat_hints=True,
                    )
                self.assertEqual((exc_c.exception.status, exc_c.exception.param), (400, "reasoning_effort"))

    def test_reasoning_summary_and_malformed_reasoning_rejected(self):
        with self.assertRaises(Invalid) as exc:
            parse_native_controls(
                {"model": "gpt-6.2-astra", "input": "hi", "reasoning": {"effort": "high", "summary": "detailed"}},
                False,
                allow_child_models=True,
            )
        self.assertEqual((exc.exception.status, exc.exception.param), (400, "reasoning.summary"))

        with self.assertRaises(Invalid) as exc2:
            parse_native_controls(
                {"model": "gpt-6.2-astra", "input": "hi", "reasoning": "high"},
                False,
                allow_child_models=True,
            )
        self.assertEqual((exc2.exception.status, exc2.exception.param), (400, "reasoning"))

        # Empty or null reasoning object on child model is accepted as default (None).
        for benign in (None, {}, {"effort": None}):
            cleaned, ctrl = parse_native_controls(
                {"model": "gpt-6.2-astra", "input": "hi", "reasoning": benign},
                False,
                allow_child_models=True,
            )
            self.assertNotIn("reasoning", cleaned)
            self.assertIsNone(ctrl.reasoning_effort)


class StreamIncludeUsageTests(unittest.TestCase):
    def test_chat_include_usage_opt_in_only(self):
        req = {"model": MODEL, "messages": [], "stream": True, "stream_options": {"include_usage": True}}
        # Strict default rejects.
        with self.assertRaises(Invalid) as exc:
            parse_native_controls(req, True)
        self.assertEqual((exc.exception.status, exc.exception.code, exc.exception.param),
                         (400, "unsupported_parameter", "stream_options.include_usage"))

        # compat_hints alone does NOT enable include_usage.
        with self.assertRaises(Invalid) as exc2:
            parse_native_controls(req, True, compat_hints=True, estimate_usage=False)
        self.assertEqual(exc2.exception.param, "stream_options.include_usage")

        # Opt-in estimate_usage=True with stream=True accepts and sets controls.include_usage.
        cleaned, controls = parse_native_controls(req, True, estimate_usage=True)
        self.assertEqual(cleaned, {"model": MODEL, "messages": [], "stream": True})
        self.assertTrue(controls.include_usage)

        # Requires stream=True.
        with self.assertRaises(Invalid) as exc3:
            parse_native_controls(
                {"model": MODEL, "messages": [], "stream": False, "stream_options": {"include_usage": True}},
                True,
                estimate_usage=True,
            )
        self.assertEqual(exc3.exception.param, "stream_options")

        # Non-boolean values rejected even when estimate_usage=True.
        for bad in (1, "true", None):
            with self.assertRaises(Invalid) as exc4:
                parse_native_controls(
                    {"model": MODEL, "messages": [], "stream": True, "stream_options": {"include_usage": bad}},
                    True,
                    estimate_usage=True,
                )
            self.assertEqual(exc4.exception.param, "stream_options.include_usage")

        # Responses does NOT accept stream_options.include_usage.
        with self.assertRaises(Invalid) as exc5:
            parse_native_controls(
                {"model": MODEL, "input": "hi", "stream": True, "stream_options": {"include_usage": True}},
                False,
                estimate_usage=True,
            )
        self.assertEqual(exc5.exception.param, "stream_options")


class UsageEstimateAndStopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        decoded = gzip.decompress(OPENAPI_FIXTURE.read_bytes())
        if hashlib.sha256(decoded).hexdigest() != OPENAPI_DIGEST:
            raise AssertionError("Unexpected contract fixture")
        cls.spec = json.loads(decoded)
        cls.validators = {
            name: Draft202012Validator(
                {"components": cls.spec["components"], "$ref": "#/components/schemas/" + name}
            )
            for name in cls.spec["roots"]
        }

    def assertMatchesSchema(self, name: str, data: dict):
        err = next(self.validators[name].iter_errors(data), None)
        if err is not None:
            path = "/".join(map(str, err.absolute_path))
            self.fail(f"{name} schema error at {path}: {err.message}")

    def test_estimate_tokens_deterministic_ascii_cjk_emoji_bounded(self):
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens(" "), 1)
        self.assertEqual(estimate_tokens("hello"), 1)
        self.assertEqual(estimate_tokens("Hello, world!"), 4)
        self.assertEqual(estimate_tokens("123456"), 2)
        self.assertEqual(estimate_tokens("你好，世界！"), 6)
        self.assertGreaterEqual(estimate_tokens("👍"), 1)
        # Determinism
        sample = "The quick brown fox jumps over 123 lazy 狗! 👍\n    return x + y"
        self.assertEqual(estimate_tokens(sample), estimate_tokens(sample))
        # Bounded large input runs fast and deterministically
        big = "alpha beta gamma " * 40_000
        n1 = estimate_tokens(big)
        n2 = estimate_tokens(big)
        self.assertEqual(n1, n2)
        self.assertGreater(n1, 100_000)

        with self.assertRaises(TypeError):
            estimate_tokens(123)  # type: ignore[arg-type]

    def test_tiktoken_mock_used_offline_and_never_downloads(self):
        fake_enc = types.SimpleNamespace(encode=lambda text, disallowed_special=(): [1] * (len(text) + 5))
        fake_tiktoken = types.SimpleNamespace(get_encoding=lambda name: fake_enc)
        orig_checked = usage_estimate._ENCODER_CHECKED
        orig_enc = usage_estimate._CACHED_ENCODER
        try:
            usage_estimate._ENCODER_CHECKED = False
            usage_estimate._CACHED_ENCODER = None
            with mock.patch.dict(sys.modules, {"tiktoken": fake_tiktoken}):
                self.assertEqual(estimate_tokens("abc"), 8)
            # If tiktoken has network loader (load.read_file_cached) and no local cache file,
            # get_encoding must NOT be called (zero network calls).
            usage_estimate._ENCODER_CHECKED = False
            usage_estimate._CACHED_ENCODER = None
            get_encoding_mock = mock.Mock(side_effect=AssertionError("network call forbidden"))
            net_tiktoken = types.SimpleNamespace(
                load=types.SimpleNamespace(read_file_cached=lambda *_a, **_k: None),
                get_encoding=get_encoding_mock,
            )
            with (
                mock.patch.dict(sys.modules, {"tiktoken": net_tiktoken}),
                mock.patch.object(usage_estimate, "_tiktoken_cache_dirs", return_value=[]),
            ):
                self.assertEqual(estimate_tokens("Hello, world!"), 4)
                get_encoding_mock.assert_not_called()
        finally:
            usage_estimate._ENCODER_CHECKED = orig_checked
            usage_estimate._CACHED_ENCODER = orig_enc

    def test_estimate_input_tokens_and_input_tokens_response(self):
        self.assertEqual(estimate_input_tokens({}), 0)
        self.assertEqual(
            input_tokens_response({"model": MODEL, "input": "Hello, world!"}),
            {"object": "response.input_tokens", "input_tokens": estimate_input_tokens({"model": MODEL, "input": "Hello, world!"})},
        )
        base = {"model": MODEL, "input": "Hi"}
        t_base = estimate_input_tokens(base)
        self.assertGreater(t_base, 0)

        # Adding instructions, tools, and structured format increases token count.
        with_inst = {**base, "instructions": "Be concise and accurate."}
        t_inst = estimate_input_tokens(with_inst)
        self.assertGreater(t_inst, t_base)

        with_tools = {
            **with_inst,
            "tools": [
                {
                    "type": "function",
                    "name": "get_weather",
                    "description": "Fetch current weather",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                }
            ],
        }
        t_tools = estimate_input_tokens(with_tools)
        self.assertGreater(t_tools, t_inst)

        with_fmt = {
            **with_tools,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "weather_reply",
                    "strict": True,
                    "schema": {"type": "object", "properties": {"temp": {"type": "number"}}},
                }
            },
        }
        t_fmt = estimate_input_tokens(with_fmt)
        self.assertGreater(t_fmt, t_tools)

        # Chat messages + response_format + tool_calls + image_url (base64 NOT tokenized as raw text!).
        huge_b64 = "data:image/png;base64," + ("A" * 200_000)
        chat_body = {
            "model": MODEL,
            "messages": [
                {"role": "system", "content": "You are helpful."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Describe this image."},
                        {"type": "image_url", "image_url": {"url": huge_b64, "detail": "low"}},
                    ],
                },
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "inspect", "arguments": '{"k":"v"}'}}
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
            ],
            "response_format": {"type": "json_object"},
        }
        t_chat = estimate_input_tokens(chat_body)
        # Image low-detail costs ~85 tokens, NOT ~50,000 from raw base64!
        self.assertGreater(t_chat, 85)
        self.assertLess(t_chat, 500)

        # Deep nesting cannot trigger RecursionError.
        deep: dict = {"a": "leaf"}
        for _ in range(80):
            deep = {"nested": deep}
        self.assertGreaterEqual(estimate_input_tokens({"tools": [deep]}), 0)

    def test_estimate_usage_matches_openapi_schemas(self):
        self.assertEqual(USAGE_HEADER, ("X-DotWindow-Usage", "estimated"))
        resp_body = {"model": MODEL, "input": "Explain recursion."}
        resp_usage = estimate_usage(resp_body, "Recursion is a function calling itself.", wire="responses")
        self.assertEqual(resp_usage["total_tokens"], resp_usage["input_tokens"] + resp_usage["output_tokens"])
        self.assertEqual(resp_usage["input_tokens_details"], {"cached_tokens": 0, "cache_write_tokens": 0})
        self.assertEqual(resp_usage["output_tokens_details"], {"reasoning_tokens": 0})

        # Validate inside a full OpenAI Response object against locked m0-openapi.json.gz!
        req = parse_sdk(resp_body)
        call = Call(req.text, request=req)
        resp_obj = {**completed(call, "Recursion is a function calling itself."), "usage": resp_usage}
        self.assertMatchesSchema("Response", resp_obj)

        # Validate inside Chat completion AND Chat stream usage chunk against m0-openapi.json.gz!
        chat_body = {"model": MODEL, "messages": [{"role": "user", "content": "Explain recursion."}]}
        chat_usage = estimate_usage(chat_body, "Recursion is a function calling itself.", wire="chat")
        self.assertEqual(chat_usage["total_tokens"], chat_usage["prompt_tokens"] + chat_usage["completion_tokens"])
        self.assertIn("prompt_tokens_details", chat_usage)
        self.assertIn("completion_tokens_details", chat_usage)

        chat_obj = {**chat_frames(call, resp_obj, False)[0], "usage": chat_usage}
        self.assertMatchesSchema("CreateChatCompletionResponse", chat_obj)

        stream_usage_chunk = {
            "id": "chatcmpl-" + call.id,
            "object": "chat.completion.chunk",
            "created": call.created_at,
            "model": MODEL,
            "choices": [],
            "usage": chat_usage,
        }
        self.assertMatchesSchema("CreateChatCompletionStreamResponse", stream_usage_chunk)

        with self.assertRaises(ValueError):
            estimate_usage(resp_body, "ok", wire="unknown")

    def test_apply_stop_sequences(self):
        self.assertEqual(apply_stop_sequences("hello world", ()), ("hello world", False))
        self.assertEqual(apply_stop_sequences("", ("END",)), ("", False))
        self.assertEqual(apply_stop_sequences("hello world", ("END",)), ("hello world", False))
        self.assertEqual(apply_stop_sequences("hello END world", ("END",)), ("hello ", True))
        # Match at index 0
        self.assertEqual(apply_stop_sequences("END of text", ("END",)), ("", True))
        # Earliest match wins regardless of tuple order
        self.assertEqual(
            apply_stop_sequences("alpha\n\nbeta END gamma WORLD", ("WORLD", "END", "\n\n")),
            ("alpha", True),
        )
        # Overlapping stop sequences at same index
        self.assertEqual(
            apply_stop_sequences("prefix foo bar", ("foobar", "foo")),
            ("prefix ", True),
        )
        # Unicode / CJK stop sequence
        self.assertEqual(
            apply_stop_sequences("第一句。结束之后的内容", ("结束",)),
            ("第一句。", True),
        )
        # Defensive ignore of empty stop sequence
        self.assertEqual(apply_stop_sequences("abc", ("",)), ("abc", False))
        self.assertEqual(apply_stop_sequences("abcEND", ("", "END")), ("abc", True))


if __name__ == "__main__":
    unittest.main()
