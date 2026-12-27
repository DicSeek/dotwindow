"""Native --api entry wiring: real HTTP, scheduler and Qt; only worker transport is synthetic."""

import http.client
import json
import os
import sqlite3
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from windowbridge.api.policy import Policy
from windowbridge.api.workspace_controller import NativeController
from windowbridge.responses_api import start
from windowbridge.workspace import History, QApplication, QMessageBox, Window

TOKEN = "X" * 48


class TestNativeDispatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def start_service(self):
        self.server, self.runtime = start(
            0,
            TOKEN,
            native=True,
            lanes=("A", "B"),
            allowed_functions=("echo_test",),
            resource_path=Path(self.tmp) / "store.sqlite3",
            scheduler_path=Path(self.tmp) / "jobs.sqlite3",
        )

    def stop_service(self):
        self.server.shutdown()
        self.server.server_close()

    def setUp(self):
        self.tmp = self.enterContext(TemporaryDirectory())
        self.start_service()
        self.addCleanup(self.stop_service)
        self.history = History(":memory:")
        self.addCleanup(self.history.db.close)
        self.w = Window(self.history, offline=True)
        self.addCleanup(self.w.close)
        self.w.set_pool("AB")
        self.c = self.w.native_api = NativeController(
            self.w, self.runtime, ("A", "B"), True, ("echo_test",)
        )
        for l in "AB":
            self.w.apply_state(l, self.state(l))
        self.w.select("B")
        self.w.editor.setPlainText("local draft stays on B")
        self.records = []
        self.task = self.enterContext(
            patch.object(self.w, "task", side_effect=lambda l, op, fn: fn())
        )
        self.transport = self.enterContext(
            patch("windowbridge.workspace.request", side_effect=self.record)
        )
        self.pool = ThreadPoolExecutor(3)
        self.addCleanup(self.pool.shutdown)
        self.enterContext(patch.object(self.w, "isActiveWindow", return_value=False))

    @staticmethod
    def state(l, mid=None, stage="idle", seen=False):
        return dict(
            generation="gen" + l,
            stage=stage,
            sessionBound=True,
            passes=2,
            expires=1000 * (time.time() + 3600),
            mid=mid,
            kind="send",
            seen=seen,
            **({"answer": "OK"} if stage == "answered" and not seen else {}),
        )

    def record(self, l, op, **kw):
        self.records.append((l, op, kw))
        return {}

    def post(self, body, path="/v1/responses", extra=None, token=TOKEN):
        cn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        try:
            cn.request(
                "POST",
                path,
                json.dumps(body),
                {
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                    **(extra or {}),
                },
            )
            r = cn.getresponse()
            return (
                r.status,
                json.loads(r.read()),
                r.getheader("x-request-id"),
                r.getheader("X-Client-Request-Id"),
            )
        finally:
            cn.close()

    def step(self):
        before = len(self.records)
        until = time.monotonic() + 2
        while time.monotonic() < until:
            self.c.pump()
            if len(self.records) > before:
                return self.records[-1]
            time.sleep(0.005)
        self.fail("No physical transport submission")

    def answer(self, row):
        lane, op, kw = row
        self.assertEqual(op, "send")
        self.assertEqual(self.w.current, "B")
        self.assertEqual(self.w.editor.toPlainText(), "local draft stays on B")
        self.assertFalse(self.w.available(lane))  # interactive UI cannot take the lease
        self.w.apply_state(lane, self.state(lane, kw["mid"], "answered"))
        self.assertEqual(self.records[-1][1], "ack")
        self.w.apply_state(lane, self.state(lane, kw["mid"], "answered", True))
        self.assertNotIn(lane, self.c.owned)

    def test_api_only_lane_survives_chat_pool_change_and_never_receives_chat_ack(self):
        self.w.configure_api_lanes(("A",))
        self.c.policy = Policy(("A",), frozenset(), True)
        self.assertEqual(tuple(self.w.poll_lanes()), ("A", "B"))
        self.assertFalse(self.w.available("B", native=True))
        self.assertTrue(self.w.available("B"))
        child = self.w.store.new("genA", "private chat", "Dot 默认", "low")
        self.w.sync_chats("A", "genA")
        self.assertIn(child["alias"], self.w.chats)
        f = self.pool.submit(self.post, {"model": "dot-window", "input": "first"})
        active = self.step()
        self.w.apply_state("A", self.state("A", active[2]["mid"], "taken"))
        self.w.busy["A"], self.w.tickets["A"] = "poll", 9
        self.w.set_pool("B")
        self.assertEqual((self.w.busy.pop("A"), self.w.tickets.pop("A")), ("poll", 9))
        self.assertNotIn(child["alias"], self.w.chats)
        self.assertEqual(tuple(self.w.poll_lanes()), ("B", "A"))
        self.assertFalse(self.w.verified("A"))
        self.assertTrue(self.c.verified("A"))
        self.answer(active)
        self.assertEqual(f.result()[0], 200)
        self.assertFalse(self.w.available("A"))
        self.assertTrue(self.w.available("A", native=True))
        f = self.pool.submit(self.post, {"model": "dot-window", "input": "second"})
        self.answer(self.step())
        self.assertEqual(f.result()[0], 200)
        self.w.apply_state("A", dict(self.state("A", "foreign", "answered"), kind="test"))
        self.assertEqual([(lane, op) for lane, op, _ in self.records], [("A", "send"), ("A", "ack")] * 2)
        self.assertEqual(list(self.history.items("A", "genA")), [])
        self.assertNotIn("A", self.w.turns)
        self.w.set_pool("AB")
        self.assertIn(child["alias"], self.w.chats)
        self.assertEqual(self.w.editor.toPlainText(), "local draft stays on B")

    def test_hundred_background_turns_preserve_focus_draft_no_dialog_or_history(self):
        with (
            patch.object(QApplication, "activeModalWidget", return_value=object()),
            patch.object(
                QMessageBox, "exec", side_effect=AssertionError("unexpected approval")
            ),
        ):
            for i in range(100):
                chat = i % 2
                body = {"model": "dot-window"}
                body.update(
                    {"messages": [{"role": "user", "content": f"turn {i}"}]}
                    if chat
                    else {"input": f"turn {i}"}
                )
                future = self.pool.submit(
                    self.post,
                    body,
                    "/v1/chat/completions" if chat else "/v1/responses",
                    {"X-Client-Request-Id": str(i)},
                )
                self.answer(self.step())
                status, obj, rid, cid = future.result()
                self.assertEqual((status, cid), (200, str(i)), obj)
                self.assertTrue(rid.startswith("req_"))
                self.assertEqual(
                    "OK",
                    obj["choices"][0]["message"]["content"]
                    if chat
                    else obj["output"][0]["content"][0]["text"],
                )
        self.assertEqual(
            0, self.history.db.execute("select count(*) from messages").fetchone()[0]
        )
        self.assertEqual(
            100, len({row[2]["mid"] for row in self.records if row[1] == "send"})
        )

    def test_independent_lanes_overlap_and_wrong_mid_never_returns(self):
        a = self.pool.submit(self.post, {"model": "dot-window", "input": "alpha"})
        b = self.pool.submit(self.post, {"model": "dot-window", "input": "beta"})
        rowa = self.step()
        rowb = self.step()
        self.assertNotEqual(rowa[0], rowb[0])
        self.w.apply_state(rowa[0], self.state(rowa[0], "another-mid", "answered"))
        self.assertFalse(a.done() or b.done())
        self.answer(rowb)
        self.answer(rowa)
        self.assertEqual(sorted((a.result()[0], b.result()[0])), [200, 200])

    def test_active_lease_never_routes_stale_test_or_malformed_receipt_to_chat(self):
        future = self.pool.submit(self.post, {"model": "dot-window", "input": "new turn"})
        row = self.step()
        lane, _, sent = row
        answer = self.state(lane, sent["mid"], "answered")
        self.w.apply_state(lane, {**answer, "stage": "untrusted stage content"})
        self.assertNotIn("untrusted stage content", self.c.diagnostic())
        for change in ({"mid": "old-test", "kind": "test"}, {"kind": "test"},
                       {"lane": "Z"}, {"seen": 0}, {"seen": "false"}):
            with self.subTest(change=change):
                self.w.apply_state(lane, {**answer, **change})
                self.assertFalse(future.done())
                self.assertTrue(self.c.is_held(lane))
                self.assertEqual(self.records, [row])
        self.answer(row)
        self.assertEqual(future.result()[0], 200)
        self.assertEqual(list(self.history.items(lane, "gen" + lane)), [])

    def test_seen_without_a_local_result_enters_review_even_without_restart(self):
        future = self.pool.submit(self.post, {"model": "dot-window", "input": "lost result"})
        lane, _, sent = self.step()
        self.w.apply_state(lane, self.state(lane, sent["mid"], "answered", True))
        status, result, *_ = future.result()
        self.assertEqual((status, result["error"]["code"]), (502, "result_unavailable"))
        lease = self.c.recoveries[lane]
        self.assertFalse(self.w.available(lane))
        self.assertTrue(self.c.resolve_recovery(lease, "discard"))
        self.assertEqual(self.runtime.status(self.runtime.owner_scope, lease.id)["stage"], "failed")
        self.assertTrue(self.w.available(lane))
        self.assertEqual([op for _, op, _ in self.records], ["send"])

    def test_idle_after_lost_ack_keeps_completed_result_until_review(self):
        future = self.pool.submit(self.post, {"model": "dot-window", "input": "keep result"})
        lane, _, sent = self.step()
        self.w.apply_state(lane, self.state(lane, sent["mid"], "answered"))
        self.assertEqual(future.result()[0], 200)
        self.assertTrue(self.c.is_held(lane))
        self.w.apply_state(lane, self.state(lane))
        lease = self.c.recoveries[lane]
        self.assertTrue(self.c.resolve_recovery(lease, "release_idle"))
        self.assertEqual(self.runtime.status(self.runtime.owner_scope, lease.id)["stage"], "completed")
        self.assertFalse(self.c.is_held(lane))
        self.assertEqual([op for _, op, _ in self.records], ["send", "ack"])

    def test_live_reconcile_repairs_only_verified_durable_result_before_ack(self):
        future = self.pool.submit(self.post, {"model": "dot-window", "input": "saved", "store": True})
        lane, _, sent = self.step()
        answer = self.state(lane, sent["mid"], "answered")
        with patch.object(self.runtime.scheduler, "finish", side_effect=sqlite3.OperationalError("full")):
            self.w.apply_state(lane, answer)
        self.assertEqual(future.result()[0], 503)
        lease = self.c.recoveries[lane]
        self.w.apply_state(lane, self.state(lane, "different", "answered"))
        self.c.reconcile()
        self.assertTrue(self.runtime.recovery_status(lease)["storage_error"])
        self.w.apply_state(lane, answer)
        with patch.object(self.w, "poll_lane") as poll:
            self.c.reconcile()
            poll.assert_called_once_with(lane)
        self.assertEqual(self.runtime.repaired, 1)
        self.assertEqual(self.runtime.recovery_status(lease)["stage"], "completed")
        self.assertEqual([op for _, op, _ in self.records], ["send"])
        self.w.apply_state(lane, answer)
        self.w.apply_state(lane, self.state(lane, sent["mid"], "answered", True))
        self.assertFalse(self.c.is_held(lane))
        self.assertEqual([op for _, op, _ in self.records], ["send", "ack"])

    def test_restart_repairs_payload_committed_before_journal_disk_error(self):
        future = self.pool.submit(self.post, {"model": "dot-window", "input": "saved", "store": True})
        lane, _, sent = self.step()
        call = self.c.owned[lane]
        answer = self.state(lane, sent["mid"], "answered")
        with (
            patch.object(self.runtime.scheduler, "finish", side_effect=sqlite3.OperationalError("full")),
            patch.object(self.runtime.scheduler, "uncertain", side_effect=sqlite3.OperationalError("full")),
        ):
            self.w.apply_state(lane, answer)
        self.assertEqual(future.result()[0], 503)
        self.assertFalse(self.runtime.can_ack(call))
        self.assertFalse(self.c.resolve_recovery(self.c.recoveries[lane], "discard"))
        self.assertEqual([op for _, op, _ in self.records], ["send"])
        self.stop_service()
        self.start_service()
        self.c = self.w.native_api = NativeController(self.w, self.runtime, (lane,), True)
        self.w.apply_state(lane, answer)
        self.assertEqual([op for _, op, _ in self.records], ["send", "ack"])
        self.w.apply_state(lane, self.state(lane, sent["mid"], "answered", True))
        self.assertFalse(self.c.is_held(lane))
        self.assertEqual(self.runtime.status(self.runtime.owner_scope, call.native_rid)["stage"], "completed")

    def test_session_write_error_after_terminal_never_acknowledges_or_discards(self):
        future = self.pool.submit(self.post, {"model": "dot-window", "input": "held", "store": True})
        lane, _, sent = self.step()
        call = self.c.owned[lane]
        answer = self.state(lane, sent["mid"], "answered")
        with patch.object(self.runtime, "on_terminal", side_effect=OSError("unavailable session storage")):
            self.w.apply_state(lane, answer)
        self.assertEqual(future.result()[0], 503)
        self.assertFalse(self.runtime.can_ack(call))
        self.assertFalse(self.runtime.acknowledge(call))
        self.assertFalse(self.runtime.acknowledge_route(*call.route))
        self.w.apply_state(lane, answer)
        self.w.apply_state(lane, self.state(lane, sent["mid"], "answered", True))
        self.assertFalse(self.c.resolve_recovery(self.c.recoveries[lane], "discard"))
        self.assertEqual([op for _, op, _ in self.records], ["send"])
        self.assertTrue(self.c.is_held(lane))

    def test_restart_unsaved_reply_blocks_dispatch_until_manual_review_and_exact_ack(self):
        self.c.policy = Policy(("A",), frozenset(), True)
        body = {"model": "dot-window", "input": "before", "background": True, "store": True}
        status, previous, *_ = self.post(body, extra={"Idempotency-Key": "before"})
        self.assertEqual(status, 200)
        lane, _, sent = self.step()
        self.assertEqual(lane, "A")
        mid = sent["mid"]
        self.w.apply_state(lane, self.state(lane, mid, "taken"))
        self.stop_service()  # Both local journals survive, the live call does not.
        self.start_service()
        self.c = self.w.native_api = NativeController(self.w, self.runtime, ("A",), True)
        self.w.apply_state(lane, self.state(lane, mid, "answered"))
        lease = self.c.recoveries[lane]
        self.assertEqual(lease.id, previous["id"])
        status, following, *_ = self.post({**body, "input": "after"})
        self.assertEqual(status, 200)
        self.c.pump()
        self.assertEqual([op for _, op, _ in self.records], ["send"])
        self.assertTrue(self.c.resolve_recovery(lease, "discard"))
        self.c.pump()
        self.assertTrue(self.c.is_held(lane))
        self.assertEqual(self.records[-1], (lane, "ack", {"generation": "genA", "mid": mid}))
        self.w.apply_state(lane, self.state(lane, mid, "answered", True))
        self.assertFalse(self.c.is_held(lane))
        row = self.step()
        self.assertEqual(row[0], lane)
        self.assertNotEqual(row[2]["mid"], mid)
        self.answer(row)
        for job, expected in ((previous, "failed"), (following, "completed")):
            cn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
            try:
                cn.request("GET", "/v1/responses/" + job["id"], headers={"Authorization": "Bearer " + TOKEN})
                result = cn.getresponse()
                self.assertEqual((result.status, json.loads(result.read())["status"]), (200, expected))
            finally:
                cn.close()
        self.assertEqual([op for _, op, _ in self.records], ["send", "ack", "send", "ack"])
        self.assertEqual(list(self.history.items(lane, "genA")), [])

    def test_manual_decline_after_page_switch_dispatches_nothing(self):
        self.c.policy = Policy(("A", "B"), frozenset(), False)
        with (
            patch.object(self.w, "isActiveWindow", return_value=True),
            patch.object(QMessageBox, "exec", return_value=QMessageBox.No),
        ):
            future = self.pool.submit(
                self.post, {"model": "dot-window", "input": "try"}
            )
            end = time.monotonic() + 2
            while not future.done() and time.monotonic() < end:
                self.c.pump()
                time.sleep(0.005)
            self.assertEqual(403, future.result()[0])
        self.assertEqual([], self.records)

    def test_fragmented_reply_negotiated_only_after_explicit_local_opt_in(self):
        self.c.reply_parts = True
        state = self.state("A")
        state.update(apiTextVersion=1, replyPartsVersion=1, apiEnvelopeMaxBytes=732032)
        self.w.apply_state("A", state)
        self.c.policy = Policy(("A",), frozenset(), True)
        future = self.pool.submit(self.post, {"model": "dot-window", "input": "hi"})
        row = self.step()
        self.assertEqual(
            (row[2]["apiTextVersion"], row[2]["replyPartsVersion"]), (1, 1)
        )
        self.answer(row)
        self.assertEqual(200, future.result()[0])
        future = self.pool.submit(self.post, {"model": "dot-window", "input": "hi"})
        row = self.step()
        self.assertNotIn("replyPartsVersion", row[2])  # no capability in latest status
        self.answer(row)
        self.assertEqual(200, future.result()[0])

    def test_panel_cancels_only_the_observed_active_request_on_an_api_only_lane(self):
        self.w.configure_api_lanes(("A",))
        self.w.set_pool("B")
        self.c.policy = Policy(("A",), frozenset(), True)
        status, job, *_ = self.post({"model": "dot-window", "input": "cancel", "background": True})
        self.assertEqual(status, 200)
        lane, _, sent = self.step()
        mid = sent["mid"]
        self.w.show_queue_panel()
        panel = self.w.queue_panel
        self.addCleanup(panel.close)
        panel.table.selectRow(0)
        self.assertFalse(panel.action.isEnabled())
        state = dict(self.state(lane, mid, "taken"), cancelVersion=1)
        self.w.apply_state(lane, state)
        panel.refresh()
        self.assertEqual(panel.selected()["action"], "active")
        self.assertFalse(self.c.request_cancel(lane, "other"))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            panel.action.click()
        self.assertEqual(self.records[-1], (lane, "cancel", {"generation": "genA", "mid": mid}))
        self.assertFalse(panel.action.isEnabled())
        self.assertFalse(self.c.request_cancel(lane, job["id"]))
        self.assertTrue(self.c.is_held(lane))
        self.w.apply_state(lane, self.state(lane, mid, "cancelled"))
        self.assertFalse(self.c.is_held(lane))
        self.assertEqual(self.runtime.status(self.runtime.owner_scope, job["id"])["stage"], "cancelled")

    def test_background_cancel_waits_for_exact_authoritative_worker_state(self):
        status, queued, *_ = self.post(
            {"model": "dot-window", "input": "cancel fixture", "background": True}
        )
        self.assertEqual(status, 200)
        rid = queued["id"]
        row = self.step()
        lane = row[0]
        mid = row[2]["mid"]
        self.w.apply_state(lane, {**self.state(lane, mid, "taken"), "cancelVersion": 1})
        status, requested, *_ = self.post({}, "/v1/responses/" + rid + "/cancel")
        self.assertEqual(status, 200)
        self.assertNotEqual(requested["status"], "cancelled")
        self.c.pump()
        self.assertEqual(
            (lane, "cancel", {"generation": "gen" + lane, "mid": mid}), self.records[-1]
        )
        self.c.pump()
        self.assertEqual(1, sum(1 for r in self.records if r[1] == "cancel"))
        self.w.apply_state(lane, self.state(lane, mid, "cancelled"))
        status, st, *_ = self.post({}, "/v1/responses/" + rid + "/cancel")
        self.assertEqual((status, st["status"]), (200, "cancelled"))
        self.assertNotIn(lane, self.c.owned)
        self.assertEqual(1, sum(1 for r in self.records if r[1] == "send"))

    def test_revoked_pinned_lane_fails_without_dispatch(self):
        self.c.pump()  # record both verified generations
        for lane in "AB":
            self.w.apply_state(
                lane, {**self.state(lane), "generation": "rebound" + lane}
            )
        future = self.pool.submit(
            self.post, {"model": "dot-window", "input": "do not send"}
        )
        until = time.monotonic() + 2
        while not future.done() and time.monotonic() < until:
            self.c.pump()
            time.sleep(0.005)
        self.assertEqual(future.result()[0], 403)
        self.assertEqual(self.records, [])

    def test_metrics_measure_dispatched_utf8_text_and_invalid_receipts(self):
        for answer, status in (("ok", 200), (None, 502)):
            future = self.pool.submit(self.post, {"model": "dot-window", "input": "私密文字"})
            lane, _, sent = self.step()
            sample = self.c.metrics.samples[-1]
            self.assertEqual(sample.outbound, len(sent["text"].encode("utf-8")))
            self.w.apply_state(lane, self.state(lane, sent["mid"], "taken"))
            self.w.apply_state(lane, dict(self.state(lane, sent["mid"], "answered"), answer=answer))
            self.w.apply_state(lane, self.state(lane, sent["mid"], "answered", True))
            self.assertEqual(future.result()[0], status)
        diag = self.c.diagnostic()
        self.assertIn("无效回执率 50.0%（1/2）", diag)
        self.assertIn("接单至回执", diag)
        self.assertIn("P50", diag)
        self.assertNotIn("私密文字", self.c.metrics.details() + diag)

    def test_failed_persistence_does_not_ack(self):
        future = self.pool.submit(
            self.post, {"model": "dot-window", "input": "disk full", "store": True}
        )
        row = self.step()
        lane = row[0]
        mid = row[2]["mid"]
        with patch.object(self.runtime, "on_finish", side_effect=OSError("disk full")):
            self.w.apply_state(lane, self.state(lane, mid, "answered"))
        self.assertEqual(503, future.result()[0])
        self.assertFalse(any(r[1] == "ack" for r in self.records))
        self.assertTrue(self.c.is_held(lane))
        self.assertNotIn(lane, self.c.owned)
        lease = self.c.recoveries[lane]
        self.assertEqual(self.runtime.queue_snapshot()["recovery_lanes"], (lane,))
        self.assertIn("保存失败", self.c.diagnostic())
        self.assertFalse(self.c.resolve_recovery(lease, "discard"))
        self.w.apply_state(lane, self.state(lane, mid, "answered"))
        self.assertFalse(any(r[1] == "ack" for r in self.records))

    def test_auto_tool_calls_and_result_replay_100_turns(self):
        from windowbridge.api.tools import MARKER

        tool = {
            "type": "function",
            "name": "echo_test",
            "strict": True,
            "parameters": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
                "additionalProperties": False,
            },
        }
        with (
            patch.object(QApplication, "activeModalWidget", return_value=object()),
            patch.object(
                QMessageBox, "exec", side_effect=AssertionError("unexpected approval")
            ),
        ):
            for i in range(100):
                initial = {
                    "model": "dot-window",
                    "input": "inert test " + str(i),
                    "store": True,
                    "tools": [tool],
                    "tool_choice": "required",
                }
                future = self.pool.submit(self.post, initial)
                lane, _op, kw = self.step()
                mid = kw["mid"]
                call = self.c.owned[lane]
                text = json.dumps(
                    {
                        "type": MARKER,
                        "request_id": call.id,
                        "calls": [
                            {"name": "echo_test", "arguments": {"value": str(i)}}
                        ],
                    }
                )
                self.w.apply_state(
                    lane, {**self.state(lane, mid, "answered"), "answer": text}
                )
                status, out, *_ = future.result()
                self.assertEqual(status, 200, out)
                item = out["output"][0]
                self.assertEqual(
                    (item["type"], item["name"]), ("function_call", "echo_test")
                )
                future = self.pool.submit(
                    self.post,
                    {
                        "model": "dot-window",
                        "previous_response_id": out["id"],
                        "input": [
                            {
                                "type": "function_call_output",
                                "call_id": item["call_id"],
                                "output": str(i),
                            }
                        ],
                    },
                )
                self.w.apply_state(lane, self.state(lane, mid, "answered", True))
                row = self.step()
                self.assertEqual(row[0], lane)
                self.answer(row)
                self.assertEqual(200, future.result()[0])
        self.assertEqual(
            200, len({r[2]["mid"] for r in self.records if r[1] == "send"})
        )
        self.assertEqual(
            0, self.history.db.execute("select count(*) from messages").fetchone()[0]
        )

    def test_manual_refusal_at_proposal_and_result_boundaries(self):
        from windowbridge.api.tools import MARKER

        self.c.policy = Policy(("A", "B"), frozenset({"echo_test"}), False)
        spec = {
            "type": "function",
            "name": "echo_test",
            "strict": True,
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        }
        body = {
            "model": "dot-window",
            "input": "inert proposal",
            "tools": [spec],
            "tool_choice": "required",
            "store": True,
        }
        with (
            patch.object(self.w, "isActiveWindow", return_value=True),
            patch.object(
                QMessageBox,
                "exec",
                side_effect=[
                    QMessageBox.Yes,
                    QMessageBox.No,
                    QMessageBox.Yes,
                    QMessageBox.Yes,
                    QMessageBox.No,
                ],
            ),
        ):
            for expected in (403, 200):
                future = self.pool.submit(self.post, body)
                lane, _, kw = self.step()
                mid = kw["mid"]
                call = self.c.owned[lane]
                payload = {
                    "type": MARKER,
                    "request_id": call.id,
                    "calls": [{"name": "echo_test", "arguments": {}}],
                }
                self.w.apply_state(
                    lane,
                    {
                        **self.state(lane, mid, "answered"),
                        "answer": json.dumps(payload),
                    },
                )
                status, obj, *_ = future.result()
                self.assertEqual(status, expected, obj)
                self.w.apply_state(lane, self.state(lane, mid, "answered", True))
            # Only the accepted proposal can be continued. Declining the result turn
            # must not create any new physical send or a fabricated tool result.
            parent = obj
            callid = parent["output"][0]["call_id"]
            request = {
                "model": "dot-window",
                "previous_response_id": parent["id"],
                "input": [
                    {
                        "type": "function_call_output",
                        "call_id": callid,
                        "output": "safe synthetic",
                    }
                ],
            }
            future = self.pool.submit(self.post, request)
            until = time.monotonic() + 2
            while not future.done() and time.monotonic() < until:
                self.c.pump()
                time.sleep(0.005)
            self.assertEqual(future.result()[0], 403)
        self.assertEqual(2, len([row for row in self.records if row[1] == "send"]))

    def test_pause_declines_new_submissions_and_drains_admitted_turn(self):
        first = self.pool.submit(
            self.post, {"model": "dot-window", "input": "already accepted"}
        )
        row = self.step()
        self.c.paused = True
        self.assertEqual(
            self.post({"model": "dot-window", "input": "do not admit"})[0], 503
        )
        self.answer(row)
        self.assertEqual(first.result()[0], 200)
        self.assertEqual(
            1, len([entry for entry in self.records if entry[1] == "send"])
        )

    def test_foreign_keys_rejected_before_dispatch_with_fresh_request_ids(self):
        one = self.post({}, token="wrong")
        two = self.post({}, token="wrong")
        self.assertEqual(401, one[0])
        self.assertNotEqual(one[2], two[2])
        self.assertEqual([], self.records)


if __name__ == "__main__":
    unittest.main()
