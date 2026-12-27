"""M0/M1 local contracts: explicit Dot profile and content-free lineage."""

import http.client
import json
import secrets
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from windowbridge.api.agent_history import History
from windowbridge.api.agent_turn import AgentConfig
from windowbridge.api.profiles import Profile
from windowbridge.api.session_ledger import SessionLedger, identity
from windowbridge.api.tool_catalog import build_catalog
from windowbridge.api.workspace_controller import NativeController
from windowbridge.responses_protocol import MODEL


class ProfileTests(unittest.TestCase):
    def test_backend_model_and_tool_choices_are_separate(self):
        config = AgentConfig(frozenset({"fixture.read"}))
        profile = Profile.codex_desktop(config, models=("gpt-6.2-astra",))
        self.assertEqual(profile.backend, "dot")
        self.assertEqual(profile.client, "codex_desktop")
        self.assertIsNone(profile.select_model(MODEL))
        self.assertEqual(
            profile.select_model("gpt-6.2-astra"), "gpt-6.2-astra"
        )
        self.assertEqual(profile.tools.allowed, config.allowed)
        with self.assertRaises(ValueError):
            Profile("official", "codex_desktop", frozenset({MODEL}), config)
        with self.assertRaises(ValueError):
            Profile.codex_desktop(config, models=("unlisted",))

    def test_environment_cannot_enable_paid_backend(self):
        with self.assertRaises(ValueError):
            Profile("official", "codex_desktop", frozenset({MODEL}), AgentConfig(frozenset({"read"})))


def turn_call(scope, *, digest="history"):
    call = SimpleNamespace(
        id="a" * 32,
        agent_turn=(
            scope,
            History((), "", digest, (), {}, ()),
            SimpleNamespace(catalog_id="catalog_" + "c" * 64),
        ),
    )
    return call


class SessionLedgerTests(unittest.TestCase):
    def test_bounded_lineage_only_retires_terminal_rows_and_reuses_metadata(self):
        from unittest.mock import patch

        from windowbridge.api.ledger import Ledger, ResourceError

        with TemporaryDirectory() as tmp:
            for store in (None, Ledger(Path(tmp) / "bounded.db")):
                log = SessionLedger(store, capacity=3)
                base = ("me", "case", MODEL, "medium", "policy")
                def add(n, base=base, log=log):
                    call = turn_call(base)
                    call.id = str(n)
                    log.begin("me", call)
                    return call

                first, second, third = add(1), add(2), add(3)
                with self.assertRaises(ResourceError):
                    add(4)
                log.finish("me", second, "completed")
                for n in range(4, 12):
                    current = add(n)
                    log.finish("me", current, "completed")
                self.assertEqual([t.response_id for t in log.turns("me")], ["resp_1", "resp_3", "resp_11"])
                self.assertLessEqual(len(log._terminal_cache), 3)
                log.finish("me", first, "cancelled")
                log.finish("me", third, "failed")
                self.assertEqual(log.summary("me")["active"], 0)
                if store:
                    with patch.object(store, "get", wraps=store.get) as get:
                        self.assertEqual(log.summary("me")["turns"], 3)
                        get.assert_not_called()

    def test_history_actions_results_and_publication_are_content_free(self):
        from windowbridge.api.agent_history import CallJournal
        from windowbridge.api.agent_turn import prepare_agent
        from windowbridge.api.bridge import complete
        from windowbridge.api.runtime import NativeRuntime

        journal = CallJournal()
        lineage = SessionLedger()
        config = AgentConfig(frozenset({"read"}))
        runtime = NativeRuntime(
            on_reserve=lambda call: lineage.reserve("owner", call),
            on_terminal=lambda call, state: lineage.finish("owner", call, state),
        )
        self.addCleanup(runtime.close)
        leases = {"A": "gen"}
        transcript = "sensitive prompt"
        for index in range(2):
            call = prepare_agent(
                {
                    "model": MODEL,
                    "input": transcript,
                    "store": False,
                    "prompt_cache_key": "session",
                    "tools": [{"type": "custom", "name": "read"}],
                },
                config, journal, "owner", candidates=(("A", "gen"),),
            )
            runtime.admit(call, owner="owner", operation="responses", digest=str(index) * 64)
            lineage.begin("owner", call)
            runtime.get_for(leases)
            runtime.dispatch(call)
            call.route = ("A", "gen", call.native_lease.mid)
            catalog = call.agent_turn[2]
            proposal = json.dumps({
                "type": "dotwindow.agent.proposal.v3", "request_id": call.id,
                "catalog_id": catalog.catalog_id,
                "actions": [{"tool_ref": "t01", "kind": "custom", "input": "secret-argument"}],
            })
            result = complete(call, proposal)
            action = result["output"][0]
            lineage.publish("owner", call, [action])
            journal.record(call.agent_turn[0], call.agent_turn[1], [action])
            turn = lineage.get("owner", call.native_rid)
            self.assertEqual(turn.action_count, index + 1)
            call.finish(200, result)
            runtime.acknowledge(call)
            self.assertIsNone(runtime.get_for(leases))
            output = {
                "type": "custom_tool_call_output", "call_id": action["call_id"],
                "output": "secret-result",
            }
            transcript = [
                {"role": "user", "content": "sensitive prompt"}, action, output,
            ]
        self.assertEqual(
            (turn.action_count, turn.result_count), (2, 1)
        )
        serialized = json.dumps(turn.__dict__)
        for value in ("sensitive prompt", "secret-argument", "secret-result"):
            self.assertNotIn(value, serialized)

    def exercise(self, ledger):
        owner = "verified-owner"
        base = (owner, "client-session", MODEL, "medium", "policy")
        call = turn_call(base)
        sid, branch = identity(base)
        self.assertNotEqual(sid, branch)
        self.assertEqual(sid, identity((*base[:4], "new-policy"))[0])
        self.assertNotEqual(sid, identity((owner, "new-session", *base[2:]))[0])
        self.assertNotEqual(branch, identity((*base[:4], "new-policy"))[1])
        original = ledger.begin(owner, call)
        self.assertEqual(original.session_id, sid)
        with self.assertRaises(ValueError):
            ledger.begin(owner, call)
        call.native_lease = SimpleNamespace(lane="A", generation="gen-a", mid="mid-a")
        reserved = ledger.reserve(owner, call)
        self.assertEqual((reserved.state, reserved.lane), ("reserved", "A"))
        self.assertEqual(ledger.finish(owner, call, "completed").state, "completed")
        self.assertEqual(ledger.summary(owner)["sessions"], 1)
        self.assertEqual(ledger.summary(owner)["terminals"]["completed"], 1)
        with self.assertRaises(ValueError):
            ledger.finish(owner, call, "failed")
        call.native_lease = SimpleNamespace(lane="B", generation="gen-b", mid="mid-b")
        with self.assertRaises(ValueError):
            ledger.reserve(owner, call)

    def test_memory_lineage_and_immutable_terminal(self):
        self.exercise(SessionLedger())

    def test_durable_lineage_reopens_without_content(self):
        with TemporaryDirectory() as tmp:
            from windowbridge.api.ledger import Ledger

            self.exercise(SessionLedger(Ledger(Path(tmp) / "journal.sqlite")))

    def test_persistent_rows_contain_metadata_not_content(self):
        with TemporaryDirectory() as tmp:
            from windowbridge.api.ledger import Ledger

            path = Path(tmp) / "journal.sqlite"
            raw_db = Ledger(path)
            ledger = SessionLedger(raw_db)
            history = History(
                (
                    {"type": "message", "content": "DO_NOT_STORE_CONTENT"},
                    {"type": "function_call", "call_id": "call", "arguments": "secret-argument"},
                    {"type": "function_call_output", "call_id": "call", "output": "secret-result"},
                ),
                "",
                "history",
                (),
                {"call": "result-digest"},
                (),
            )
            call = turn_call(("owner", "session", MODEL, "medium", "policy"))
            call.agent_turn = (*call.agent_turn[:1], history, call.agent_turn[2])
            ledger.begin("owner", call)
            call.native_lease = SimpleNamespace(
                lane="A", generation="gen-a", mid="mid-a"
            )
            ledger.reserve("owner", call)
            raw = path.read_bytes()
            for value in (
                "DO_NOT_STORE_CONTENT",
                "secret-argument",
                "secret-result",
            ):
                self.assertNotIn(value.encode(), raw)

    def test_durable_startup_reconciles_scheduler_terminals(self):
        from windowbridge.api.agent_history import CallJournal
        from windowbridge.api.agent_turn import prepare_agent
        from windowbridge.api.http import start_native

        with TemporaryDirectory() as tmp:
            token = "x" * 43
            path = Path(tmp) / "journal.sqlite"
            profile = Profile.codex_desktop(AgentConfig(frozenset({"read"})))
            server, runtime = start_native(
                0, token, resource_path=path, profile=profile
            )
            call = prepare_agent(
                {
                    "model": MODEL,
                    "input": "synthetic restart input",
                    "store": False,
                    "prompt_cache_key": "restart",
                    "tools": [{"type": "custom", "name": "read"}],
                },
                profile.tools,
                CallJournal(),
                runtime.owner_scope,
                candidates=(("A", "gen"),),
            )
            runtime.admit(
                call,
                owner=runtime.owner_scope,
                operation="responses",
                digest="a" * 64,
            )
            runtime.session_ledger.begin(runtime.owner_scope, call)
            runtime.reject_revoked({"A"})
            runtime.session_ledger.finish(runtime.owner_scope, call, "failed")
            self.assertEqual(
                runtime.session_ledger.get(runtime.owner_scope, call.native_rid).state,
                "failed",
            )
            server.shutdown()
            server.server_close()
            server, runtime = start_native(
                0, token, resource_path=path, profile=profile
            )
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            self.assertEqual(
                runtime.session_ledger.get(runtime.owner_scope, call.native_rid).state,
                "failed",
            )

    def test_missing_and_foreign_turns_are_not_invented(self):
        ledger = SessionLedger()
        call = turn_call(("owner", "branch", MODEL, "medium", "policy"))
        self.assertIsNone(ledger.get("owner", "resp_missing"))
        self.assertIsNone(ledger.finish("owner", call, "completed"))
        self.assertEqual(ledger.summary("other")["turns"], 0)


class ExtendedToolTests(unittest.TestCase):
    def test_metadata_and_output_schema_are_preserved(self):
        tool = {
            "type": "function",
            "name": "wait",
            "async": True,
            "allowed_callers": ["direct", "programmatic"],
            "output_schema": {
                "type": "object",
                "properties": {"cell_id": {"type": "string"}},
                "required": ["cell_id"],
                "additionalProperties": False,
            },
        }
        catalog = build_catalog({"tools": [tool]}, allowed=["wait"])
        entry = catalog.entries[0]
        self.assertTrue(entry.asynchronous)
        self.assertEqual(entry.allowed_callers, ("direct", "programmatic"))
        self.assertIsNotNone(entry.output_schema)
        self.assertEqual(catalog.public()[0]["output_schema"], tool["output_schema"])

    def test_deferred_tool_is_not_a_direct_call_before_discovery(self):
        tool = {"type": "custom", "name": "read", "defer_loading": True}
        catalog = build_catalog({"tools": [tool]}, allowed=["read"])
        self.assertEqual(catalog.public(), [])
        self.assertTrue(catalog.entries[0].deferred)
        with self.assertRaises(ValueError):
            build_catalog(
                {
                    "tools": [tool],
                    "tool_choice": {"type": "custom", "name": "read"},
                },
                allowed=["read"],
            )


class DesktopProfileHTTPTests(unittest.TestCase):
    def setUp(self):
        self.token = secrets.token_urlsafe(32)
        self.profile = Profile.codex_desktop(
            AgentConfig(frozenset({"read"})), models=("gpt-6.2-astra",)
        )
        self.server, self.runtime = __import__(
            "windowbridge.responses_api", fromlist=["start"]
        ).start(0, self.token, native=True, profile=self.profile)
        self.runtime.verified_generations = {"A": "synthetic-generation"}
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=5
        )
        try:
            conn.request(
                method,
                path,
                None if body is None else json.dumps(body),
                {
                    "Authorization": "Bearer " + self.token,
                    "Content-Type": "application/json",
                },
            )
            response = conn.getresponse()
            return response.status, json.loads(response.read()), response.headers
        finally:
            conn.close()

    def test_profile_selects_only_configured_dot_models(self):
        status, body, _ = self.request("GET", "/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual(
            [entry["id"] for entry in body["data"]], ["gpt-6.2-astra"]
        )
        status, body, _ = self.request(
            "POST",
            "/v1/responses",
            {"model": MODEL, "input": "not admitted", "store": False},
        )
        self.assertEqual((status, body["error"]["code"]), (404, "model_not_found"))
        self.assertEqual(self.runtime.scheduler.outstanding(), [])
        self.assertEqual(
            self.runtime.session_ledger.summary(self.runtime.owner_scope)["turns"],
            0,
        )

    def test_http_lineage_has_route_and_no_content_or_bearer(self):
        marker = "DO_NOT_WRITE_THIS_CONTENT_TO_LINEAGE"
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(
                self.request,
                "POST",
                "/v1/responses",
                {
                    "model": "gpt-6.2-astra",
                    "input": marker,
                    "store": False,
                    "prompt_cache_key": "synthetic-session",
                },
            )
            while not self.runtime._calls and not response.done():
                time.sleep(0.005)
            call, lane = self.runtime.get_for({"A": "synthetic-generation"})
            admitted = self.runtime.session_ledger.get(
                self.runtime.owner_scope, call.native_rid
            )
            self.assertEqual(admitted.state, "reserved")
            self.assertEqual((admitted.lane, admitted.generation), (lane, "synthetic-generation"))
            self.assertTrue(self.runtime.dispatch(call))
            call.route = (lane, "synthetic-generation", call.native_lease.mid)
            from windowbridge.api.bridge import complete

            receipt = {
                "mid": call.native_lease.mid,
                "alias": call.astra_child["alias"],
                "ok": True,
                "handle": "synthetic-handle",
                "model": "gpt-6.2-astra",
                "reasoning_effort": call.astra_child["effort"],
                "reply": "SYNTHETIC_RESULT",
            }
            self.assertTrue(call.finish(200, complete(call, json.dumps(receipt))))
            status, result, headers = response.result(timeout=5)
        self.assertEqual((status, headers["X-DotWindow-Streaming"]), (200, "buffered"))
        self.assertEqual(result["model"], "gpt-6.2-astra")
        turn = self.runtime.session_ledger.get(self.runtime.owner_scope, call.native_rid)
        self.assertEqual(turn.state, "completed")
        serialized = json.dumps(turn.__dict__)
        self.assertNotIn(marker, serialized)
        self.assertNotIn(self.token, serialized)
        self.assertNotIn("SYNTHETIC_RESULT", serialized)


class RuntimeLineageTests(unittest.TestCase):
    def setUp(self):
        from windowbridge.api.agent_history import CallJournal
        from windowbridge.api.agent_turn import prepare_agent
        from windowbridge.api.runtime import NativeRuntime

        self.ledger = SessionLedger()
        self.runtime = NativeRuntime(
            on_reserve=lambda call: self.ledger.reserve("owner", call),
            on_terminal=lambda call, state: self.ledger.finish("owner", call, state)
        )
        self.addCleanup(self.runtime.close)
        self.call = prepare_agent(
            {
                "model": MODEL,
                "input": "synthetic input",
                "store": False,
                "prompt_cache_key": "session",
                "tools": [{"type": "custom", "name": "read"}],
            },
            AgentConfig(frozenset({"read"})),
            CallJournal(),
            "owner",
            candidates=(("A", "gen"),),
        )

    def admit(self, key):
        self.runtime.admit(
            self.call,
            owner="owner",
            operation="responses",
            digest="a" * 64,
            key=key,
            on_admit=lambda call, _: self.ledger.begin("owner", call),
        )
        return self.ledger.get("owner", self.call.native_rid)

    def test_queued_cancel_and_revocation_have_terminals(self):
        admitted = self.admit("revoke")
        self.assertEqual(admitted.state, "admitted")
        self.assertEqual(self.runtime.reject_revoked({"A"}), 1)
        self.assertEqual(
            self.ledger.get("owner", self.call.native_rid).state, "failed"
        )
        self.runtime.close()
        self.setUp()
        admitted = self.admit("cancel")
        self.assertEqual(admitted.state, "admitted")
        self.runtime.disconnect("owner", self.call.native_rid)
        self.assertEqual(
            self.ledger.get("owner", self.call.native_rid).state, "cancelled"
        )

    def test_only_validated_route_is_recorded(self):
        self.call.agent_candidates = (("A", "different"),)
        self.admit("route")
        self.assertIsNone(self.runtime.get_for({"A": "gen"}))
        row = self.ledger.get("owner", self.call.native_rid)
        self.assertEqual((row.state, row.lane), ("failed", None))

    def test_reserve_then_cancel_keeps_immutable_route(self):
        self.admit("reserve")
        call, lane = self.runtime.get_for({"A": "gen"})
        self.assertIs(call, self.call)
        row = self.ledger.get("owner", call.native_rid)
        self.assertEqual((row.state, row.lane, row.generation), ("reserved", lane, "gen"))
        self.assertTrue(self.runtime.cancel_active(call))
        self.assertEqual(self.ledger.get("owner", call.native_rid).state, "cancelled")
        with self.assertRaises(ValueError):
            self.ledger.reserve("owner", call)


class FrozenClientContractTests(unittest.TestCase):
    def test_frozen_codex_desktop_and_cli_contract_snapshot(self):
        contract_path = Path(__file__).resolve().parent / "contract" / "codex_desktop_contract.json"
        snapshot = json.loads(contract_path.read_text(encoding="utf-8"))
        self.assertEqual(snapshot["schema_version"], 1)
        self.assertEqual(snapshot["wire_api"], "responses")
        self.assertFalse(snapshot["websocket_requested"])
        for mode in ("exec", "app_server"):
            entry = snapshot["modes"][mode]
            self.assertEqual(entry["profile_values"]["store"], False)
            self.assertEqual(entry["profile_values"]["stream"], True)
            self.assertIn("functions.exec", entry["parseable_tools"])
            self.assertIn("functions.wait", entry["parseable_tools"])
            self.assertIn("functions.request_user_input_async", entry["parseable_tools"])
            # Protected collaboration tools must stay explicitly blocked, never downgraded to plaintext.
            for protected in (
                "collaboration.spawn_agent",
                "collaboration.send_message",
                "collaboration.followup_task",
            ):
                self.assertEqual(
                    entry["rejected_tools"][protected]["code"],
                    "unsupported_protected_tool_schema",
                )
            # Every wire field sent by unmodified Codex must be accepted by agent_turn._FIELDS.
            from windowbridge.api.agent_turn import _FIELDS

            self.assertTrue(set(entry["wire_fields"]) <= _FIELDS)


class DesktopLifecycleAndContinuationTests(unittest.TestCase):
    def test_background_minimized_modal_and_rebind_isolation(self):
        from unittest.mock import patch

        from windowbridge.api.runtime import NativeRuntime
        from windowbridge.responses_api import Call

        state = {
            "stage": "idle",
            "generation": "gen-1",
            "apiTextVersion": 1,
            "apiTextMaxBytes": 720_000,
            "apiEnvelopeMaxBytes": 732_032,
        }
        active_window = [False]
        modal_widget = [object()]
        sent = []
        window = SimpleNamespace(
            states={"A": state},
            verified=lambda lane: lane == "A",
            available=lambda lane, native=True: lane == "A",
            isActiveWindow=lambda: active_window[0],
            task=lambda lane, kind, fn: sent.append((lane, kind)),
            busy={},
        )
        # 1) Manual mode yields cleanly when minimized/inactive or modal open, never dropping queued work.
        rt_manual = NativeRuntime(lanes=("A",))
        self.addCleanup(rt_manual.close)
        ctl_manual = NativeController(window, rt_manual, ("A",), auto_approve=False)
        call_manual = Call("synthetic manual")
        call_manual.request = SimpleNamespace(review="synthetic manual")
        rt_manual.admit(call_manual, owner="owner-1", operation="responses", digest="1" * 64)
        with patch("windowbridge.api.workspace_controller.QApplication.activeModalWidget", side_effect=lambda: modal_widget[0]):
            ctl_manual.pump()
        self.assertEqual(sent, [])
        self.assertFalse(call_manual.reply.done())

        # 2) Auto-approve dispatches cleanly even while minimized/inactive and with modal widgets open.
        rt_auto = NativeRuntime(lanes=("A",))
        self.addCleanup(rt_auto.close)
        ctl_auto = NativeController(window, rt_auto, ("A",), auto_approve=True)
        call_auto = Call("synthetic background")
        call_auto.request = SimpleNamespace(review="synthetic background")
        rt_auto.admit(call_auto, owner="owner-1", operation="responses", digest="2" * 64)
        with patch("windowbridge.api.workspace_controller.QApplication.activeModalWidget", side_effect=lambda: modal_widget[0]):
            ctl_auto.pump()
        self.assertEqual(sent, [("A", "send")])
        self.assertIn("A", ctl_auto.owned)

        # 3) Rebind (generation change) marks active turn uncertain and revokes queued work for new generation.
        ctl_auto.state("A", {"generation": "gen-2", "mid": "foreign-mid", "stage": "answered", "seen": False, "answer": "forged"})
        self.assertEqual(rt_auto.status("owner-1", call_auto.native_rid)["stage"], "uncertain")
        self.assertFalse(call_auto.reply.done())
        state["generation"] = "gen-2"
        queued_after_rebind = Call("queued after rebind")
        queued_after_rebind.request = SimpleNamespace(review="queued after rebind")
        rt_auto.admit(queued_after_rebind, owner="owner-1", operation="responses", digest="3" * 64)
        ctl_auto.pump()
        status, err = queued_after_rebind.reply.result(timeout=1)
        self.assertEqual((status, err["error"]["code"]), (403, "route_revoked"))

    def test_durable_desktop_continuation_survives_restart_and_blocks_fork_or_cross_owner(self):
        from windowbridge.api.agent_history import CallJournal
        from windowbridge.api.agent_turn import (
            DesktopContinuations,
            finish_agent,
            prepare_agent,
        )
        from windowbridge.api.ledger import Ledger
        from windowbridge.api.tool_catalog import MARKER

        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "desktop-cont.sqlite"
            journal = CallJournal(ledger=Ledger(db_path))
            cont = DesktopContinuations(ledger=Ledger(db_path))
            cfg = AgentConfig(frozenset({"read"}))
            tools = [{"type": "custom", "name": "read"}]
            first = prepare_agent(
                {"model": "gpt-6.2-astra", "input": "SECRET_PROMPT_VALUE", "store": False,
                 "prompt_cache_key": "sess-1", "tools": tools},
                cfg, journal, "owner-a", candidates=(("A", "gen-1"),), desktop=True,
            )
            first.agent_turn = ((*first.agent_turn[0], "A", "gen-1"), first.agent_turn[1], first.agent_turn[2])
            first.verified_child_handle = "desktop-handle-1"
            proposal = json.dumps({
                "type": MARKER, "request_id": first.id,
                "catalog_id": first.agent_turn[2].catalog_id,
                "actions": [{"tool_ref": "t01", "kind": "custom", "input": "SECRET_ACTION_INPUT"}],
            })
            action = finish_agent(first, proposal)["output"][0]
            journal.record(first.agent_turn[0], first.agent_turn[1], [action])
            cont.remember(first, [action], now=time.time())

            raw = db_path.read_bytes()
            for secret in (b"SECRET_PROMPT_VALUE", b"SECRET_ACTION_INPUT"):
                self.assertNotIn(secret, raw)

            # Reopen after simulated restart.
            reopened = DesktopContinuations(ledger=Ledger(db_path))
            journal2 = CallJournal(ledger=Ledger(db_path))
            out = {"type": "custom_tool_call_output", "call_id": action["call_id"], "output": "OBS_RESULT"}
            # Different owner cannot claim.
            foreign = prepare_agent(
                {"model": "gpt-6.2-astra", "input": "SECRET_PROMPT_VALUE", "store": False,
                 "prompt_cache_key": "sess-1", "tools": tools},
                cfg, journal2, "owner-b", candidates=(("A", "gen-1"),), desktop=True,
            )
            self.assertIsNone(reopened.claim(foreign, time.time()))
            # Same owner, valid continuation after restart succeeds and preserves original alias.
            second = prepare_agent(
                {"model": "gpt-6.2-astra", "input": [{"role": "user", "content": "SECRET_PROMPT_VALUE"}, action, out],
                 "store": False, "prompt_cache_key": "sess-1", "tools": tools},
                cfg, journal2, "owner-a", candidates=(("A", "gen-1"),), desktop=True,
            )
            delta = reopened.claim(second, time.time())
            self.assertIsNotNone(delta)
            self.assertIn("OBS_RESULT", delta)
            self.assertNotIn("SECRET_PROMPT_VALUE", delta)
            self.assertEqual(second.astra_child["handle"], "desktop-handle-1")
            self.assertEqual(second.astra_child["alias"], first.astra_child["alias"])
            # Consumed once; replay cannot reuse same cursor.
            self.assertIsNone(reopened.claim(second, time.time()))


if __name__ == "__main__":
    unittest.main()
