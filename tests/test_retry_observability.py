"""Regression tests for child-receipt diagnostics, meta logging, and retry-safe 409 errors."""

import base64
import hashlib
import json
import secrets
import socket
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from windowbridge.api.agent_turn import AgentConfig
from windowbridge.api.bridge import complete
from windowbridge.api.profiles import Profile
from windowbridge.api.runtime import NativeRuntime, sanitize_error_message
from windowbridge.api.scheduler import Scheduler
from windowbridge.api.workspace_controller import NativeController
from windowbridge.children import diagnose_receipt, receipt
from windowbridge.responses_api import Call, error, start
from windowbridge.responses_protocol import Invalid


def _child():
    return {
        "alias": "astra_123456789abc",
        "model": "gpt-6.2-astra",
        "effort": "max",
        "handle": "",
    }


def _agent_body(turn_id="turn-1", session_id="sess-1", stream=True, text="check"):
    return {
        "model": "gpt-6.2-astra",
        "store": False,
        "stream": stream,
        "reasoning": {"effort": "max"},
        "client_metadata": {"session_id": session_id, "turn_id": turn_id},
        "tools": [
            {
                "type": "function",
                "name": "exec",
                "parameters": {"type": "object", "properties": {"input": {"type": "string"}}},
            }
        ],
        "tool_choice": "auto",
        "input": [{"role": "user", "content": text}],
    }


class ReceiptDiagnosticsTests(unittest.TestCase):
    def test_diagnose_receipt_covers_all_six_failure_branches_without_leaking_payloads(self):
        secret = "sk-proj-" + "A" * 28
        handle_val = "secret-handle-value-xyz"
        reply_val = "secret-reply-content-xyz"
        mid = "mid-secret-001"
        child = _child()

        cases = [
            (
                "json_parse_error",
                "Here is my wrapper:\n```json\n{\"ok\":true}\n```\nThanks " + secret,
                {"has_fence": True, "has_outer_text": True, "starts_with_brace": False},
            ),
            (
                "envelope_mismatch",
                json.dumps({"mid": "wrong", "alias": child["alias"], "ok": True, "weird key!": 1}),
                {"is_dict": True, "mid_match": False, "alias_match": True, "keys": ["alias", "mid", "ok", "<other>"]},
            ),
            (
                "dot_reported_error",
                json.dumps({"mid": mid, "alias": child["alias"], "ok": False, "error": f"boom {secret}"}),
                {"ok_type": "bool", "ok_is_false": True, "error_type": "str"},
            ),
            (
                "handle_invalid",
                json.dumps({"mid": mid, "alias": child["alias"], "ok": True, "handle": "实际可续接的引用"}),
                {"handle_state": "placeholder"},
            ),
            (
                "config_mismatch",
                json.dumps({
                    "mid": mid, "alias": child["alias"], "ok": True, "handle": handle_val,
                    "model": "gpt-6.2-astra", "reasoning_effort": "low", "reply": reply_val,
                }),
                {"model_match": True, "effort_match": False},
            ),
            (
                "reply_empty",
                json.dumps({
                    "mid": mid, "alias": child["alias"], "ok": True, "handle": handle_val,
                    "model": "gpt-6.2-astra", "reasoning_effort": "max", "reply": "   ",
                }),
                {"reply_type": "str", "reply_len": 3},
            ),
        ]
        for expected_reason, raw, expected_fields in cases:
            with self.subTest(reason=expected_reason):
                with self.assertRaises(ValueError):
                    receipt(child, mid, raw)
                diag = diagnose_receipt(child, mid, raw)
                self.assertEqual(diag["reason"], expected_reason)
                for k, v in expected_fields.items():
                    self.assertEqual(diag[k], v)
                serialized = json.dumps(diag, ensure_ascii=False)
                for forbidden in (secret, handle_val, reply_val, mid, child["alias"], "weird key!"):
                    self.assertNotIn(forbidden, serialized)

    def test_diagnose_receipt_changed_handle_and_non_str_raw(self):
        child = {**_child(), "handle": "orig-handle-1"}
        raw = json.dumps({"mid": "m1", "alias": child["alias"], "ok": True, "handle": "other-handle-2"})
        self.assertEqual(diagnose_receipt(child, "m1", raw)["handle_state"], "changed")
        too_long = json.dumps({"mid": "m1", "alias": child["alias"], "ok": True, "handle": "h" * 257})
        self.assertEqual(diagnose_receipt(_child(), "m1", too_long)["handle_state"], "too_long")
        str_ok = json.dumps({"mid": "m1", "alias": child["alias"], "ok": "true"})
        self.assertEqual(diagnose_receipt(_child(), "m1", str_ok)["ok_type"], "str")
        bad_fenced = "```json\n{not json}\n```"
        self.assertFalse(diagnose_receipt(_child(), "m1", bad_fenced)["has_outer_text"])
        self.assertEqual(diagnose_receipt(child, "m1", None), {"reason": "json_parse_error", "raw_type": "NoneType", "raw_len": 0})

    def test_bridge_complete_attaches_diag_on_invalid_child_receipt(self):
        from windowbridge.api.scheduler import Lease

        call = Call("prompt")
        call.astra_child = _child()
        call.native_lease = Lease("resp_" + call.id, "A", "gen-a", "m-1")
        with self.assertRaises(Invalid) as ctx:
            complete(call, "plain prose without json receipt")
        self.assertEqual((ctx.exception.status, ctx.exception.code), (502, "invalid_child_receipt"))
        self.assertEqual(ctx.exception.diag["reason"], "json_parse_error")
        self.assertFalse(ctx.exception.diag["has_fence"])

    def test_workspace_controller_preserves_last_error_diag_without_leaking_to_wire(self):
        from windowbridge.api.scheduler import Lease

        class FakeWindow:
            def __init__(self, state):
                self.states = {"A": state}
                self.busy = {}

            def verified(self, lane):
                return lane == "A"

            def available(self, lane, native=False):
                return False

            def task(self, lane, kind, fn):
                pass

        rt = NativeRuntime()
        self.addCleanup(rt.close)
        call = Call("prompt")
        call.astra_child = _child()
        rt.admit(call, owner="local-user", operation="responses", digest="a" * 64)
        pair = rt.get_for({"A": "gen-a"})
        self.assertIsNotNone(pair)
        assert pair is not None
        lease = call.native_lease
        assert isinstance(lease, Lease)
        call.route = ("A", "gen-a", lease.mid)
        rt.dispatch(call)
        rt.sent(call)
        rt.taken(call)
        win = FakeWindow({
            "generation": "gen-a",
            "mid": lease.mid,
            "stage": "answered",
            "seen": False,
            "answer": "not-json-at-all",
        })
        ctrl = NativeController(win, rt, ("A",), auto_approve=True)
        ctrl.pins["A"] = "gen-a"
        ctrl.owned["A"] = call
        ctrl.state("A", win.states["A"])
        status, body = call.reply.result(timeout=2)
        self.assertEqual(status, 502)
        self.assertEqual(body["error"]["code"], "invalid_child_receipt")
        self.assertNotIn("diag", body["error"])
        self.assertEqual(call.last_error_diag["reason"], "json_parse_error")
        detail = rt.admission_detail("local-user", call.native_rid)
        self.assertEqual(detail["outcome"]["diag"]["reason"], "json_parse_error")
        self.assertEqual(detail["outcome"]["code"], "invalid_child_receipt")

    def test_sanitize_error_message_redacts_secrets_and_control_chars(self):
        token = "tok_" + "X" * 44
        raw = f"bad\r\nreply\t{token} sk-proj-{'Z' * 28} Bearer {'B' * 30} " + ("x" * 200)
        cleaned = sanitize_error_message(raw, limit=120, redact=token)
        self.assertNotIn(token, cleaned)
        self.assertNotIn("sk-proj-", cleaned)
        self.assertNotIn("Bearer " + "B" * 24, cleaned)
        self.assertNotIn("\n", cleaned)
        self.assertNotIn("\r", cleaned)
        self.assertNotIn("\t", cleaned)
        self.assertLessEqual(len(cleaned), 120)
        self.assertTrue(cleaned.endswith("..."))


class RetryObservabilityHttpTests(unittest.TestCase):
    def _start_desktop(self, *, scheduler_path=None, token=None):
        token = token or secrets.token_urlsafe(32)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log_path = Path(tmp.name) / "agent-meta.log"
        cfg = AgentConfig(frozenset({"exec"}))
        server, rt = start(
            0,
            token,
            native=True,
            profile=Profile.codex_desktop(cfg),
            native_timeout=30,
            lanes=("A",),
            scheduler_path=scheduler_path,
        )
        rt.desktop_priority = True
        rt.verified_generations = {"A": "gen-a"}
        rt.log_agent_meta = True
        rt.log_agent_meta_path = log_path
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        return server, rt, token, log_path

    @staticmethod
    def _post(port, token, payload, extra_headers=None):
        hdrs = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            **(extra_headers or {}),
        }
        req = Request(
            f"http://127.0.0.1:{port}/v1/responses",
            data=json.dumps(payload).encode("utf-8"),
            headers=hdrs,
        )
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8")
        except HTTPError as exc:
            return exc.code, dict(exc.headers.items()), exc.read().decode("utf-8")

    @staticmethod
    def _fail_receipt(rt, call, raw_answer, *, release=True):
        try:
            complete(call, raw_answer)
        except Invalid as exc:
            call.last_error_diag = getattr(exc, "diag", None)
            call.finish(exc.status, error(exc.code, str(exc)))
        else:
            raise AssertionError("expected Invalid")
        if release:
            rt.acknowledge_route(*call.route)

    @staticmethod
    def _ok_receipt(rt, call, text="RECOVERED"):
        raw = json.dumps({
            "mid": call.native_lease.mid,
            "alias": call.astra_child["alias"],
            "ok": True,
            "handle": "h1",
            "model": "gpt-6.2-astra",
            "reasoning_effort": "max",
            "reply": text,
        })
        call.finish(200, complete(call, raw))
        rt.acknowledge_route(*call.route)

    def _run_worker(self, rt, handler):
        stop = threading.Event()
        self.addCleanup(stop.set)

        def loop():
            while not stop.wait(0.01):
                pair = rt.get_for({"A": "gen-a"})
                if not pair:
                    continue
                c, lane = pair
                if not rt.dispatch(c):
                    continue
                c.route = (lane, "gen-a", c.native_lease.mid)
                rt.sent(c)
                rt.taken(c)
                handler(c)

        t = threading.Thread(target=loop, daemon=True)
        t.start()
        return stop

    def test_sse_invalid_receipt_retries_once_after_release_and_recovers(self):
        srv, rt, token, log_path = self._start_desktop()
        attempts = [0]

        def handle(c):
            attempts[0] += 1
            if attempts[0] == 1:
                self._fail_receipt(rt, c, "no json here", release=True)
            else:
                self._ok_receipt(rt, c, "RECOVERED")

        self._run_worker(rt, handle)
        body = _agent_body(turn_id="turn-recover", stream=True)
        st1, _h1, raw1 = self._post(srv.server_port, token, body)
        self.assertEqual(st1, 200)
        self.assertIn("response.failed", raw1)
        self.assertIn("invalid_child_receipt", raw1)

        st2, _h2, raw2 = self._post(srv.server_port, token, body)
        self.assertEqual(st2, 200)
        self.assertIn("response.completed", raw2)
        self.assertIn("RECOVERED", raw2)
        self.assertEqual(attempts[0], 2)

        log_text = log_path.read_text(encoding="utf-8")
        self.assertIn("key_src=derived", log_text)
        self.assertIn("[agent-meta-done] status=502", log_text)
        self.assertIn("json_parse_error", log_text)
        self.assertIn("[agent-meta-retry]", log_text)
        self.assertIn("attempt=1", log_text)

    def test_persistent_invalid_receipt_exhausts_single_retry_and_409_surfaces_real_cause(self):
        srv, rt, token, log_path = self._start_desktop()
        attempts = [0]
        secret = "sk-proj-" + "Q" * 28

        def handle(c):
            attempts[0] += 1
            bad_json = json.dumps({
                "mid": c.native_lease.mid,
                "alias": c.astra_child["alias"],
                "ok": False,
                "error": f"upstream rejected {token} {secret}",
            })
            self._fail_receipt(rt, c, bad_json, release=True)

        self._run_worker(rt, handle)
        body = _agent_body(turn_id="turn-exhaust", stream=True)
        st1, _h1, raw1 = self._post(srv.server_port, token, body)
        self.assertEqual(st1, 200)
        self.assertIn("response.failed", raw1)

        st2, _h2, raw2 = self._post(srv.server_port, token, body)
        self.assertEqual(st2, 200)
        self.assertIn("response.failed", raw2)
        self.assertEqual(attempts[0], 2)

        st3, h3, raw3 = self._post(srv.server_port, token, body)
        self.assertEqual(st3, 409)
        self.assertEqual(h3.get("x-should-retry"), "false")
        msg = json.loads(raw3)["error"]["message"]
        self.assertIn("stage=failed", msg)
        self.assertIn("held=false", msg)
        self.assertIn("taken=true", msg)
        self.assertIn("status=502", msg)
        self.assertIn("code=invalid_child_receipt", msg)
        self.assertIn("reason=dot_reported_error", msg)
        self.assertIn("retry=budget_exhausted", msg)
        self.assertIn("upstream rejected", msg)
        self.assertNotIn(token, msg)
        self.assertNotIn(secret, msg)

        log_text = log_path.read_text(encoding="utf-8")
        self.assertIn("[agent-meta-dup]", log_text)
        self.assertIn("retry_block=budget_exhausted", log_text)
        self.assertIn("dot_reported_error", log_text)
        self.assertNotIn(token, log_text)
        self.assertNotIn(secret, log_text)

    def test_retry_while_failed_lease_still_held_returns_informative_409(self):
        srv, rt, token, _log_path = self._start_desktop()
        held_call = []

        def handle(c):
            held_call.append(c)
            self._fail_receipt(rt, c, "bad wrapper", release=False)

        self._run_worker(rt, handle)
        body = _agent_body(turn_id="turn-held", stream=True)
        st1, _h1, raw1 = self._post(srv.server_port, token, body)
        self.assertEqual(st1, 200)
        self.assertIn("response.failed", raw1)

        st2, h2, raw2 = self._post(srv.server_port, token, body)
        self.assertEqual(st2, 409)
        self.assertEqual(h2.get("x-should-retry"), "false")
        msg = json.loads(raw2)["error"]["message"]
        self.assertIn("stage=failed", msg)
        self.assertIn("held=true", msg)
        self.assertIn("status=502", msg)
        self.assertIn("code=invalid_child_receipt", msg)
        self.assertIn("reason=json_parse_error", msg)
        self.assertIn("retry=held_awaiting_release", msg)
        self.assertEqual(len(held_call), 1)
        rt.acknowledge_route(*held_call[0].route)

    def test_explicit_idempotency_key_and_non_retryable_code_never_auto_retry(self):
        srv, rt, token, log_path = self._start_desktop()
        seen = []

        def handle(c):
            seen.append(c.id)
            if len(seen) == 1:
                self._fail_receipt(rt, c, "bad", release=True)
            else:
                c.finish(403, error("approval_declined", "Declined locally."))
                rt.acknowledge_route(*c.route)

        self._run_worker(rt, handle)

        keyed_body = _agent_body(turn_id="turn-keyed", stream=False)
        hdrs = {"Idempotency-Key": "client-idem-key-1"}
        st1, _h1, _r1 = self._post(srv.server_port, token, keyed_body, hdrs)
        self.assertEqual(st1, 502)
        st2, _h2, r2 = self._post(srv.server_port, token, keyed_body, hdrs)
        self.assertEqual(st2, 409)
        msg_k = json.loads(r2)["error"]["message"]
        self.assertIn("code=invalid_child_receipt", msg_k)
        self.assertIn("retry=explicit_key_or_policy", msg_k)
        self.assertEqual(len(seen), 1)

        nonretry_body = _agent_body(turn_id="turn-403", stream=False)
        st3, _h3, _r3 = self._post(srv.server_port, token, nonretry_body)
        self.assertEqual(st3, 403)
        st4, _h4, r4 = self._post(srv.server_port, token, nonretry_body)
        self.assertEqual(st4, 409)
        msg_nr = json.loads(r4)["error"]["message"]
        self.assertIn("status=403", msg_nr)
        self.assertIn("code=approval_declined", msg_nr)
        self.assertIn("retry=non_retryable_code", msg_nr)
        self.assertEqual(len(seen), 2)

        self.assertIn("key_src=header", log_path.read_text(encoding="utf-8"))

    def test_taken_cancelled_and_in_flight_409_surface_accurate_stage(self):
        srv, rt, token, _log_path = self._start_desktop()
        gate = threading.Event()
        entered = threading.Event()
        mode = ["cancel"]

        def handle(c):
            if mode[0] == "cancel":
                rt.cancel_active(c)
                rt.confirm_cancel("A", "gen-a", c.native_lease.mid)
            else:
                entered.set()
                gate.wait(timeout=3)
                self._ok_receipt(rt, c, "DONE")

        self._run_worker(rt, handle)

        cancel_body = _agent_body(turn_id="turn-taken-cancel", stream=False)
        st1, _h1, r1 = self._post(srv.server_port, token, cancel_body)
        self.assertEqual((st1, json.loads(r1)["status"]), (200, "cancelled"))
        st2, _h2, r2 = self._post(srv.server_port, token, cancel_body)
        self.assertEqual(st2, 409)
        msg_c = json.loads(r2)["error"]["message"]
        self.assertIn("stage=cancelled", msg_c)
        self.assertIn("taken=true", msg_c)
        self.assertIn("retry=taken_cancelled", msg_c)

        mode[0] = "block"
        inflight_body = _agent_body(turn_id="turn-inflight", stream=False)
        with ThreadPoolExecutor(2) as pool:
            f1 = pool.submit(self._post, srv.server_port, token, inflight_body)
            self.assertTrue(entered.wait(timeout=3))
            st_dup, _h_dup, r_dup = self._post(srv.server_port, token, inflight_body)
            self.assertEqual(st_dup, 409)
            msg_i = json.loads(r_dup)["error"]["message"]
            self.assertIn("stage=taken", msg_i)
            self.assertIn("held=true", msg_i)
            gate.set()
            self.assertEqual(f1.result(timeout=3)[0], 200)

    def test_restart_fails_closed_without_blind_retry_and_preserves_sqlite_schema(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "api-jobs.sqlite3"

        sched = Scheduler(db_path)
        ver_before = sched.db.execute("PRAGMA user_version").fetchone()[0]
        cat_before = {
            tuple(r)
            for r in sched.db.execute(
                "SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            )
        }
        sched.close()
        self.assertEqual(ver_before, 2)
        self.assertIn(("table", "api4_queue"), cat_before)

        srv, rt, token, _log_path = self._start_desktop(scheduler_path=db_path)
        self._run_worker(rt, lambda c: self._fail_receipt(rt, c, "no json", release=True))
        body = _agent_body(turn_id="turn-restart", stream=False)
        self.assertEqual(self._post(srv.server_port, token, body)[0], 502)
        srv.shutdown()
        srv.server_close()

        # Verify SQLite schema unchanged
        ro = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            self.assertEqual(ro.execute("PRAGMA user_version").fetchone()[0], ver_before)
            cat_after = {
                tuple(r)
                for r in ro.execute(
                    "SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
                )
            }
            self.assertEqual(cat_after, cat_before)
        finally:
            ro.close()

        # Restart with same owner token and empty in-memory _outcomes: MUST fail closed (409, no blind resend)
        srv2, rt2, token2, _log2 = self._start_desktop(scheduler_path=db_path, token=token)
        resends = [0]
        self._run_worker(rt2, lambda c: (resends.__setitem__(0, resends[0] + 1), self._ok_receipt(rt2, c)))
        st_after, _h_after, r_after = self._post(srv2.server_port, token2, body)
        self.assertEqual(st_after, 409)
        msg_after = json.loads(r_after)["error"]["message"]
        self.assertIn("stage=failed", msg_after)
        self.assertIn("code=unavailable", msg_after)
        self.assertIn("retry=outcome_unavailable", msg_after)
        self.assertEqual(resends[0], 0)

    def test_concurrent_retries_after_failed_release_readmit_at_most_once(self):
        rt = NativeRuntime()
        self.addCleanup(rt.close)
        rt.desktop_priority = True
        d = hashlib.sha256(b"payload").hexdigest()
        c1 = Call("first")
        rid1, ins1 = rt.admit(
            c1,
            owner="u",
            operation="responses",
            digest=d,
            key="codex-agent-race",
            allow_retry_unclaimed=True,
            allow_retry_failed=True,
        )
        self.assertTrue(ins1)
        rt.get_for({"A": "gen-a"})
        rt.dispatch(c1)
        rt.sent(c1)
        rt.taken(c1)
        c1.finish(502, error("invalid_child_receipt", "bad receipt"))
        rt.acknowledge(c1)

        barrier = threading.Barrier(4)

        def attempt(_):
            barrier.wait()
            return rt.admit(
                Call("retry"),
                owner="u",
                operation="responses",
                digest=d,
                key="codex-agent-race",
                allow_retry_unclaimed=True,
                allow_retry_failed=True,
            )

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(attempt, range(4)))
        inserted_flags = [ins for _rid, ins in results]
        self.assertEqual(sum(inserted_flags), 1)
        new_rid = next(rid for rid, ins in results if ins)
        self.assertNotEqual(new_rid, rid1)
        self.assertTrue(all(rid == new_rid for rid, _ins in results))

    def test_websocket_duplicate_request_surfaces_prior_failure_cause(self):
        token = secrets.token_urlsafe(32)
        cfg = AgentConfig(frozenset({"exec"}))
        srv, rt = start(
            0,
            token,
            native=True,
            profile=Profile.codex_desktop(cfg),
            native_timeout=30,
            lanes=("A",),
            websocket=True,
        )
        rt.desktop_priority = True
        rt.verified_generations = {"A": "gen-a"}
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        self._run_worker(rt, lambda c: self._fail_receipt(rt, c, "no json", release=True))

        body = _agent_body(turn_id="turn-ws-dup", stream=True)
        # First attempt fails via HTTP with released=True (held=0), then exhaust retry budget via HTTP
        st1, _h1, r1 = self._post(srv.server_port, token, body)
        self.assertEqual(st1, 200)
        self.assertIn("response.failed", r1)
        st2, _h2, r2 = self._post(srv.server_port, token, body)
        self.assertEqual(st2, 200)
        self.assertIn("response.failed", r2)

        # Now connect via WebSocket and send the exact same turn
        ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
        sock = socket.create_connection(("127.0.0.1", srv.server_port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(
            (
                "GET /v1/responses HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{srv.server_port}\r\n"
                f"Authorization: Bearer {token}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
        )
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += sock.recv(4096)
        self.assertIn(b"101 Switching Protocols", buf)
        rest = buf.split(b"\r\n\r\n", 1)[1]

        payload = json.dumps({"type": "response.create", **body}).encode("utf-8")
        mask = b"\x11\x22\x33\x44"
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        n = len(payload)
        header = bytearray([0x81])
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(n.to_bytes(2, "big"))
        else:
            header.append(0x80 | 127)
            header.extend(n.to_bytes(8, "big"))
        sock.sendall(bytes(header) + mask + masked)

        while len(rest) < 2:
            rest += sock.recv(4096)
        length = rest[1] & 0x7F
        idx = 2
        if length == 126:
            while len(rest) < 4:
                rest += sock.recv(4096)
            length = int.from_bytes(rest[2:4], "big")
            idx = 4
        while len(rest) < idx + length:
            rest += sock.recv(4096)
        event = json.loads(rest[idx : idx + length].decode("utf-8"))
        self.assertEqual(event.get("type"), "error")
        err_msg = event["error"]["message"]
        self.assertIn("invalid_child_receipt", err_msg)
        self.assertIn("json_parse_error", err_msg)
        self.assertIn("budget_exhausted", err_msg)


if __name__ == "__main__":
    unittest.main()
