"""Unit tests for DesktopContinuations resume hit-rate, miss taxonomy, SchemaError diag, and local title bypass."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from windowbridge.api.agent_history import CallJournal, normalize_history
from windowbridge.api.agent_turn import (
    ASTRA,
    AgentConfig,
    DesktopContinuations,
    finish_agent,
    maybe_local_title,
    prepare_agent,
)
from windowbridge.api.ledger import Ledger
from windowbridge.api.tool_catalog import build_catalog
from windowbridge.responses_protocol import Invalid


def _make_journal():
    return SimpleNamespace(lookup=lambda _scope, _cid: None)


def _user_body(text="Hello", *, model=ASTRA, effort="medium", max_output_tokens=4096, fmt=None, instructions=None, session="sess_1", tools=None):
    body = {
        "model": model,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": text}]}],
        "store": False,
        "reasoning": {"effort": effort},
        "client_metadata": {"session_id": session},
        "prompt_cache_key": "branch_1",
        "max_output_tokens": max_output_tokens,
    }
    if tools is not None:
        body["tools"] = tools
    if fmt is not None:
        body["text"] = {"format": fmt}
    if instructions is not None:
        body["instructions"] = instructions
    return body


def _prep(body, *, lane="A", gen="gen_1", desktop=True):
    cfg = AgentConfig(frozenset({"exec"}))
    call = prepare_agent(
        body,
        cfg,
        _make_journal(),
        "owner_1",
        route=(lane, gen),
        desktop=desktop,
    )
    call.verified_child_handle = "handle_abc_123"
    return call


class ResumeTaxonomyAndFixesTests(unittest.TestCase):
    def test_stateless_text_split_reply_and_duplicate_context(self):
        base = {"model": ASTRA, "store": False, "input": "First question"}
        first = _prep(base)
        cont = DesktopContinuations()
        cont.remember(first, [], 10, assistant_text="answer\r\nline")
        replay = [
            {"role": "user", "content": base["input"]},
            {"role": "assistant", "content": [{"type": "output_text", "text": "answer\n"},
                                              {"type": "output_text", "text": "line"}]},
            {"role": "user", "content": "next"},
        ]
        second = _prep({**base, "input": replay})
        self.assertNotEqual(first.agent_journal_base, second.agent_journal_base)
        self.assertNotIn("First question", cont.claim(second, 11))
        self.assertIsNone(cont.claim(second, 12))
        developer = {"role": "developer", "content": "Keep text intact"}
        user = {"role": "user", "content": "Repeated request"}
        repeat = _prep({**base, "input": [developer, developer, user, user]})
        self.assertEqual(repeat.agent_prompt.count("Keep text intact"), 1)
        self.assertEqual(repeat.agent_prompt.count("Repeated request"), 2)
        self.assertEqual(len(repeat.agent_turn[1].items), 4)

    def test_persisted_branches_independently_consumed_and_preference_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite"
            cache = DesktopContinuations(ledger=Ledger(path))
            def followup(index):
                body = _user_body(f"task-{index}")
                body["input"].extend([{"role": "assistant", "content": f"reply-{index}"},
                                      {"role": "user", "content": "continue"}])
                return _prep(body)

            for index in range(5):
                first = _prep(_user_body(f"task-{index}"))
                first.verified_child_handle = f"distinct-handle-{index}"
                cache.remember(first, [], 10, assistant_text=f"reply-{index}")
            self.assertNotIn(b"distinct-handle-", path.read_bytes())
            reopened = DesktopContinuations(ledger=Ledger(path))
            self.assertIsNone(reopened.claim(followup(0), 11))
            call = followup(2)
            with patch.object(reopened, "_load_persisted", wraps=reopened._load_persisted) as read:
                for _ in range(20):
                    self.assertEqual(reopened.preferred_lane(call, 11, (("A", "gen_1"),)), "A")
                self.assertEqual(read.call_count, 1)
            for index in (2, 4, 3, 1):
                cache = DesktopContinuations(ledger=Ledger(path))
                call = followup(index)
                self.assertIsNotNone(cache.claim(call, 12))
                self.assertEqual(call.astra_child["handle"], f"distinct-handle-{index}")
                self.assertIsNone(cache.claim(followup(index), 13))

    def test_tool_delta_preserves_verified_result_and_followup_without_repeating_arguments(self):
        cfg = AgentConfig(frozenset({"read"}), frozenset({"read"}))
        base = _user_body("read both", tools=[{"type": "custom", "name": "read"}])
        base["parallel_tool_calls"] = True
        journal = CallJournal()

        def prepare(body):
            return prepare_agent(body, cfg, journal, "me", route=("A", "g"), desktop=True)

        call = prepare(base)
        call.verified_child_handle = "handle1"
        catalog = call.agent_turn[2]
        args = "long-original-argument" * 180
        proposal = {"type": "dotwindow.agent.proposal.v3", "request_id": call.id,
                    "catalog_id": catalog.catalog_id, "actions": [
                        {"tool_ref": catalog.entries[0].ref, "kind": "custom", "input": args + str(i)}
                        for i in range(2)]}
        actions = finish_agent(call, json.dumps(proposal))["output"]
        journal.record(call.agent_journal_base + call.agent_route, call.agent_turn[1], actions)
        cache = DesktopContinuations()
        cache.remember(call, actions, 1)
        output = "资料齐全" * 200
        results = [{"type": "custom_tool_call_output", "call_id": a["call_id"], "output": output}
                   for a in reversed(actions)]
        rows = [*base["input"], *actions, *results, {"role": "user", "content": "also summarize"}]
        replay = prepare({**base, "input": rows})
        journal.admit(replay.agent_journal_base + replay.agent_route, replay.agent_turn[1])
        delta = cache.claim(replay, 2)
        self.assertNotIn(args, delta)
        self.assertEqual(delta.count(output), 1)
        self.assertIn("also summarize", delta)
        payload = json.loads(delta.splitlines()[-1])
        self.assertEqual([r["action_index"] for r in payload["tool_results"]], [2, 1])
        self.assertEqual(payload["tool_results"][1]["same_output_as_action"], 2)
        self.assertGreater(replay.resume_saved_bytes, len(args) * 2)
        results[0]["output"] = "altered"
        with self.assertRaises(Invalid):
            prepare({**base, "input": rows})

    def test_schema_error_diag_propagated_from_prepare_agent(self):
        bad_schema = {
            "type": "json_schema",
            "strict": True,
            "name": "out",
            "schema": {
                "type": "object",
                "properties": {"x": {"type": "string", "if": {"const": "a"}}},
                "required": ["x"],
                "additionalProperties": False,
            },
        }
        with self.assertRaises(Invalid) as ctx:
            _prep(_user_body("Hi", fmt=bad_schema))
        exc = ctx.exception
        self.assertEqual(exc.param, "text.format.schema")
        self.assertIsInstance(getattr(exc, "diag", None), dict)
        self.assertIn("keyword", exc.diag)
        self.assertEqual(exc.diag["keyword"], "if")
        self.assertIn("if", str(exc))

    def test_zero_tools_auto_choice_uses_simplified_prompt(self):
        call = _prep(_user_body("Write a concise title", effort="low", max_output_tokens=64, tools=[]))
        self.assertIn("No tools are available.", call.agent_prompt)

    def test_resume_reply_with_commentary_phase_crlf_boilerplate_and_new_limit(self):
        cont = DesktopContinuations(ttl=600)
        now = time.time()
        c1 = _prep(_user_body("First question", max_output_tokens=1024))
        reply_text = "Line 1\r\nLine 2"
        cont.remember(c1, [], now, assistant_text=reply_text)

        # Follow-up replays assistant reply with phase='commentary', LF newlines,
        # stock boilerplate developer message, and changed max_output_tokens.
        b2 = _user_body("Follow-up question " + ("x" * 200), max_output_tokens=2048)
        b2["input"] = [
            {"role": "user", "content": [{"type": "input_text", "text": "First question"}]},
            {
                "role": "assistant",
                "phase": "commentary",
                "content": [{"type": "output_text", "text": "Line 1\nLine 2"}],
            },
            {
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": "<permissions instructions>sandbox rules</permissions instructions>",
                    }
                ],
            },
            {"role": "user", "content": [{"type": "input_text", "text": "Follow-up question " + ("x" * 200)}]},
        ]
        # Make full prompt longer than delta prompt so saved > 0
        b2["instructions"] = "Extra system context. " * 40
        c2 = _prep(b2)
        # Keep prefix aligned by remembering c1 with same instructions
        c1b = _prep({**_user_body("First question", max_output_tokens=1024), "instructions": b2["instructions"]})
        c1b.verified_child_handle = "handle_def_456"
        cont.remember(c1b, [], now, assistant_text=reply_text)

        delta = cont.claim(c2, now + 1)
        self.assertIsNotNone(delta, f"expected hit, got miss={cont.last_miss_reason}")
        self.assertEqual(c2.resume_status, "hit")
        self.assertGreater(c2.resume_saved_bytes, 0)
        self.assertIn('"max_output_tokens":2048', delta)

    def test_saved_le_zero_preserves_pending_continuation(self):
        cont = DesktopContinuations(ttl=600)
        now = time.time()
        c1 = _prep(_user_body("Hello"))
        cont.remember(c1, [], now, assistant_text="Hi there")
        # Huge user tail makes delta prompt larger than full prompt (or artificially set agent_prompt tiny).
        b2 = _user_body("Next")
        b2["input"] = [
            {"role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
            {"role": "assistant", "content": [{"type": "output_text", "text": "Hi there"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "Next"}]},
        ]
        c2 = _prep(b2)
        c2.agent_prompt = "tiny"
        self.assertIsNone(cont.claim(c2, now + 1))
        self.assertEqual(cont.last_miss_reason, "no_byte_savings")
        self.assertEqual(c2.resume_miss_reason, "no_byte_savings")
        # Continuation MUST still be present in pending!
        self.assertEqual(len(cont.pending), 1)

    def test_miss_reason_taxonomy_and_zero_leak(self):
        cont = DesktopContinuations(ttl=10)
        now = time.time()
        secret = "SUPER_SECRET_USER_TEXT_98765"

        # no_contract
        c_no = _prep(_user_body(secret), desktop=False)
        self.assertIsNone(cont.claim(c_no, now))
        self.assertEqual(cont.last_miss_reason, "no_contract")

        # no_candidate
        c1 = _prep(_user_body(secret))
        self.assertIsNone(cont.claim(c1, now))
        self.assertEqual(cont.last_miss_reason, "no_candidate")

        # remember + scope_mismatch:effort + expired
        cont.remember(c1, [], now, assistant_text="ok")
        c_eff = _prep(_user_body(secret, effort="low"))
        self.assertIsNone(cont.claim(c_eff, now + 1))
        self.assertEqual(cont.last_miss_reason, "scope_mismatch:effort")

        # contract_mismatch:session_id
        c_sess = _prep(_user_body(secret, session="sess_2"))
        self.assertIsNone(cont.claim(c_sess, now + 1))
        self.assertEqual(cont.last_miss_reason, "contract_mismatch:session_id")

        # expired
        self.assertIsNone(cont.claim(c1, now + 20))
        self.assertEqual(cont.last_miss_reason, "expired")

        # Ensure zero payload leaked into miss reasons
        self.assertNotIn(secret, json.dumps(cont.miss_reasons))

        # prefix_mismatch & tail_shape_mismatch & reply_digest_mismatch
        t_base = now + 30
        c_base = _prep(_user_body("Alpha"))
        c_base.verified_child_handle = "handle_alpha_unique_001"
        cont.remember(c_base, [], t_base, assistant_text="Reply A")

        b_mut = _user_body("Beta")
        b_mut["input"] = [
            {"role": "user", "content": [{"type": "input_text", "text": "Alpha MUTATED"}]},
            {"role": "assistant", "content": [{"type": "output_text", "text": "Reply A"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "Beta"}]},
        ]
        self.assertIsNone(cont.claim(_prep(b_mut), t_base + 1))
        self.assertEqual(cont.last_miss_reason, "prefix_mismatch")

        b_rep = _user_body("Beta")
        b_rep["input"] = [
            {"role": "user", "content": [{"type": "input_text", "text": "Alpha"}]},
            {"role": "assistant", "content": [{"type": "output_text", "text": "Reply WRONG"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "Beta"}]},
        ]
        self.assertIsNone(cont.claim(_prep(b_rep), t_base + 1))
        self.assertEqual(cont.last_miss_reason, "reply_digest_mismatch")

        b_dev = _user_body("Beta")
        b_dev["input"] = [
            {"role": "user", "content": [{"type": "input_text", "text": "Alpha"}]},
            {"role": "assistant", "content": [{"type": "output_text", "text": "Reply A"}]},
            {"role": "developer", "content": [{"type": "input_text", "text": "Real custom developer directive."}]},
            {"role": "user", "content": [{"type": "input_text", "text": "Beta"}]},
        ]
        self.assertIsNone(cont.claim(_prep(b_dev), t_base + 1))
        self.assertEqual(cont.last_miss_reason, "tail_shape_mismatch")

    def test_duplicate_handle_skip_counter(self):
        cont = DesktopContinuations(ttl=600)
        now = time.time()
        c1 = _prep(_user_body("One"))
        c1.verified_child_handle = "same_handle_xyz"
        cont.remember(c1, [], now, assistant_text="Reply 1")
        c2 = _prep(_user_body("Two"))
        c2.verified_child_handle = "same_handle_xyz"
        cont.remember(c2, [], now + 1, assistant_text="Reply 2")
        self.assertEqual(cont.remember_skips.get("duplicate_handle"), 1)


class LocalTitleBypassTests(unittest.TestCase):
    def _hist_cat(self, body):
        hist = normalize_history(body, lookup=lambda _c: None, desktop=True)
        cat = build_catalog(body, allowed=frozenset({"exec"}), parallel_safe=frozenset())
        return hist, cat

    def test_default_off_even_for_exact_title_prompt(self):
        body = _user_body(
            "Fix parser crash",
            effort="low",
            max_output_tokens=64,
            tools=[],
            instructions="Generate a concise title for this conversation. Do not answer the user; output only the title.",
        )
        hist, cat = self._hist_cat(body)
        self.assertIsNone(maybe_local_title(body, hist, cat, enabled=False, desktop_priority=True))

    def test_real_user_turn_asking_for_title_without_system_instruction_is_not_bypassed(self):
        body = _user_body(
            "Generate a title for my essay about distributed systems",
            effort="low",
            max_output_tokens=128,
            tools=[],
            instructions="You are a helpful coding assistant.",
        )
        hist, cat = self._hist_cat(body)
        self.assertIsNone(maybe_local_title(body, hist, cat, enabled=True, desktop_priority=True))

    def test_exact_title_gen_plain_and_schema_and_secret_redaction(self):
        tok = "tok_" + ("A" * 44)
        body = _user_body(
            f"Fix bug using {tok} now",
            effort="low",
            max_output_tokens=64,
            tools=[],
            instructions="Generate a concise title for this conversation. Do not answer the user; output only the title.",
        )
        hist, cat = self._hist_cat(body)
        out = maybe_local_title(body, hist, cat, enabled=True, desktop_priority=True, redact=tok)
        self.assertIsInstance(out, str)
        self.assertNotIn(tok, out)
        self.assertIn("[REDACTED]", out)

        # Explicit Idempotency-Key disables bypass
        self.assertIsNone(
            maybe_local_title(
                body, hist, cat,
                enabled=True, desktop_priority=True,
                has_explicit_idempotency_key=True,
            )
        )

        # Strict {"title": string} JSON schema
        fmt = {
            "type": "json_schema",
            "strict": True,
            "name": "thread_title",
            "schema": {
                "type": "object",
                "properties": {"title": {"type": "string"}},
                "required": ["title"],
                "additionalProperties": False,
            },
        }
        sbody = _user_body(
            "Refactor scheduler queue",
            effort="low",
            max_output_tokens=64,
            tools=[],
            fmt=fmt,
            instructions="Create a short title for this chat.",
        )
        shist, scat = self._hist_cat(sbody)
        from windowbridge.responses_schema import compile_schema

        compiled = compile_schema(fmt["schema"])
        sout = maybe_local_title(
            sbody, shist, scat,
            enabled=True, desktop_priority=True,
            output_schema=compiled,
        )
        self.assertEqual(json.loads(sout), {"title": "Refactor scheduler queue"})

        # text.format={"type": "json_object"} must NOT bypass with unquoted plain text
        jbody = _user_body(
            "Summarize this",
            effort="low",
            max_output_tokens=64,
            tools=[],
            fmt={"type": "json_object"},
            instructions="Generate a short title. Return only the JSON.",
        )
        jhist, jcat = self._hist_cat(jbody)
        self.assertIsNone(maybe_local_title(jbody, jhist, jcat, enabled=True, desktop_priority=True))

        # Developer msg starting with Codex phrase + custom directive must NOT skip as boilerplate
        cont = DesktopContinuations(ttl=600)
        now = time.time()
        c_b = _prep(_user_body("Base"))
        c_b.verified_child_handle = "handle_custom_dev_01"
        cont.remember(c_b, [], now, assistant_text="Ok")
        b_cdev = _user_body("Next")
        b_cdev["input"] = [
            {"role": "user", "content": [{"type": "input_text", "text": "Base"}]},
            {"role": "assistant", "content": [{"type": "output_text", "text": "Ok"}]},
            {
                "role": "developer",
                "content": [{"type": "input_text", "text": "You are Codex, an agent based on GPT-6. Custom rule: stay strict."}],
            },
            {"role": "user", "content": [{"type": "input_text", "text": "Next"}]},
        ]
        self.assertIsNone(cont.claim(_prep(b_cdev), now + 1))
        self.assertEqual(cont.last_miss_reason, "tail_shape_mismatch")

    def test_streaming_local_title_bypass_returns_sse_without_lane_a(self):
        import http.client
        import secrets

        from windowbridge.api.http import start_native

        tok = secrets.token_urlsafe(36)
        srv, pending = start_native(
            0,
            tok,
            codex_agent=AgentConfig(frozenset({"exec"})),
            local_title_bypass=True,
        )
        try:
            pending.desktop_priority = True
            pending.verified_generations = {"A": "gen_1"}
            port = srv.server_address[1]
            payload = json.dumps(
                {
                    "model": ASTRA,
                    "input": [{"role": "user", "content": [{"type": "input_text", "text": "Fix login bug"}]}],
                    "store": False,
                    "stream": True,
                    "tools": [],
                    "reasoning": {"effort": "low"},
                    "max_output_tokens": 64,
                    "instructions": "Generate a concise title for this conversation. Do not answer the user; output only the title.",
                }
            ).encode("utf-8")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/v1/responses",
                    body=payload,
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                )
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("X-DotWindow-Local-Bypass"), "title")
                self.assertIn("event: response.completed", body)
                self.assertIn("Fix login bug", body)
            finally:
                conn.close()
            self.assertEqual(pending.queue_snapshot()["in_flight"], 0)
            self.assertEqual(pending.queue_snapshot()["queued_total"], 0)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
