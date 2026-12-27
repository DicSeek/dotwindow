"""Single-lane A queue convergence, capacity, deadline separation, and observability tests."""

import http.client
import io
import json
import os
import secrets
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from scripts import parity_desktop
from windowbridge.api.agent_turn import AgentConfig
from windowbridge.api.http import start_native
from windowbridge.api.workspace_controller import NativeController
from windowbridge.history import History
from windowbridge.protect import protect
from windowbridge.responses_protocol import MODEL
from windowbridge.workspace import Window

TOKEN = secrets.token_urlsafe(48)


def _post_json(port, path, body, token=TOKEN, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        req_headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            **(headers or {}),
        }
        conn.request("POST", path, json.dumps(body).encode("utf-8"), req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw)
    finally:
        conn.close()


class SingleLaneDefaultsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_missing_or_unreadable_desktop_session_has_actionable_error_and_no_write(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp, DOTWINDOW_API_TOKEN=""):
            session = Path(tmp) / "DotWindow/native-local-session.dpapi"
            session.parent.mkdir()
            for raw in (None, b"broken-test-blob", b"x" * 4097, protect(b"bad token")):
                if raw is not None:
                    session.write_bytes(raw)
                for flag in ("--desktop", "--compat-chat"):
                    err = io.StringIO()
                    with (self.subTest(flag=flag, present=bool(raw)), redirect_stdout(io.StringIO()),
                          redirect_stderr(err), patch("windowbridge.workspace.main") as launch,
                          self.assertRaises(SystemExit) as result):
                        parity_desktop.run([flag])
                    launch.assert_not_called()
                    self.assertEqual(result.exception.code, 2)
                    self.assertIn("--diagnose", err.getvalue())
                    self.assertNotIn("broken-test-blob", err.getvalue())
                    self.assertEqual(session.read_bytes() if session.exists() else None, raw)

    def test_parity_desktop_defaults_to_single_lane_a(self):
        buf = io.StringIO()
        with TemporaryDirectory() as local, patch.dict(os.environ, LOCALAPPDATA=local), redirect_stdout(buf):
            parity_desktop.diagnostics()
        diag = json.loads(buf.getvalue())
        self.assertEqual(diag["configured_lane"], "A")
        self.assertEqual(diag["desktop_routing"], "single-lane A queue")

        captured_env = {}
        captured_argv = []
        with TemporaryDirectory() as tmp:
            prof = Path(tmp)
            (prof / "native-local-session.dpapi").write_bytes(protect(TOKEN.encode("ascii")))

            def fake_main(*, desktop_token=None):
                captured_env.update(
                    {k: v for k, v in os.environ.items() if k.startswith("DOTWINDOW_")}
                )
                captured_argv.extend(parity_desktop.sys.argv[1:])
                return desktop_token

            saved_env = dict(os.environ)
            saved_argv = list(parity_desktop.sys.argv)
            try:
                with (
                    patch.dict(os.environ, LOCALAPPDATA=tmp),
                    patch("windowbridge.config.profile", return_value=prof),
                    patch("windowbridge.workspace.main", side_effect=fake_main),
                ):
                    result = parity_desktop.run(["--desktop"])
            finally:
                os.environ.clear()
                os.environ.update(saved_env)
                parity_desktop.sys.argv[:] = saved_argv

        self.assertEqual(result, TOKEN)
        self.assertEqual(captured_env["DOTWINDOW_API_LANES"], "A")
        self.assertEqual(captured_env["DOTWINDOW_API_TIMEOUT"], "300")
        self.assertEqual(captured_env["DOTWINDOW_API_QUEUE_TIMEOUT"], "900")
        self.assertEqual(captured_env["DOTWINDOW_API_OFFICIAL"], "0")
        self.assertEqual(captured_argv, ["--api", "--api-auto-approve"])

    def test_window_defaults_to_a_and_explicit_chat_preference_is_saved(self):
        fresh = History(":memory:")
        self.addCleanup(fresh.db.close)
        win = Window(fresh, offline=True)
        self.addCleanup(win.close)
        self.assertEqual(win.lanes, "A")
        self.assertEqual(list(win.next.keys()), ["A"])

        legacy = History(":memory:")
        self.addCleanup(legacy.db.close)
        legacy.db.execute(
            "CREATE TABLE IF NOT EXISTS channel_pool (id INTEGER PRIMARY KEY, lanes TEXT NOT NULL)"
        )
        legacy.db.execute("INSERT OR REPLACE INTO channel_pool VALUES (1, 'ABCDEF')")
        legacy.db.commit()
        win2 = Window(legacy, offline=True)
        self.addCleanup(win2.close)
        self.assertEqual(win2.lanes, "ABCDEF")
        win2.set_pool("A")
        self.assertEqual(win2.lanes, "A")
        self.assertEqual(list(win2.next.keys()), ["A"])
        row = legacy.db.execute("SELECT lanes FROM channel_pool WHERE id=1").fetchone()
        self.assertEqual(row[0], "A")


class SingleLaneAQueueRuntimeTests(unittest.TestCase):
    def test_invalid_queue_timeout_and_per_owner_rejected(self):
        with self.assertRaises(ValueError):
            start_native(0, TOKEN, lanes=("A",), native_timeout=90, queue_timeout=60)
        with self.assertRaises(ValueError):
            start_native(0, TOKEN, lanes=("A",), native_timeout=90, queue_timeout=4000)
        with self.assertRaises(ValueError):
            start_native(0, TOKEN, lanes=("A",), per_owner=0)
        with self.assertRaises(ValueError):
            start_native(0, TOKEN, lanes=("A",), per_owner=33)

    def test_queue_wait_separated_from_execution_deadline_on_reserve(self):
        server, pending = start_native(
            0,
            TOKEN,
            lanes=("A",),
            native_timeout=30,
            queue_timeout=900,
            per_owner=24,
        )
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        pending.verified_lanes = ("A",)
        pending.verified_generations = {"A": "genA"}
        port = server.server_address[1]

        results = {}

        def send_req(idx):
            results[idx] = _post_json(
                port,
                "/v1/responses",
                {"model": MODEL, "input": f"turn-{idx}", "store": False},
            )

        t1 = threading.Thread(target=send_req, args=(1,))
        t2 = threading.Thread(target=send_req, args=(2,))
        t1.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and pending.queue_snapshot()["queued_total"] < 1:
            time.sleep(0.01)
        call1, lane1 = pending.get_for({"A": "genA"})
        self.assertEqual(lane1, "A")
        self.assertTrue(pending.dispatch(call1))
        call1.route = ("A", "genA", call1.native_lease.mid)
        # Active call1 was tightened from 900s queue window to 30s execution window.
        rem1 = call1.deadline - time.monotonic()
        self.assertGreater(rem1, 20)
        self.assertLessEqual(rem1, 31)

        t2.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and pending.queue_snapshot()["queued_total"] < 1:
            time.sleep(0.01)
        queued = pending.queued_calls()
        self.assertEqual(len(queued), 1)
        _, call2 = queued[0]
        # Queued call2 has the 900s queue window while waiting behind call1.
        self.assertGreater(call2.deadline - time.monotonic(), 800)
        # Simulate call2 having waited until only 5s remain in its queue window.
        call2.deadline = time.monotonic() + 5.0

        from windowbridge.api.bridge import complete

        call1.finish(200, complete(call1, "reply-1"))
        pending.acknowledge(call1)
        call2_res, lane2 = pending.get_for({"A": "genA"})
        self.assertIs(call2_res, call2)
        self.assertEqual(lane2, "A")
        # Upon reserve onto lane A, call2 gets a fresh 30s execution window.
        rem2 = call2.deadline - time.monotonic()
        self.assertGreater(rem2, 20)
        self.assertLessEqual(rem2, 31)
        self.assertTrue(pending.dispatch(call2))
        call2.route = ("A", "genA", call2.native_lease.mid)
        call2.finish(200, complete(call2, "reply-2"))
        pending.acknowledge(call2)

        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(results[1][0], 200)
        self.assertEqual(results[2][0], 200)

    def test_high_depth_single_owner_fifo_auxiliary_priority_and_disconnect_isolation(self):
        tmp = self.enterContext(TemporaryDirectory())
        meta_log = Path(tmp) / "agent-meta.log"
        server, pending = start_native(
            0,
            TOKEN,
            lanes=("A",),
            native_timeout=60,
            queue_timeout=900,
            per_owner=24,
            codex_agent=AgentConfig(frozenset({"exec"})),
            resource_path=Path(tmp) / "journal.sqlite3",
            scheduler_path=Path(tmp) / "jobs.sqlite3",
        )
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        pending.desktop_priority = True
        pending.log_agent_meta = True
        pending.log_agent_meta_path = meta_log
        pending.verified_lanes = ("A",)
        pending.verified_generations = {"A": "genA"}
        port = server.server_address[1]

        results = {}
        threads = []

        def submit(tag, *, auxiliary=False):
            body = {
                "model": "gpt-6.2-astra",
                "input": f"task-{tag}",
                "store": False,
                "prompt_cache_key": f"sess-{tag}",
                "tools": [] if auxiliary else [{"type": "custom", "name": "exec"}],
                **({"max_output_tokens": 512} if auxiliary else {}),
            }
            results[tag] = _post_json(port, "/v1/responses", body)

        # Submit 10 interactive + 2 auxiliary (12 total > legacy per_owner=8).
        t0 = threading.Thread(target=submit, args=("i0",))
        t0.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and pending.queue_snapshot()["queued_total"] < 1:
            time.sleep(0.01)
        active_call, active_lane = pending.get_for({"A": "genA"})
        self.assertEqual(active_lane, "A")
        self.assertTrue(pending.dispatch(active_call))
        active_call.route = ("A", "genA", active_call.native_lease.mid)
        threads.append(t0)

        for tag, aux in [
            ("aux1", True),
            ("i1", False),
            ("i2", False),
            ("aux2", True),
            ("i3", False),
            ("i4", False),
            ("i5", False),
            ("i6", False),
            ("i7", False),
            ("i8", False),
            ("i9", False),
        ]:
            th = threading.Thread(target=submit, args=(tag,), kwargs={"auxiliary": aux})
            th.start()
            threads.append(th)
            # Preserve exact arrival ordering for deterministic FIFO check.
            expected = len(threads) - 1
            end = time.monotonic() + 5
            while time.monotonic() < end and pending.queue_snapshot()["queued_total"] < expected:
                time.sleep(0.005)

        snap = pending.queue_snapshot()
        self.assertTrue(snap["single_lane"])
        self.assertEqual(snap["lanes"], ("A",))
        self.assertEqual(snap["in_flight"], 1)
        self.assertEqual(snap["queued_total"], 11)
        self.assertEqual(snap["queued_interactive"], 9)
        self.assertEqual(snap["queued_auxiliary"], 2)
        self.assertIsNotNone(snap["oldest_wait_s"])

        # Verify diagnostic() surfaces single-lane A queue metrics cleanly.
        fake_win = SimpleNamespace(
            states={"A": {"stage": "taken", "generation": "genA", "mid": active_call.native_lease.mid}},
            verified=lambda l: l == "A",
        )
        ctrl = NativeController(fake_win, pending, ("A",), auto_approve=True)
        diag_text = ctrl.diagnostic()
        self.assertIn("单通道 A 队列", diag_text)
        self.assertIn("进行中 1", diag_text)
        self.assertIn("排队 11", diag_text)

        # Cancel one middle queued interactive call (i5) before dispatch.
        for rid, c in pending.queued_calls():
            if "task-i5" in getattr(c, "agent_prompt", ""):
                pending.disconnect(pending.owner_scope, rid)
                break

        # Expire auxiliary grace timer so auxiliary turns are eligible once interactive drains.
        for _rid, c in pending.queued_calls():
            if getattr(c, "native_auxiliary", False):
                c.native_not_before = 0

        from windowbridge.api.bridge import complete

        def finish_call(c, reply_text):
            receipt = json.dumps(
                {
                    "mid": c.native_lease.mid,
                    "alias": c.astra_child["alias"],
                    "ok": True,
                    "handle": "h_" + c.id[:8],
                    "model": c.astra_child["model"],
                    "reasoning_effort": c.astra_child["effort"],
                    "reply": reply_text,
                },
                ensure_ascii=False,
            )
            c.finish(200, complete(c, receipt))
            pending.acknowledge(c)

        finish_call(active_call, "done-i0")
        order = ["i0"]
        while True:
            nxt = pending.get_for({"A": "genA"})
            if nxt is None:
                break
            c, lane = nxt
            self.assertEqual(lane, "A")
            self.assertTrue(pending.dispatch(c))
            c.route = ("A", "genA", c.native_lease.mid)
            prompt = getattr(c, "agent_prompt", "")
            matched = next(
                tag
                for tag in ("aux1", "aux2", "i1", "i2", "i3", "i4", "i5", "i6", "i7", "i8", "i9")
                if f"task-{tag}" in prompt
            )
            order.append(matched)
            finish_call(c, f"done-{matched}")

        for th in threads:
            th.join(timeout=5)

        # All remaining interactive turns drained strictly FIFO before any auxiliary turn.
        self.assertEqual(
            order,
            ["i0", "i1", "i2", "i3", "i4", "i6", "i7", "i8", "i9", "aux1", "aux2"],
        )
        self.assertEqual(results["i5"][0], 409)
        for tag in order:
            self.assertEqual(results[tag][0], 200)

        log_text = meta_log.read_text(encoding="utf-8")
        self.assertIn("lane=A", log_text)
        self.assertIn("queue_ms=", log_text)
        self.assertNotIn("task-i1", log_text)


if __name__ == "__main__":
    unittest.main()
