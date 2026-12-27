"""Local, read-only queue metadata with explicitly selected operator actions."""

from __future__ import annotations

import sqlite3

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from .policy import save_desktop_lanes, saved_desktop_lanes
from .scheduler import ScheduleError

ACTION_LABELS = {
    "queued": "取消排队",
    "active": "请求取消任务",
    "cancel": "请求取消原任务",
    "discard": "放弃未保存的回复…",
    "release_idle": "释放空闲通道…",
}
CONFIRMATIONS = {
    "queued": "取消选中的排队任务？它将不会被发送。",
    "active": "请求取消选中的任务？等待远端确认期间通道仍会被占用。已取件的工作可能仍在运行。",
    "cancel": "仅请求取消原任务，收到远端确认后才会释放通道。已取件的工作可能仍在运行。继续吗？",
    "discard": "请先在原 Dot 对话核对回复。放弃后将确认已读，未保存的回复无法在窗桥中找回，原请求不会重发。确定放弃？",
    "release_idle": "原通道当前空闲，无法证明原任务的执行结果。确认已核对原对话并释放本地占用？窗桥不会重发。",
}


def duration(seconds):
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes} 分 {rest:02d} 秒"


def read_only_dialog(parent, title, text, note=None):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(720, 510)
    layout = QVBoxLayout(dialog)
    if note:
        layout.addWidget(QLabel(note))
    body = QPlainTextEdit(dialog)
    body.setReadOnly(True)
    body.setPlainText(text)
    layout.addWidget(body)
    close = QPushButton("关闭")
    close.clicked.connect(dialog.accept)
    layout.addWidget(close, 0, Qt.AlignRight)
    dialog.exec()
    dialog.deleteLater()


def show_diagnostic(parent, api):
    text = "\n\n".join(filter(None, (api.diagnostic(), api.metrics.details())))
    read_only_dialog(parent, "API 诊断与耗时统计", text)


def configure_desktop_lanes(parent, db):
    try:
        try:
            current = saved_desktop_lanes(db)
        except ValueError:
            # Let the operator replace a malformed preference without starting a listener.
            current = ()
        value, ok = QInputDialog.getText(
            parent,
            "桌面 API 默认通道",
            "请选择已验证且允许处理 API 请求的通道，用英文逗号分隔。\n"
            "默认使用 A，启动参数 --lanes 优先。普通聊天设置保持不变。\n"
            "若本次已启动过 API，请重启窗桥使更改生效。切换开关不会更换当前通道。",
            text=",".join(current),
        )
        if not ok:
            return
        lanes = save_desktop_lanes(db, value)
    except ValueError:
        QMessageBox.warning(parent, "通道格式无效", "请输入不重复的 A–Z 单字母通道，例如 A 或 A,B。")
    except sqlite3.Error:
        QMessageBox.warning(parent, "保存失败", "请检查本地聊天数据库。")
    else:
        QMessageBox.information(parent, "已保存", "桌面 API 默认通道已设为 " + ", ".join(lanes) + "。")


class QueueDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.api = window.native_api
        self.rows = []
        self.setWindowTitle("窗桥 · API 任务队列")
        self.resize(790, 455)
        self.setMinimumSize(665, 365)
        self.setStyleSheet("""
            QDialog {background:#fafbfd}
            QTableWidget {background:white; border:1px solid #dde5ee; border-radius:9px;
                          outline:none; selection-background-color:#e5efff; selection-color:#163866}
            QHeaderView::section {background:#f1f5fb; color:#445975; border:0; padding:9px}
            QTableWidget::item {padding:5px; border:0; border-bottom:1px solid #eef2f7}
            QPushButton {padding:8px 12px}
            #secondary:disabled {background:#eef2f7; color:#798499}
            #queueAction:enabled {color:#a4332a; background:#ffefec}
            #queueAction:hover {background:#ffe0db}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        header = QHBoxLayout()
        self.summary = QLabel()
        self.summary.setObjectName("title")
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.PlainText)
        header.addWidget(self.summary, 1)
        self.pause = QPushButton()
        self.pause.setObjectName("secondary")
        self.pause.setToolTip("暂停后仍会处理已经接收的请求")
        self.pause.clicked.connect(self.toggle_pause)
        header.addWidget(self.pause)
        layout.addLayout(header)
        self.table = QTableWidget(0, 6)
        self.table.setAccessibleName("API 任务列表")
        self.table.setHorizontalHeaderLabels(["状态", "通道", "类型", "优先级", "排队时长", "执行时长"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(40)
        head = self.table.horizontalHeader()
        head.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        head.setSectionResizeMode(0, QHeaderView.Stretch)
        for i in range(1, 6):
            head.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        self.table.itemSelectionChanged.connect(self.update_buttons)
        layout.addWidget(self.table, 1)
        self.note = QLabel()
        self.note.setObjectName("hint")
        self.note.setTextFormat(Qt.PlainText)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        buttons = QHBoxLayout()
        self.inspect = QPushButton("重新核对通道")
        self.inspect.clicked.connect(self.recheck)
        buttons.addWidget(self.inspect)
        self.view = QPushButton("查看回执")
        self.view.clicked.connect(self.view_receipt)
        buttons.addWidget(self.view)
        self.action = QPushButton()
        self.action.setObjectName("queueAction")
        self.action.clicked.connect(self.resolve)
        buttons.addWidget(self.action)
        buttons.addStretch()
        if getattr(self.api.pending, "desktop_priority", False):
            configure = QPushButton("默认通道…")
            configure.clicked.connect(self.configure_lanes)
            buttons.addWidget(configure)
        stats = QPushButton("诊断与耗时")
        stats.clicked.connect(self.diagnostics)
        buttons.addWidget(stats)
        close = QPushButton("关闭")
        close.setObjectName("primary")
        close.clicked.connect(self.close)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.finished.connect(self.timer.stop)

    def present(self):
        self.refresh()
        self.timer.start(1000)
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def diagnostics(self):
        show_diagnostic(self, self.api)

    def configure_lanes(self):
        configure_desktop_lanes(self, self.window.h.db)

    def toggle_pause(self):
        if getattr(self.api, "enabled", True):
            self.api.paused = not self.api.paused
        self.refresh()

    def selected(self):
        index = self.table.currentRow()
        if self.table.selectedItems() and 0 <= index < len(self.rows):
            return self.rows[index]
        return None

    def describe(self, row):
        lane = row["lanes"][0]
        phase = row["phase"]
        if phase == "recovery":
            lease = self.api.recoveries.get(lane)
            if lease and lease.id == row["id"]:
                reason, action = self.api.recovery_info(lease)
                row.update(lease=lease, action=action)
                return "待恢复 · " + reason
            return "正在核对"
        if phase == "queued":
            row["action"] = "queued"
            return f"排队中 · 任务 {row['number']}"
        if phase == "parked":
            row["action"] = "queued"
            return "等待原配置恢复" if row["kind"] == "background" else "等待原客户端重连"
        if phase == "ack":
            return "等待确认已读"
        suffix = f" · 任务 {row['number']}"
        if row["cancel_requested"]:
            return "等待确认取消" + suffix
        if self.api.can_request_cancel(lane, row["id"]):
            row["action"] = "active"
        call = self.api.owned.get(lane)
        if not call:
            return "等待派发" + suffix
        if self.window.busy.get(lane) == "send":
            return "发送中" + suffix
        state = self.window.states.get(lane, {})
        if (state.get("lane", lane), state.get("generation"), state.get("mid")) != call.route:
            return "等待通道确认" + suffix
        return {"received": "等待取件", "taken": "已取件", "answered": "处理回执"}.get(
            state.get("stage"), "进行中"
        ) + suffix

    def refresh(self):
        snap = self.api.pending.queue_snapshot(details=True)
        recovery = len(snap["recovery_lanes"])
        enabled = getattr(self.api, "enabled", True)
        state = "API 已关闭" if not enabled else "已暂停接单" if self.api.paused else ""
        self.summary.setText(
            f"进行中 {snap['in_flight']}    排队 {snap['queued_total']}    待恢复 {recovery}"
            + (f"    待接回 {snap['parked_total']}" if snap.get("parked_total") else "")
            + (f"    ·    {state}" if state else "")
        )
        self.pause.setEnabled(enabled)
        self.pause.setText("恢复接单" if enabled and self.api.paused else "暂停接单")
        old = self.selected()
        self.rows = snap["rows"]
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(self.rows))
            selected = None
            for index, row in enumerate(self.rows):
                if old and old["id"] == row["id"]:
                    selected = index
                category = {
                    "interactive": "交互",
                    "background": "后台",
                    "auxiliary": "辅助",
                }.get(row.get("kind"), "—")
                if "operation" in row:
                    category += " · " + ("Responses" if row["operation"] == "responses" else "Chat")
                lanes = ", ".join(row["lanes"])
                labels = ("低", "普通", "高")
                priority = labels[row["priority"]] if "priority" in row else "—"
                if row.get("effective_priority") != row.get("priority") and "effective_priority" in row:
                    priority += " → " + labels[row["effective_priority"]]
                values = (
                    self.describe(row),
                    lanes if len(lanes) <= 10 else f"{len(row['lanes'])} 条",
                    category,
                    priority,
                    duration(row.get("wait_s")),
                    duration(row.get("run_s")),
                )
                for column, value in enumerate(values):
                    item = self.table.item(index, column)
                    if item is None:
                        item = QTableWidgetItem()
                        self.table.setItem(index, column, item)
                    item.setText(value)
                    item.setToolTip(lanes if column == 1 else value)
            if selected is None:
                self.table.clearSelection()
            elif self.table.currentRow() != selected or not self.table.selectedItems():
                self.table.selectRow(selected)
        lanes = ", ".join(snap["lanes"])
        if recovery:
            hint = "请选择待恢复任务核对原通道。结果未确认时，窗桥不会重新发送。"
        elif snap.get("parked_total"):
            hint = "待接回任务需恢复原配置或重连原客户端，超出原排队期限后会失效。"
        elif not enabled:
            hint = "已接收的任务会继续处理。可在「API 管理」中重新开启服务。"
        elif self.api.paused:
            hint = "暂停期间会继续处理已接收的任务。"
        elif self.rows:
            hint = "选择任务可取消排队，或在通道支持时请求取消执行中的任务。"
        else:
            hint = "当前没有任务。"
        alerts = getattr(self.api, "alerts", ())
        warning = ("\n提醒 · " + "，".join(alerts)) if alerts else ""
        self.note.setText(f"API 通道 {lanes}    ·    {hint}{warning}")
        self.update_buttons()

    def update_buttons(self):
        row = self.selected() or {}
        lease = row.get("lease")
        self.inspect.setVisible(bool(lease))
        self.view.setVisible(bool(lease and row.get("action") == "discard"))
        if lease:
            self.view.setEnabled(bool(self.window.states.get(lease.lane, {}).get("answer")))
        self.inspect.setEnabled(
            bool(
                lease
                and lease.lane in self.api.policy.lanes
                and self.api.pending.recovery_status(lease) is not None
                and lease.lane not in self.window.busy
                and not self.window.local_only
            )
        )
        self.action.setEnabled(bool(row.get("action")))
        default = {
            "active": "等待确认取消" if row.get("cancel_requested") else "请求取消任务",
            "recovery": "暂不可处理",
            "ack": "等待确认已读",
        }.get(row.get("phase"), "取消排队")
        self.action.setText(ACTION_LABELS.get(row.get("action"), default))

    def view_receipt(self):
        # Explicit, local, plain-text inspection only. Never render worker HTML
        # or mark a reply as read just because an operator inspected it.
        lease = (self.selected() or {}).get("lease")
        if not lease or self.api.recovery_info(lease)[1] != "discard":
            self.refresh()
            return
        answer = self.window.states[lease.lane].get("answer")
        if not isinstance(answer, str) or not answer:
            return
        read_only_dialog(
            self,
            f"通道 {lease.lane} · 原始回执（只读）",
            answer,
            "查看或关闭不会确认已读。回执可能包含工具提案，请勿直接执行。",
        )

    def recheck(self):
        lease = (self.selected() or {}).get("lease")
        if lease and lease.lane in self.api.policy.lanes and self.api.recoveries.get(lease.lane) == lease:
            self.window.poll_lane(lease.lane)
            self.refresh()

    def resolve(self):
        # The timer and worker may advance while the confirmation dialog is open.
        row = self.selected() or {}
        action = row.get("action")
        if not action:
            return
        prompt = CONFIRMATIONS[action]
        if action in ("queued", "active") and "number" in row:
            prompt = f"任务 {row['number']} · " + prompt
        if (
            QMessageBox.question(
                self, ACTION_LABELS[action], prompt, QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            != QMessageBox.Yes
        ):
            return
        try:
            if action == "queued":
                changed = self.api.pending.cancel_queued(row["id"])
            elif action == "active":
                changed = self.api.request_cancel(row["lanes"][0], row["id"])
            else:
                changed = self.api.resolve_recovery(row["lease"], action)
        except (OSError, sqlite3.Error, ScheduleError):
            QMessageBox.warning(self, "操作未确认", "请检查本地记录，再核对原通道。")
        else:
            if not changed:
                QMessageBox.information(self, "任务已变化", "原任务状态已变化，请重新选择。")
        self.refresh()
