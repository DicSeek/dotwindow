"""Offline polling, config.profile_info(), DotWindowTray, and independent desktop pools."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from windowbridge import config, workspace
from windowbridge import history as hist_mod
from windowbridge.api.policy import (
    desktop_lanes,
    save_desktop_lanes,
    saved_desktop_lanes,
)
from windowbridge.api.runtime import NativeRuntime
from windowbridge.api.workspace_controller import NativeController
from windowbridge.tray import DotWindowTray, format_tray_status


class SendPollTimingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _window(self):
        history = hist_mod.History(":memory:")
        self.addCleanup(history.db.close)
        window = workspace.Window(history, offline=True)
        self.addCleanup(window.close)
        self.addCleanup(setattr, window, "native_api", None)
        return window

    def test_native_desktop_send_delays_poll_by_stage(self):
        w = self._window()
        lease = SimpleNamespace(mid="m_1", generation="g_1")
        call = SimpleNamespace(native_lease=lease)
        w.native_api = SimpleNamespace(
            owned={"A": call},
            pending=SimpleNamespace(desktop_priority=True),
            sent=MagicMock(),
            is_held=lambda _lane: False,
        )
        # Stage received -> delay ~0.75s, no immediate poll task
        w.busy["A"] = "send"
        w.tickets["A"] = 1
        t0 = time.monotonic()
        with patch.object(w, "task") as task:
            w.on_result("A", 1, {"stage": "received", "mid": "m_1"})
            task.assert_not_called()
        self.assertGreaterEqual(w.next["A"] - t0, 0.65)
        self.assertLessEqual(w.next["A"] - t0, 1.05)

        # Stage taken -> delay ~0.25s, no immediate poll task
        w.busy["A"] = "send"
        w.tickets["A"] = 2
        t1 = time.monotonic()
        with patch.object(w, "task") as task:
            w.on_result("A", 2, {"stage": "taken", "mid": "m_1"})
            task.assert_not_called()
        self.assertGreaterEqual(w.next["A"] - t1, 0.18)
        self.assertLessEqual(w.next["A"] - t1, 0.45)

        # Terminal stage answered -> immediate poll task
        w.busy["A"] = "send"
        w.tickets["A"] = 3
        with patch.object(w, "task") as task:
            w.on_result("A", 3, {"stage": "answered", "mid": "m_1"})
            self.assertEqual(task.call_args.args[:2], ("A", "poll"))

    def test_non_native_send_still_polls_immediately(self):
        w = self._window()
        w.native_api = None
        w.busy["A"] = "send"
        w.tickets["A"] = 1
        with patch.object(w, "task") as task:
            w.on_result("A", 1, {"stage": "received", "mid": "m_1"})
            self.assertEqual(task.call_args.args[:2], ("A", "poll"))


class ProfileInfoTests(unittest.TestCase):
    def test_profile_info_detects_msix_cache_and_split_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            direct = Path(tmp) / "DotWindow"
            cached = Path(tmp) / "Packages" / config.MSIX_PACKAGE_FAMILY / "LocalCache" / "Local" / "DotWindow"
            direct.mkdir(parents=True)
            cached.mkdir(parents=True)
            (direct / "chats.sqlite3").write_bytes(b"old")
            (cached / "chats.sqlite3").write_bytes(b"new")
            (cached / "site.dpapi").write_bytes(b"tok")
            with patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
                info = config.profile_info()
                self.assertEqual(info["source"], "msix_cache")
                self.assertEqual(Path(info["path"]), cached)
                self.assertTrue(info["direct_has_db"])
                self.assertTrue(info["cached_has_db"])
                self.assertTrue(info["split_detected"])
                self.assertEqual(config.profile(), cached)


class TrayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_closed_api_preserves_queue_and_blocks_stale_pause_actions(self):
        from windowbridge.api.queue_dialog import QueueDialog
        from windowbridge.responses_api import Call

        pending = NativeRuntime()
        self.addCleanup(pending.close)
        pending.owner_scope = "test"
        pending.admit(Call("example"), owner="test", operation="responses", digest="a" * 64)
        win = workspace.QMainWindow()
        self.addCleanup(win.close)
        api = win.native_api = SimpleNamespace(enabled=False, paused=True, pending=pending)
        win.show_api_panel = MagicMock()
        panel = QueueDialog(win)
        self.addCleanup(panel.close)
        tray = DotWindowTray(win, available=False)
        tray.tray = tray.pause_action = MagicMock()
        self.addCleanup(tray.close)

        tray.toggle_pause()
        panel.toggle_pause()
        self.assertTrue(api.paused)
        for text in (*tray.refresh(), panel.summary.text()):
            self.assertIn("API 已关闭", text)
            self.assertIn("排队 1", text)
            self.assertNotIn("已暂停", text)
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertFalse(panel.pause.isEnabled())
        tray.pause_action.setEnabled.assert_called_with(False)
        with patch.object(tray, "show_window") as show:
            tray.show_api_panel()
            show.assert_called_once()
            win.show_api_panel.assert_called_once()

        api.enabled = True
        tray.refresh()
        panel.refresh()
        self.assertTrue(panel.pause.isEnabled())
        self.assertEqual(panel.pause.text(), "恢复接单")
        tray.pause_action.setEnabled.assert_called_with(True)

    def test_alerts_redact_queue_data_and_notify_once_until_cleared(self):
        from windowbridge.responses_api import Call

        pending = NativeRuntime()
        self.addCleanup(pending.close)
        win = SimpleNamespace()
        api = win.native_api = NativeController(win, pending, ("A",), True)
        tray = DotWindowTray(win, available=False)
        tray.tray = MagicMock()
        call = Call("PRIVATE_REQUEST")
        pending.admit(call, owner="PRIVATE_OWNER", operation="responses", digest="a" * 64)
        call.native_admitted_at -= 61
        api.refresh_alerts(time.monotonic())
        self.assertEqual(api.alerts, ("排队已超过 60 秒", "有排队任务，当前没有已验证通道"))
        rows = pending.queue_snapshot(details=True)["rows"]
        self.assertEqual((rows[0]["priority"], rows[0]["effective_priority"]), (1, 2))
        original = api.alerts
        with patch("windowbridge.tray.time.monotonic", return_value=1000) as clock:
            for _ in range(5):
                tray.refresh()
            self.assertEqual(tray.tray.showMessage.call_count, 1)
            api.alerts = ()
            tray.refresh()
            api.alerts = original
            clock.return_value += 15
            tray.refresh()
            clock.return_value += 301
            tray.refresh()
            self.assertEqual(tray.tray.showMessage.call_count, 1)
            api.alerts = ()
            tray.refresh()
            api.alerts = original
            tray.refresh()
            self.assertEqual(tray.tray.showMessage.call_count, 2)
        self.assertNotIn("PRIVATE_", str(tray.tray.mock_calls))

    def test_format_tray_status_and_unavailable_noop(self):
        snap = {
            "lanes": ("A",),
            "single_lane": True,
            "in_flight": 1,
            "queued_total": 3,
            "queued_interactive": 2,
            "queued_auxiliary": 1,
        }
        tooltip, line = format_tray_status(snap, paused=False, taken_timeouts=1)
        self.assertIn("单通道 A", tooltip)
        self.assertIn("进行中 1", tooltip)
        self.assertIn("排队 3", tooltip)
        self.assertIn("超时取消 1", line)

        win = SimpleNamespace(native_api=SimpleNamespace(paused=False, pending=SimpleNamespace(queue_snapshot=lambda: snap)), close=MagicMock())
        tray = DotWindowTray(win, available=False)
        self.assertFalse(tray.available)
        self.assertIsNone(tray.refresh())
        self.assertTrue(tray.toggle_pause())
        self.assertTrue(win.native_api.paused)
        tray.request_exit()
        win.close.assert_called_once()
        tray.close()


class DesktopPoolIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_saved_preferences_do_not_read_or_overwrite_the_chat_pool(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "窗 桥#1"
        self.assertEqual(desktop_lanes(folder), ("A",))
        self.assertFalse(folder.exists())
        history = hist_mod.History(folder / "chats.sqlite3")
        self.addCleanup(history.db.close)
        w = workspace.Window(history, offline=True)
        self.addCleanup(w.close)
        w.set_pool("BC")
        self.assertEqual(desktop_lanes(folder), ("A",))
        self.assertEqual(save_desktop_lanes(history.db, "b, A "), ("B", "A"))
        self.assertEqual(desktop_lanes(folder), ("B", "A"))
        self.assertEqual(desktop_lanes(folder, "D"), ("D",))
        self.assertEqual(workspace.desktop_title(desktop_lanes(folder)),
                         "Codex Desktop · dot · Lane B,A Queue · 127.0.0.1:8765 · Auto")
        for value in ("", "A,", "A,a", "AA", "1", "A;B", "Ａ", "ſ", "ı"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                save_desktop_lanes(history.db, value)
            with self.assertRaises(ValueError):
                desktop_lanes(folder, value)
        self.assertEqual(desktop_lanes(folder), ("B", "A"))
        self.assertEqual(history.db.execute("SELECT lanes FROM channel_pool").fetchone(), ("BC",))
        with history.db:
            history.db.execute("UPDATE api_channel_pool SET lanes='A,1'")
        with self.assertRaises(ValueError):
            desktop_lanes(folder)
        self.assertEqual(desktop_lanes(folder, "A"), ("A",))

    def test_queue_dialog_updates_desktop_preference_only_for_next_launch(self):
        h = hist_mod.History(":memory:")
        self.addCleanup(h.db.close)
        w = workspace.Window(h, offline=True)
        self.addCleanup(w.close)
        w.set_pool("B")
        rt = NativeRuntime()
        self.addCleanup(rt.close)
        rt.desktop_priority = True
        w.configure_api_lanes(rt.lanes)
        w.native_api = NativeController(w, rt, rt.lanes, True)
        w.show_queue_panel()
        panel = w.queue_panel
        self.addCleanup(panel.close)
        with patch.object(workspace.QInputDialog, "getText", side_effect=[("a,b", True), ("Z", False), ("C,C", True)]) as ask, \
                patch.object(workspace.QMessageBox, "information") as saved, \
                patch.object(workspace.QMessageBox, "warning") as warning:
            for _ in range(3):
                panel.configure_lanes()
            self.assertEqual([x.kwargs["text"] for x in ask.call_args_list], ["A", "A,B", "A,B"])
            saved.assert_called_once()
            warning.assert_called_once()
        self.assertEqual(saved_desktop_lanes(h.db), ("A", "B"))
        self.assertEqual((w.lanes, w.api_lanes, w.native_api.policy.lanes), ("B", ("A",), ("A",)))
        with patch.object(w, "poll_lane") as poll:
            w.tick()
            self.assertEqual([c.args[0] for c in poll.call_args_list], ["B", "A"])

    def test_desktop_launch_keeps_chat_pool_and_separates_api_lane_a(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "chats.sqlite3"
            h = hist_mod.History(db_path)
            w = workspace.Window(h, offline=True)
            w.set_pool("ABCDEF")
            self.assertEqual(w.lanes, "ABCDEF")
            w.close()
            h.db.close()

            created = {}
            fake_server = MagicMock()
            fake_pending = SimpleNamespace(
                wake=None,
                owner_scope="owner",
                log_agent_meta=False,
                desktop_priority=False,
                accepting=True,
                verified_lanes=(),
                verified_generations={},
                scheduler=SimpleNamespace(outstanding=list, timing_summary=lambda: "ok"),
                queue_snapshot=lambda: {"lanes": ("A",), "single_lane": True, "in_flight": 0, "queued_total": 0, "queued_interactive": 0, "queued_auxiliary": 0, "oldest_wait_s": None},
            )
            fake_launcher = MagicMock()
            fake_launcher.start.return_value = True

            real_window = workspace.Window
            def _make_win(hist, offline=False):
                win = real_window(hist, offline=offline)
                created["win"] = win
                return win

            fake_app = MagicMock()
            fake_app.exec.return_value = 0
            with (
                patch.object(workspace, "QApplication", return_value=fake_app),
                patch.object(workspace, "Launcher", return_value=fake_launcher),
                patch.object(workspace, "profile", return_value=Path(tmp)),
                patch.object(workspace, "settings", return_value=Path(tmp) / "site.dpapi"),
                patch.object(workspace, "Window", side_effect=_make_win),
                patch.object(workspace, "request", side_effect=AssertionError("offline test")) as request,
                patch("windowbridge.responses_api.start", return_value=(fake_server, fake_pending)),
                patch("windowbridge.tray.DotWindowTray", return_value=MagicMock()),
                patch.dict(os.environ, {"DOTWINDOW_API_LANES": "A", "DOTWINDOW_API_TIMEOUT": "300", "DOTWINDOW_API_QUEUE_TIMEOUT": "900"}),
                patch("sys.argv", ["workspace", "--api", "--api-auto-approve"]),
            ):
                workspace.main(desktop_token="t" * 48)
            request.assert_not_called()
            created["win"].site_retry.stop()
            created["win"].close()
            self.assertEqual(created["win"].lanes, "ABCDEF")
            self.assertEqual(created["win"].api_lanes, ("A",))
            reopened = hist_mod.History(db_path)
            try:
                self.assertEqual(reopened.db.execute("SELECT lanes FROM channel_pool").fetchone(), ("ABCDEF",))
            finally:
                reopened.db.close()
            self.assertEqual(created["win"].native_api.continuations.ttl, 1800)

    def test_startup_reports_incompatible_scheduler_without_touching_its_contents(self):
        import sqlite3

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "api-jobs.sqlite3"
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE unrelated (id INTEGER)")
        db.close()
        before = path.read_bytes()
        env = {k: v for k, v in os.environ.items() if not k.startswith("DOTWINDOW_")}
        env["DOTWINDOW_API_LANES"] = "A"
        with (
            patch.object(workspace, "QApplication") as app,
            patch.object(workspace, "Launcher"),
            patch.object(workspace, "profile", return_value=root),
            patch.object(workspace, "settings", return_value=root / "site.dpapi"),
            patch.object(workspace, "Window"),
            patch.object(workspace.QMessageBox, "warning") as warning,
            patch.dict(os.environ, env, clear=True),
            patch("sys.argv", ["workspace", "--api"]),
            patch("windowbridge.api.http.ThreadingHTTPServer.server_bind", side_effect=AssertionError("no listener")),
        ):
            workspace.main(desktop_token="t" * 48)
        warning.assert_called_once()
        self.assertIn("调度库格式", warning.call_args.args[2])
        app.return_value.exec.assert_not_called()
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
