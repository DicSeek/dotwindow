"""Acceptance through authenticated native HTTP, without a real Dot or outside network."""

import http.client
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from windowbridge.api.bridge import complete
from windowbridge.api.http import start_native
from windowbridge.api.ledger import ResourceError
from windowbridge.api.resources import NativeResources
from windowbridge.protect import ProtectionError

TOKEN = "fixture-local-" + "0" * 48


class ResumeHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "resources.db"
        self.log = Path(self.tmp.name) / "tasks.db"
        self.server = None
        self.start()
        self.addCleanup(self.stop)

    def start(self):
        self.server, self.rt = start_native(
            0, TOKEN, resource_path=self.db, scheduler_path=self.log
        )

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def req(self, method, path, body=None, stream=False, extra=None):
        con = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=6
        )
        con.request(
            method,
            path,
            body=json.dumps(body) if body is not None else None,
            headers={
                "Authorization": "Bearer " + TOKEN,
                "Content-Type": "application/json",
                **(extra or {}),
            },
        )
        r = con.getresponse()
        if stream and r.getheader("Content-Type", "").startswith("text/event-stream"):
            self.addCleanup(con.close)
            return con, r
        try:
            return r.status, json.loads(r.read())
        finally:
            con.close()

    def event(self, resp):
        while line := resp.readline():
            if line.startswith(b"data: "):
                return json.loads(line[6:])
        return None

    def finish(self):
        end = time.monotonic() + 1
        while time.monotonic() < end:
            work = self.rt.get_for({"A": "fixture"})
            if work is not None:
                break
        self.assertIsNotNone(work)
        call, _ = work
        self.assertTrue(self.rt.dispatch(call))
        self.assertTrue(self.rt.sent(call))
        call.route = ("A", "fixture", call.native_lease.mid)
        self.assertTrue(call.finish(200, complete(call, "OK viewer")))
        self.assertTrue(self.rt.can_ack(call))
        self.rt.acknowledge(call)
        return call

    def test_http_priority_validation_persistence_and_replay(self):
        payload = {"model": "dot-window", "input": "priority fixture", "background": True}
        path, header = "/v1/responses", "X-DotWindow-Priority"
        for level in ("", "urgent", "HIGH", "low, high"):
            status, result = self.req("POST", path, payload, extra={header: level})
            self.assertEqual((status, result["error"]["code"]), (400, "invalid_priority"))
        con = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            raw = json.dumps(payload).encode()
            con.putrequest("POST", path)
            con.putheader("Authorization", "Bearer " + TOKEN)
            con.putheader("Content-Type", "application/json")
            con.putheader("Content-Length", str(len(raw)))
            con.putheader(header, "normal")
            con.putheader(header, "high")
            con.endheaders(raw)
            r = con.getresponse()
            self.assertEqual((r.status, json.loads(r.read())["error"]["code"]), (400, "invalid_priority"))
        finally:
            con.close()
        self.assertEqual(self.rt.queue_snapshot()["queued_total"], 0)
        ids = []
        for priority in (None, "normal", "high"):
            headers = {"Idempotency-Key": f"prio-{len(ids)}"}
            if priority:
                headers[header] = priority
            status, item = self.req("POST", path, payload, extra=headers)
            self.assertEqual(status, 200)
            ids.append(item["id"])
        self.stop()
        self.start()
        self.assertEqual(self.rt.restored, 3)
        duplicate = self.req("POST", path, payload, extra={"Idempotency-Key": "prio-0", header: "high"})
        self.assertEqual(duplicate[1]["id"], ids[0])
        self.assertEqual([row["priority"] for row in self.rt.queue_snapshot(details=True)["rows"]], [0, 1, 2])
        self.assertEqual([self.finish().native_rid for _ in ids], ids[::-1])
        self.assertIsNone(self.rt.get_for({"A": "fixture"}))

    def test_restart_encrypted_background_queue_and_intent_consume_once(self):
        payload = {"model": "dot-window", "input": "SECRET_QUEUED_PROMPT", "background": True}
        key = {"Idempotency-Key": "never-store-the-raw-key"}
        self.rt.verified_generations = {"A": "fixture"}
        status, created = self.req("POST", "/v1/responses", payload, extra=key)
        self.assertEqual(status, 200)
        rid = created["id"]
        row = self.rt.scheduler.db.execute("SELECT box FROM api4_queue").fetchone()
        self.assertTrue(row[0].startswith(b"DWBDP1"))
        self.stop()
        raw = self.log.read_bytes()
        for value in (TOKEN, payload["input"], key["Idempotency-Key"]):
            self.assertNotIn(value.encode(), raw)
        self.start()
        self.assertEqual(self.rt.restored, 1)
        statements = []
        self.rt.scheduler.db.set_trace_callback(statements.append)
        try:
            for _ in range(50):
                self.assertIsNone(self.rt.get_for({"A": "new-generation"}))
        finally:
            self.rt.scheduler.db.set_trace_callback(None)
        self.assertEqual(statements, [])
        self.assertEqual(self.req("POST", "/v1/responses", payload, extra=key)[1]["id"], rid)
        call, _ = self.rt.get_for({"A": "fixture"})
        self.assertEqual(call.native_rid, rid)
        original = call.native_lease
        self.stop()
        self.start()
        call, _ = self.rt.get_for({"A": "fixture"})
        self.assertEqual(call.native_lease, original)
        self.assertTrue(self.rt.dispatch(call))
        self.assertFalse(self.rt.dispatch(call))
        self.assertFalse(self.rt.scheduler.db.execute("SELECT 1 FROM api4_queue").fetchone())
        self.stop()
        self.start()
        self.assertIsNone(self.rt.get_for({"A": "fixture"}))
        self.assertEqual(self.rt.recoveries, {"A": original})
        self.assertEqual(self.rt.status(self.rt.owner_scope, rid)["stage"], "uncertain")

    def test_protection_failure_rollback_cancellation_and_swapped_ciphertext(self):
        payload = {"model": "dot-window", "input": "private", "background": True}
        path = "/v1/responses"
        with patch("windowbridge.api.outbox.protect", side_effect=ProtectionError()):
            self.assertEqual(self.req("POST", path, payload)[0], 503)
        self.assertFalse(self.rt.scheduler.db.execute("SELECT 1 FROM api4_jobs").fetchone())
        ids = [self.req("POST", path, payload)[1]["id"] for _ in range(3)]
        self.assertEqual(self.req("POST", path + "/" + ids[2] + "/cancel", {})[1]["status"], "cancelled")
        self.stop()
        db = sqlite3.connect(self.log)
        try:
            rows = db.execute("SELECT job,box FROM api4_queue").fetchall()
            self.assertEqual(len(rows), 2)
            db.execute("UPDATE api4_queue SET box=? WHERE job=?", (rows[1][1], rows[0][0]))
            db.commit()
        finally:
            db.close()
        self.start()
        self.assertEqual(self.rt.restore_failures, 1)
        self.assertEqual(self.req("GET", path + "/" + rows[0][0])[1]["status"], "failed")
        self.assertEqual(self.finish().native_rid, rows[1][0])
        self.assertIsNone(self.rt.get_for({"A": "fixture"}))

    def test_desktop_derived_key_reconnect_preserves_reserved_turn_and_mid(self):
        from windowbridge.api.agent_turn import AgentConfig
        from windowbridge.api.profiles import Profile

        def reopen():
            self.stop()
            self.server, self.rt = start_native(
                0, TOKEN, resource_path=self.db, scheduler_path=self.log,
                profile=Profile.codex_desktop(AgentConfig(frozenset({"exec"}))),
                native_timeout=30, queue_timeout=120,
            )
            self.rt.desktop_priority = True
            self.rt.verified_generations = {"A": "gen-a"}

        def reserve():
            until = time.monotonic() + 3
            while time.monotonic() < until:
                pair = self.rt.get_for({"A": "gen-a"})
                if pair:
                    return pair[0]
                time.sleep(0.005)
            self.fail("no matching desktop turn")

        path = "/v1/responses"
        body = {
            "model": "gpt-6.2-astra", "store": False, "reasoning": {"effort": "max"},
            "client_metadata": {"session_id": "sess-restart", "turn_id": "turn-1"},
            "tools": [{"type": "function", "name": "exec", "parameters": {"type": "object", "properties": {}}}],
            "input": [{"role": "user", "content": "offline fixture"}],
        }
        reopen()
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.req, "POST", path, body)
            original = reserve()
            rid = original.native_rid
            self.assertEqual(self.rt.session_ledger.get(self.rt.owner_scope, rid).state, "reserved")
            reopen()
            self.assertEqual(first.result()[0], 503)
            self.assertEqual(self.rt.queue_snapshot()["parked_total"], 1)
            self.assertIsNone(self.rt.get_for({"A": "gen-a"}))
            second = pool.submit(self.req, "POST", path, body)
            call = reserve()
            self.assertEqual((call.native_lease, call.agent_prompt), (original.native_lease, original.agent_prompt))
            self.assertEqual(self.rt.restored, 1)
            self.assertTrue(self.rt.dispatch(call))
            self.assertFalse(self.rt.dispatch(call))
            call.route = ("A", "gen-a", call.native_lease.mid)
            self.rt.sent(call)
            self.rt.taken(call)
            answer = json.dumps({
                "mid": call.native_lease.mid, "alias": call.astra_child["alias"], "ok": True,
                "handle": "h1", "model": "gpt-6.2-astra", "reasoning_effort": "max", "reply": "DONE",
            })
            self.assertTrue(call.finish(200, complete(call, answer)))
            self.assertTrue(self.rt.acknowledge(call))
            status, result = second.result()
            self.assertEqual((status, result["id"], result["status"]), (200, rid, "completed"))
            self.assertEqual(self.req("POST", path, body)[0], 409)
            self.assertIsNone(self.rt.get_for({"A": "gen-a"}))
            self.assertEqual(self.rt.session_ledger.summary(self.rt.owner_scope)["turns"], 1)

    def test_foreground_reconnect_requires_same_principal_body_and_key(self):
        body = {"model": "dot-window", "input": "private foreground"}
        key = {"Idempotency-Key": "reconnect"}
        path = "/v1/responses"
        def wait_queued():
            until = time.monotonic() + 3
            while not self.rt.queued_calls() and time.monotonic() < until:
                time.sleep(.005)
            self.assertTrue(self.rt.queued_calls())
            return self.rt.queued_calls()[0][0]

        with ThreadPoolExecutor(2) as pool:
            before = pool.submit(self.req, "POST", path, body, extra=key)
            rid = wait_queued()
            self.stop()
            self.assertEqual(before.result()[0], 503)
            self.server, self.rt = start_native(0, "Z"*48, resource_path=self.db, scheduler_path=self.log)
            self.assertIsNone(self.rt.get_for({"A": "fixture"}))
            self.assertFalse(self.rt.queue_snapshot(details=True)["rows"])
            self.stop()
            self.start()
            self.assertIsNone(self.rt.get_for({"A": "fixture"}))
            self.assertEqual(self.rt.queue_snapshot()["parked_total"], 1)
            self.assertEqual(self.req("POST", path, {**body, "input": "other"}, extra=key)[0], 409)
            after = pool.submit(self.req, "POST", path, body, extra=key)
            self.assertEqual(wait_queued(), rid)
            self.assertIn(self.req("POST", path, body, extra=key)[0], (404, 409))
            self.finish()
            status, result = after.result()
            self.assertEqual((status, result["id"]), (200, rid))
            self.assertFalse(self.rt.has_calls())

    def test_killed_service_recovers_only_before_dispatch_intent(self):
        self.stop()
        child = """
import http.client, json, os, sys
from windowbridge.api.http import start_native
server, rt = start_native(0, 'fixture-local-' + '0'*48, resource_path=sys.argv[1], scheduler_path=sys.argv[2])
c = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
c.request('POST', '/v1/responses', json.dumps(dict(model='dot-window', background=True, input='safe fixture')),
          {'Content-Type':'application/json', 'Authorization':'Bearer fixture-local-'+'0'*48, 'Idempotency-Key':sys.argv[3]})
assert c.getresponse().status == 200
if sys.argv[3] == 'intent':
    call, _ = rt.get_for({'A':'fixture'})
    assert rt.dispatch(call)
os._exit(57)
"""
        for stage in ("queued", "intent"):
            result = subprocess.run([sys.executable, "-B", "-c", child, str(self.db), str(self.log), stage],
                                    cwd=Path(__file__).resolve().parents[1], timeout=12, check=False)
            self.assertEqual(result.returncode, 57)
            self.start()
            if stage == "queued":
                self.assertEqual(self.rt.restored, 1)
                self.finish()
            else:
                self.assertEqual(self.rt.restored, 0)
                self.assertIn("A", self.rt.recoveries)
            self.assertIsNone(self.rt.get_for({"A": "fixture"}))
            self.stop()

    def test_stream_then_resume_before_answer_then_same_bytes_after_restart(self):
        body = {
            "model": "dot-window",
            "input": "synthetic",
            "stream": True,
            "store": True,
            "background": True,
        }
        c0, r0 = self.req(
            "POST", "/v1/responses", body, True, {"Idempotency-Key": "round"}
        )
        e0 = self.event(r0)
        e1 = self.event(r0)
        rid = e0["response"]["id"]
        self.assertEqual(
            (e0["type"], e1["type"]), ("response.created", "response.queued")
        )
        self.assertEqual([e0["sequence_number"], e1["sequence_number"]], [0, 1])
        path = "/v1/responses/" + rid
        c1, r1 = self.req("GET", path + "?stream=true&starting_after=1", stream=True)
        self.finish()
        first = []
        while (e := self.event(r0)) is not None:
            first.append(e)
        rest = []
        while (e := self.event(r1)) is not None:
            rest.append(e)
        self.assertEqual(first, rest)
        self.assertEqual(first[-1]["type"], "response.completed")
        self.assertEqual(
            [e["sequence_number"] for e in first], list(range(2, 2 + len(first)))
        )
        self.assertEqual(
            sum(e["type"] == "response.output_text.delta" for e in first), 1
        )
        c0.close()
        c1.close()
        self.stop()
        self.start()
        c2, r2 = self.req("GET", path + "?stream=true&starting_after=2", stream=True)
        replay = []
        while (e := self.event(r2)) is not None:
            replay.append(e)
        self.assertEqual(replay, first[1:])
        c2.close()
        self.assertEqual(
            self.req("GET", path + "?stream=true&starting_after=999")[0], 400
        )
        c3, r3 = self.req(
            "POST", "/v1/responses", body, True, {"Idempotency-Key": "round"}
        )
        self.assertEqual(self.event(r3), e0)
        while self.event(r3) is not None:
            pass
        c3.close()
        self.assertIsNone(self.rt.get_for({"A": "fixture"}))
        self.assertEqual(self.req("DELETE", path)[0], 200)
        self.assertEqual(
            self.req("GET", path + "?stream=true&starting_after=1")[0], 404
        )

    def test_durable_result_before_terminal_restart_recovers_original_only(self):
        body = {
            "model": "dot-window",
            "input": "crash-window",
            "store": True,
            "background": True,
        }
        _, queued = self.req(
            "POST", "/v1/responses", body, extra={"Idempotency-Key": "durable"}
        )
        rid = queued["id"]
        call, _ = self.rt.get_for({"A": "gen"})
        self.rt.dispatch(call)
        call.route = ("A", "gen", call.native_lease.mid)
        with (
            patch.object(
                self.rt.scheduler,
                "finish",
                side_effect=RuntimeError("crash after body commit"),
            ),
            self.assertRaisesRegex(RuntimeError, "crash"),
        ):
            call.finish(200, complete(call, "stored-before-crash"))
        self.stop()
        self.start()
        status, obj = self.req("GET", "/v1/responses/" + rid)
        self.assertEqual(
            (status, obj["output"][0]["content"][0]["text"]),
            (200, "stored-before-crash"),
        )
        self.assertEqual(
            self.rt.status(NativeResources.scope(TOKEN), rid)["stage"], "completed"
        )
        self.assertTrue(self.rt.can_ack(call))
        self.assertFalse(self.rt.acknowledge_route("A", "other", call.native_lease.mid))
        self.assertTrue(self.rt.acknowledge_route(*call.route))
        self.assertIsNone(self.rt.get_for({"A": "gen"}))

    def test_queued_cancel_is_queryable_deletable_and_does_not_send(self):
        s, obj = self.req(
            "POST",
            "/v1/responses",
            {
                "model": "dot-window",
                "input": "no-send",
                "background": True,
                "metadata": {"marker": "synthetic"},
            },
        )
        self.assertEqual(
            (s, obj["status"], obj["metadata"]),
            (200, "queued", {"marker": "synthetic"}),
        )
        rid = obj["id"]
        self.assertEqual(
            self.req("POST", "/v1/responses/" + rid + "/cancel", {})[1]["status"],
            "cancelled",
        )
        self.assertIsNone(self.rt.get_for({"A": "fixture"}))
        self.assertEqual(self.req("DELETE", "/v1/responses/" + rid)[0], 200)
        self.assertEqual(self.req("GET", "/v1/responses/" + rid)[0], 404)

    def test_nonstream_background_has_no_resume_registration(self):
        status, obj = self.req(
            "POST",
            "/v1/responses",
            {"model": "dot-window", "input": "f", "background": True},
        )
        self.assertEqual(status, 200)
        rid = obj["id"]
        self.finish()
        self.assertEqual(
            self.req("GET", "/v1/responses/" + rid + "?stream=true")[0], 404
        )

    def test_inflight_cancel_one_physical_intent_only_and_real_terminal(self):
        body = {
            "model": "dot-window",
            "input": "c",
            "stream": False,
            "background": True,
        }
        _, obj = self.req("POST", "/v1/responses", body)
        rid = obj["id"]
        call, _ = self.rt.get_for({"A": "gen1"})
        self.rt.dispatch(call)
        call.route = ("A", "gen1", call.native_lease.mid)
        for _ in range(2):
            s, val = self.req("POST", "/v1/responses/" + rid + "/cancel", {})
            self.assertEqual((s, val["status"]), (200, "in_progress"))
        current = {"A": ("gen1", call.native_lease.mid)}
        self.assertFalse(
            self.rt.next_cancels({"A": ("unrelated", call.native_lease.mid)})
        )
        self.assertEqual(self.rt.next_cancels(current), [call.native_lease])
        self.assertEqual(self.rt.next_cancels(current), [])
        self.assertTrue(self.rt.confirm_cancel("A", "gen1", call.native_lease.mid))
        self.assertEqual(
            self.req("GET", "/v1/responses/" + rid)[1]["status"], "cancelled"
        )
        self.assertFalse(self.rt.next_cancels(current))

    def test_resource_write_error_holds_route_and_no_ack_or_retry(self):
        body = {"model": "dot-window", "input": "p", "store": True, "background": True}
        _, obj = self.req("POST", "/v1/responses", body)
        call, _ = self.rt.get_for({"A": "v"})
        self.rt.dispatch(call)
        call.route = ("A", "v", call.native_lease.mid)
        with patch.object(
            NativeResources,
            "finish",
            side_effect=ResourceError(507, "storage_full", "fixture"),
        ):
            self.assertFalse(call.finish(200, complete(call, "OK")))
        self.assertEqual(call.reply.result()[0], 503)
        self.assertFalse(self.rt.can_ack(call))
        self.assertFalse(self.rt.acknowledge(call))
        self.assertFalse(self.rt.dispatch(call))
        self.assertEqual(
            self.rt.status(NativeResources.scope(TOKEN), obj["id"])["stage"],
            "uncertain",
        )


if __name__ == "__main__":
    unittest.main()
