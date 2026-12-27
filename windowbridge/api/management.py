"""Local controls and content-free queue status for the workspace's API page."""

import sqlite3

from PySide6.QtCore import QPoint, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QApplication, QFrame, QPushButton, QWidget

from .desktop import PORT
from .policy import saved_desktop_lanes
from .queue_dialog import configure_desktop_lanes, show_diagnostic

STYLE = """
#apiCard {background:white; border:1px solid #dfe6f0; border-radius:14px}
#divider {background:#edf1f6; border:0}
#description {color:#61738a; font-size:13px}
#field {color:#586b83; font-size:14px}
#value {color:#1b304e; font-size:14px; font-weight:500}
#endpoint {font-family:Consolas; font-size:15px; color:#144884}
#count {font-size:24px; color:#182d49; font-weight:600}
#serviceState {font-size:12px; font-weight:600; padding:4px 10px; border-radius:9px;
               color:#56677f; background:#e9eef5}
#serviceState[status="on"] {color:#08714e; background:#def6eb}
#serviceState[status="waiting"] {color:#945506; background:#fff0d6}
#apiAction {color:#1d5dbe; font-size:13px; padding:8px 12px; background:#eef4ff; border-radius:8px}
#apiAction:hover {background:#dfebff}
#apiAction:focus {background:#dbeaff}
#apiAction:disabled {background:#f2f5f9; color:#8695aa}
#apiLink {font-size:13px; color:#195abb; padding:7px 10px; font-weight:600}
#apiLink:hover, #apiLink:focus {background:#eef4ff}
#apiLink:disabled {color:#8191a9}
"""


class ApiSwitch(QPushButton):
    def __init__(self):
        super().__init__()
        self.setCheckable(True)
        self.setAccessibleName("本机 API 服务")
        self.setFixedSize(56, 34)
        self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        if self.hasFocus():
            painter.setPen(QPen(QColor("#97baf7"), 1.5))
            painter.drawRoundedRect(QRectF(1, 1, 54, 32), 16, 16)
            painter.setPen(Qt.NoPen)
        color = "#1856b7" if self.underMouse() else "#2365d2"
        painter.setBrush(QColor(color if self.isChecked() else "#93a3b9"))
        painter.drawRoundedRect(QRectF(4, 4, 48, 26), 13, 13)
        painter.setBrush(QColor("white"))
        painter.drawEllipse(QPoint(39 if self.isChecked() else 17, 17), 10, 10)
        painter.end()


class ApiManagementPage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.host = window
        self.setObjectName("paper")
        self.setStyleSheet(STYLE)
        _, box, btn, label = window.agent_widgets
        outer = box(self, h=True, space=0)
        content = QWidget()
        content.setMaximumWidth(810)
        outer.addWidget(content, 1)
        stack = box(content, pad=22, space=0)
        stack.addStretch(1)

        heading = box(h=True, space=12)
        heading.addWidget(label("本机 API 服务", "hero"))
        self.state = label("", "serviceState")
        heading.addWidget(self.state, 0, Qt.AlignVCenter)
        heading.addStretch()
        self.toggle = ApiSwitch()
        self.toggle.clicked.connect(self.toggle_listener)
        heading.addWidget(self.toggle)
        stack.addLayout(heading)
        stack.addSpacing(7)
        self.explanation = label("", "description")
        self.explanation.setWordWrap(True)
        stack.addWidget(self.explanation)
        self.error = label("", "alert")
        self.error.setStyleSheet("#alert { margin-top:12px }")
        self.error.setWordWrap(True)
        self.error.hide()
        stack.addWidget(self.error)
        stack.addSpacing(24)

        def card():
            frame = QFrame()
            frame.setObjectName("apiCard")
            stack.addWidget(frame)
            body = box(frame, space=0)
            body.setContentsMargins(20, 4, 20, 4)
            return body

        def divider(layout, vertical=False):
            line = QFrame()
            line.setObjectName("divider")
            if vertical:
                line.setFixedSize(1, 42)
                layout.addWidget(line, 0, Qt.AlignVCenter)
            else:
                line.setFixedHeight(1)
                layout.addWidget(line)

        def action(text, fn):
            button = QPushButton(text)
            button.setObjectName("apiAction")
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(fn)
            return button

        settings = card()

        def field(name, button=None, *, style="value"):
            row = box(h=True, space=12)
            row.setContentsMargins(0, 11, 0, 11)
            caption = label(name, "field")
            caption.setFixedWidth(85)
            row.addWidget(caption)
            value = label("", style)
            value.setMinimumHeight(34)
            value.setWordWrap(True)
            row.addWidget(value, 1)
            if button is not None:
                row.addWidget(button)
            settings.addLayout(row)
            return value

        self.copy = btn("copy", "复制 API 基础地址", self.copy_address, "  复制地址")
        self.copy.setObjectName("apiAction")
        self.address = field("基础地址", self.copy, style="endpoint")
        self.address.setTextInteractionFlags(Qt.TextSelectableByMouse)
        divider(settings)
        self.configure = action("设置默认通道", self.configure_lanes)
        self.lanes = field("API 通道", self.configure)
        divider(settings)
        self.approval = field("本机审批")
        divider(settings)
        self.pause = action("暂停接单", window.toggle_api_pause)
        self.admission = field("新请求", self.pause)

        stack.addSpacing(24)
        title = box(h=True)
        title.addWidget(label("任务队列", "title"))
        title.addStretch()
        self.diagnostics = btn("pulse", "查看 API 诊断与耗时", self.show_diagnostics, "  诊断与耗时")
        self.queue = btn("queue", "打开 API 任务队列", window.show_queue_panel, "  查看队列")
        for button in (self.diagnostics, self.queue):
            button.setObjectName("apiLink")
            title.addWidget(button)
        stack.addLayout(title)
        stack.addSpacing(10)
        stats = card()
        counts = box(h=True, space=0)
        counts.setContentsMargins(0, 15, 0, 15)
        self.counts = []
        for caption in ("进行中", "排队中", "待恢复", "待接回"):
            if self.counts:
                divider(counts, vertical=True)
            column = box(space=4)
            number = label("—", "count")
            column.addWidget(number, 0, Qt.AlignHCenter)
            column.addWidget(label(caption, "description"), 0, Qt.AlignHCenter)
            counts.addLayout(column, 1)
            self.counts.append(number)
        stats.addLayout(counts)
        self.note = label("", "description")
        self.note.setWordWrap(True)
        stack.addSpacing(12)
        stack.addWidget(self.note)
        stack.addStretch(2)
        self.refresh()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start(1000)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def copy_address(self):
        QApplication.clipboard().setText(self.address.text())
        self.copy.setText("  已复制")
        QTimer.singleShot(1500, self, lambda: self.copy.setText("  复制地址"))

    def configure_lanes(self):
        configure_desktop_lanes(self, self.host.h.db)
        self.refresh()

    def show_diagnostics(self):
        show_diagnostic(self, self.host.native_api)

    def toggle_listener(self, enabled):
        self.error.hide()
        try:
            self.host.set_api_enabled(enabled)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            if isinstance(exc, ValueError):
                message = str(exc)
            elif isinstance(exc, sqlite3.Error):
                message = "无法读取本机调度记录，请检查数据目录和磁盘空间。"
            else:
                message = "无法切换 API 服务，请检查端口是否被占用以及数据目录是否可写。"
            self.error.setText(message)
            self.error.show()
            self.refresh()

    def refresh(self):
        api = self.host.native_api
        enabled = bool(api and api.enabled)
        paused = bool(api and api.paused)
        desktop = not api or getattr(api.pending, "desktop_priority", False)
        verified = api.pending.verified_lanes if api else ()
        port = api.server.server_port if api and api.server else PORT
        self.toggle.setChecked(enabled)
        self.toggle.setToolTip("关闭监听，已接收的任务会继续处理" if enabled else "开启本机 API 服务")
        self.address.setText(f"http://127.0.0.1:{port}/v1")
        self.configure.setVisible(desktop)
        self.approval.setText("自动通过" if api and api.policy.auto else "逐次确认")
        self.pause.setEnabled(enabled)
        self.pause.setText("恢复接单" if enabled and paused else "暂停接单")
        self.queue.setEnabled(api is not None)
        self.diagnostics.setEnabled(api is not None)
        try:
            defaults = saved_desktop_lanes(self.host.h.db) if desktop else ()
        except (ValueError, sqlite3.Error):
            defaults = ()
        lanes = api.policy.lanes if api else defaults
        lane_text = ", ".join(lanes) or "请检查默认通道设置"
        if api:
            lane_text += f"     ·     {len(verified)}/{len(lanes)} 已验证"
            if defaults and lanes != defaults:
                lane_text += "     ·     默认 " + ", ".join(defaults)
        self.lanes.setText(lane_text)
        self.lanes.setToolTip("已验证通道  " + (", ".join(verified) or "无") if api else "首次开启时使用默认通道")
        if not enabled:
            status, title = "off", "已关闭"
            info = ("开启后仅允许持有本机凭据的客户端访问，转发前需在窗桥确认。" if not api else
                    "已停止监听。已接收的任务会继续处理，普通聊天不受影响。")
            admission = "停止监听" if not paused else "停止监听，重新开启后仍将暂停接单"
        elif paused:
            status, title = "waiting", "已暂停接单"
            info = "本机端口仍在监听，已接收的任务会继续处理。"
            admission = "暂停接收新任务"
        elif not verified:
            status, title = "waiting", "等待通道"
            info = "本机端口已开启。请在通道池中检查 API 通道的绑定和验证状态。"
            admission = "等待可用通道"
        else:
            status, title = "on", "运行中"
            info = "仅允许持有本机凭据的客户端访问。关闭服务后，已接收的任务会继续处理。"
            admission = "正常接单"
        if title != self.state.text():
            self.state.setText(title)
            self.state.setProperty("status", status)
            self.state.style().polish(self.state)
        self.explanation.setText(info)
        self.admission.setText(admission)
        snap = api.pending.queue_snapshot() if api else None
        values = (snap["in_flight"], snap["queued_total"], len(snap["recovery_lanes"]),
                  snap.get("parked_total", 0)) if snap else ("—",) * 4
        for number, count in zip(self.counts, values):
            number.setText(str(count))
        alerts = api.alerts if api else ()
        self.note.setText("  ·  ".join(alerts) if alerts else (
            "开启服务后可查看任务和耗时统计。" if not api else
            "开关仅对本次运行生效。普通启动时 API 默认关闭，使用 API 入口启动时自动开启。"
        ))
