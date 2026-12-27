"""Pinned top-level field policy on Dot's normal route (not an official paid gateway)."""

import unittest

from windowbridge.api.capabilities import (
    CHAT,
    CHAT_LOCAL,
    RESPONSES,
    RESPONSES_LOCAL,
    native_fields,
)
from windowbridge.responses_protocol import Invalid


class CapabilitiesTest(unittest.TestCase):
    def test_all_normative_keys_have_known_behavior_or_named_error(self):
        self.assertEqual((len(RESPONSES), len(CHAT)), (35, 37))
        # HTTP resource lifecycle and credits operate outside the generation codec.
        common = {"store", "metadata", "stream_options"}
        for spec, local, pre, chat in [
            (
                RESPONSES,
                RESPONSES_LOCAL,
                common | {"background", "conversation", "previous_response_id"},
                False,
            ),
            (CHAT, CHAT_LOCAL, common, True),
        ]:
            for key in spec - local - pre:
                with self.subTest(key=key, chat=chat), self.assertRaises(Invalid) as e:
                    native_fields({key: 1}, chat)
                self.assertEqual(
                    (e.exception.code, e.exception.param),
                    ("unsupported_parameter", key),
                )

    def test_stream_usage_never_fabricated(self):
        for requested in (True, 1, "false", None):
            with self.assertRaises(Invalid) as e:
                native_fields(
                    {"stream": True, "stream_options": {"include_usage": requested}},
                    True,
                )
            self.assertEqual(e.exception.param, "stream_options.include_usage")
        self.assertEqual(
            native_fields(
                {"stream": True, "stream_options": {"include_usage": False}}, True
            ),
            {"stream": True},
        )

    def test_unknown_key_not_dropped(self):
        with self.assertRaises(Invalid) as e:
            native_fields({"future_sdk_parameter": True}, False)
        self.assertEqual(e.exception.param, "future_sdk_parameter")
    def test_cache_hint_does_not_enter_model_input(self):
        for chat in (False, True):
            for key in ("session-123", None):
                self.assertEqual(native_fields({"prompt_cache_key":key},chat),{})
            for key in (False, {}, "x"*257):
                with self.assertRaises(Invalid):
                    native_fields({"prompt_cache_key":key},chat)

    def test_harness_only_optional_client_tools(self):
        from windowbridge.api.capabilities import harness_text
        body=dict(stream=True,store=False,prompt_cache_key="session",input="hello",reasoning={"effort":"none"},tools=[{"type":"function","name":"example"}])
        result=harness_text(body)
        self.assertEqual(result["tool_choice"],"none")
        self.assertNotIn("tools",result)
        self.assertNotIn("reasoning",result)
        self.assertIn("tools",body)
        for change in (dict(tool_choice="required"),dict(tools=[dict(type="web_search")]),dict(input=[dict(type="function_call_output")])):
            with self.assertRaises(Invalid):
                harness_text({**body,**change})

    def test_harness_generation_controls_are_only_hints(self):
        from windowbridge.api.capabilities import harness_text
        original=dict(stream=True,store=False,prompt_cache_key="session",input="hello",model="dot-window")
        hints=dict(max_output_tokens=8192,temperature=0.7,top_p=0.9,reasoning={"effort":"medium","summary":"auto"},include=["reasoning.encrypted_content"])
        body={**original, **hints}
        self.assertEqual(harness_text(body),dict(original,tool_choice="none"))
        self.assertEqual(body["max_output_tokens"],8192)
        for bad in (0,-4,True,"100",1.5):
            with self.assertRaises(Invalid):
                harness_text(dict(original,max_output_tokens=bad))
        for different in (dict(stream=False),dict(store=True),dict(prompt_cache_key=None)):
            self.assertIn("max_output_tokens",harness_text({**body,**different}))
        with self.assertRaises(Invalid):
            native_fields({"max_output_tokens":8192},False)

    def test_harness_astra_allows_max_and_ultra_efforts(self):
        import http.client
        import json
        import os
        import threading
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from windowbridge.api.capabilities import harness_text
        from windowbridge.api.http import start_native
        from windowbridge.responses_protocol import completed

        for effort in ("max", "ultra"):
            body = dict(stream=True, store=False, prompt_cache_key="s", input="hi", reasoning={"effort": effort})
            self.assertNotIn("reasoning", harness_text(body))

        token = "H" * 48
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"DOTWINDOW_API_HARNESS_TEXT": "1"}):
            server, pending = start_native(
                0, token, lanes=("A",), resource_path=Path(tmp) / "res.sqlite", full_parity=True
            )
            stop = threading.Event()
            seen = []
            verified = {"A": "gen_A"}
            pending.verified_lanes = ("A",)
            pending.verified_generations = verified

            def worker():
                while not stop.is_set():
                    got = pending.get_for(verified)
                    if not got:
                        stop.wait(0.01)
                        continue
                    call, lane = got
                    if not pending.dispatch(call):
                        continue
                    call.route = (lane, call.native_lease.generation, call.native_lease.mid)
                    pending.sent(call)
                    pending.taken(call)
                    seen.append(call.astra_child)
                    reply = json.dumps({
                        "mid": call.native_lease.mid,
                        "alias": call.astra_child["alias"],
                        "ok": True,
                        "handle": "h_" + call.astra_child["effort"],
                        "model": call.astra_child["model"],
                        "reasoning_effort": call.astra_child["effort"],
                        "reply": "ok-" + call.astra_child["effort"],
                    })
                    call.finish(200, completed(call, reply))
                    pending.acknowledge(call)

            t = threading.Thread(target=worker, daemon=True)
            t.start()
            try:
                for effort in ("max", "ultra"):
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    conn.request(
                        "POST",
                        "/v1/responses",
                        json.dumps({
                            "model": "gpt-6.2-astra",
                            "store": False,
                            "stream": True,
                            "prompt_cache_key": "astra-effort-test",
                            "reasoning": {"effort": effort},
                            "input": [{"role": "user", "content": "hi"}],
                        }),
                        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    )
                    with conn.getresponse() as resp:
                        raw = resp.read().decode("utf-8")
                        self.assertEqual(resp.status, 200, raw)
                        self.assertIn("response.completed", raw)
                    conn.close()

                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                conn.request(
                    "POST",
                    "/v1/responses",
                    json.dumps({
                        "model": "gpt-6.2-astra",
                        "store": False,
                        "stream": True,
                        "prompt_cache_key": "astra-effort-test",
                        "reasoning": {"effort": "persistent"},
                        "input": [{"role": "user", "content": "hi"}],
                    }),
                    {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                )
                with conn.getresponse() as resp:
                    self.assertEqual(resp.status, 400)
                conn.close()
                self.assertEqual([c["effort"] for c in seen], ["max", "ultra"])
            finally:
                stop.set()
                t.join(2)
                server.shutdown()
                server.server_close()
