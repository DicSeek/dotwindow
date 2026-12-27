"""Native PySide6 system tray integration for DotWindow single-lane A queue."""

from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMenu, QStyle, QSystemTrayIcon


def format_tray_status(snapshot, *, enabled=True, paused=False, taken_timeouts=0):
    """Build concise, content-free tooltip and menu status text from queue snapshot."""
    if not isinstance(snapshot, dict):
        state = "API 已关闭" if not enabled else "已暂停" if paused else "运行中"
        tooltip = f"DotWindow · {state}"
        line = f"队列状态：{state}"
        if taken_timeouts:
            line += f"（单回合超时取消 {taken_timeouts} 次）"
        return tooltip, line
    lanes = snapshot.get("lanes") or ("A",)
    label = f"单通道 {lanes[0]}" if snapshot.get("single_lane") else f"通道 {','.join(lanes)}"
    in_flight = int(snapshot.get("in_flight", 0))
    queued = int(snapshot.get("queued_total", 0))
    qi = int(snapshot.get("queued_interactive", 0))
    qa = int(snapshot.get("queued_auxiliary", 0))
    state = "API 已关闭" if not enabled else "已暂停接单" if paused else "接单中"
    recovery = snapshot.get("recovery_lanes", ())
    warning = f"待恢复 {','.join(recovery)} · " if recovery else ""
    if parked := snapshot.get("parked_total"):
        warning += f"待接回 {parked} · "
    tooltip = f"DotWindow · {state} · {warning}{label} · 进行中 {in_flight} · 排队 {queued}"
    if taken_timeouts:
        tooltip += f" · 超时取消 {taken_timeouts}"
    # Windows shell tooltip is limited to 127 chars.
    if len(tooltip) > 120:
        tooltip = tooltip[:117] + "..."
    line = f"{warning}{label}：进行中 {in_flight}，排队 {queued}（交互 {qi}/后台 {qa}）"
    if not enabled:
        line = "API 已关闭 · " + line
    elif paused:
        line += " [已暂停]"
    if taken_timeouts:
        line += f" [超时取消 {taken_timeouts}]"
    return tooltip, line


def default_icon_path():
    repo_root = Path(__file__).resolve().parents[1]
    for candidate in (repo_root / "DotWindow.ico", repo_root.parent / "DotWindow.ico"):
        if candidate.is_file():
            return candidate
    return None


class DotWindowTray:
    """Lightweight Qt tray icon showing live queue counts with pause/exit controls."""

    def __init__(self, window, *, icon_path=None, available=None, interval_ms=1000):
        self.window = window
        self.available = (
            QSystemTrayIcon.isSystemTrayAvailable()
            if available is None
            else bool(available)
        )
        self.tray = None
        self.menu = None
        self.status_action = None
        self.pause_action = None
        self.timer = None
        self._last_shown = {}
        self._last_alerts = ()
        if not self.available:
            return
        icon = QIcon()
        resolved = Path(icon_path) if icon_path else default_icon_path()
        if resolved and resolved.is_file():
            icon = QIcon(str(resolved))
        if icon.isNull():
            app = QApplication.instance()
            if app is not None:
                icon = app.style().standardIcon(QStyle.SP_ComputerIcon)
        self.tray = QSystemTrayIcon(icon, window)
        self.menu = QMenu(window)
        self.status_action = self.menu.addAction("队列状态：初始化")
        self.status_action.setEnabled(False)
        self.menu.addSeparator()
        show_action = self.menu.addAction("显示主窗口")
        show_action.triggered.connect(self.show_window)
        manage_action = self.menu.addAction("API 管理…")
        manage_action.triggered.connect(self.show_api_panel)
        queue_action = self.menu.addAction("API 任务队列…")
        queue_action.triggered.connect(window.show_queue_panel)
        self.pause_action = self.menu.addAction("暂停接单")
        self.pause_action.triggered.connect(self.toggle_pause)
        self.menu.addSeparator()
        quit_action = self.menu.addAction("退出")
        quit_action.triggered.connect(self.request_exit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._on_activated)
        self.refresh()
        self.tray.show()
        self.timer = QTimer(window)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(interval_ms)

    def _on_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show_window()

    def _snapshot(self, api):
        if api is None:
            return None, False, 0
        pending = getattr(api, "pending", None)
        snap = (
            pending.queue_snapshot()
            if callable(getattr(pending, "queue_snapshot", None))
            else None
        )
        paused = bool(getattr(api, "paused", False))
        taken_timeouts = int(getattr(api, "_taken_timeouts", 0) or 0)
        return snap, paused, taken_timeouts

    def refresh(self):
        if self.tray is None:
            return None
        api = getattr(self.window, "native_api", None)
        enabled = api is not None and getattr(api, "enabled", True)
        snap, paused, taken_timeouts = self._snapshot(api)
        tooltip, line = format_tray_status(
            snap, enabled=enabled, paused=paused, taken_timeouts=taken_timeouts
        )
        alerts = tuple(getattr(api, "alerts", ()))
        now = time.monotonic()
        self._last_shown = {key: at for key, at in self._last_shown.items() if now - at < 300}
        fresh = [a for a in alerts if a not in self._last_shown and a not in self._last_alerts]
        self._last_alerts = alerts
        if alerts:
            tooltip = ("提醒 · " + alerts[0] + "\n" + tooltip)[:120]
            line += f" · 提醒 {len(alerts)} 项"
        if fresh:
            self.tray.showMessage("窗桥 · API 队列提醒", "\n".join(fresh[:3]),
                                  QSystemTrayIcon.MessageIcon.Warning, 8000)
            self._last_shown.update({key: now for key in fresh})
        self.tray.setToolTip(tooltip)
        if self.status_action is not None:
            self.status_action.setText(line)
        if self.pause_action is not None:
            self.pause_action.setEnabled(enabled)
            self.pause_action.setText("恢复接单" if enabled and paused else "暂停接单")
        return tooltip, line

    def show_api_panel(self):
        self.show_window()
        self.window.show_api_panel()

    def show_window(self):
        if hasattr(self.window, "showNormal"):
            self.window.showNormal()
        elif hasattr(self.window, "show"):
            self.window.show()
        if hasattr(self.window, "raise_"):
            self.window.raise_()
        if hasattr(self.window, "activateWindow"):
            self.window.activateWindow()

    def toggle_pause(self):
        api = getattr(self.window, "native_api", None)
        if api is None or not getattr(api, "enabled", True):
            return False
        api.paused = not bool(getattr(api, "paused", False))
        self.refresh()
        return api.paused

    def request_exit(self):
        self.window.close()

    def close(self):
        if self.timer is not None:
            self.timer.stop()
            self.timer = None
        if self.tray is not None:
            self.tray.hide()
            self.tray.deleteLater()
            self.tray = None
        if self.menu is not None:
            self.menu.deleteLater()
            self.menu = None
