"""Assistant management, task composition and local usage views."""

import sqlite3

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem,
    QTabWidget, QVBoxLayout, QWidget,
)

from .assistant_jobs import team_jobs
from .children import EFFORTS


def usage_rows(db, period):
    start = {
        'today': "date('now','localtime')",
        'week': "date('now','localtime','weekday 0','-6 days')",
        'all': "'0001-01-01'",
    }[period]
    return db.execute(f"""
        SELECT alias, model, count(*), sum(creating), count(finished),
               sum(CASE WHEN result='ok' THEN 1 ELSE 0 END),
               round(avg((finished-started)*86400),1),
               sum(CASE WHEN result='ended' THEN 1 ELSE 0 END)
        FROM assistant_usage WHERE date(started,'localtime') >= {start}
        GROUP BY alias,model ORDER BY count(*) DESC,alias
    """).fetchall()


def table(columns):
    view = QTableWidget(0, len(columns))
    view.setHorizontalHeaderLabels(columns)
    view.setSelectionBehavior(QAbstractItemView.SelectRows)
    view.setSelectionMode(QAbstractItemView.SingleSelection)
    view.setEditTriggers(QAbstractItemView.NoEditTriggers)
    view.verticalHeader().hide()
    view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    view.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
    return view


def selected(view):
    cell = view.item(view.currentRow(), 0)
    return cell.data(Qt.UserRole) if cell else None


def fill(view, rows):
    if getattr(view, 'contents_snapshot', None) == rows:
        return
    view.contents_snapshot = rows
    key = selected(view)
    view.setRowCount(len(rows))
    for index, (alias, *fields) in enumerate(rows):
        for col, field in enumerate(fields):
            cell = QTableWidgetItem(str(field))
            cell.setData(Qt.UserRole, alias)
            cell.setToolTip(str(field))
            view.setItem(index, col, cell)
        if alias == key:
            view.selectRow(index)
    if rows and view.currentRow() < 0:
        view.selectRow(0)


def buttons(layout, actions):
    row = QHBoxLayout()
    for text, action in actions:
        button = QPushButton(text)
        button.clicked.connect(action)
        row.addWidget(button)
    row.addStretch()
    layout.addLayout(row)


def channel(child):
    return child.get('channel', child.get('lane', 'A'))


def status(w, key, child):
    lane = child.get('lane', 'A')
    turn = w.turns.get(lane)
    if key in w.chat_queue:
        return '排队中'
    if turn and turn.key == key and turn.finished is None:
        return '工作中'
    if not w.verified(lane) or lane in w.errors:
        return '等待连接'
    if child.get('failed') or not child.get('handle'):
        return '需核对回执'
    if child.get('archived'):
        return '已归档'
    return '空闲' if w.available(lane) else '主对话忙'


class AssistantCenter(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.w = window
        self.setWindowTitle('Dot 子助手中心')
        self.resize(920, 560)
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        pool = self.page('助手管理')
        self.filter = QLineEdit()
        self.filter.setPlaceholderText('按通道、名称、分组或模型查找')
        pool.addWidget(self.filter)
        self.pool = table(['通道', '名称', '分组', '模型', '推理', '状态', '回执'])
        pool.addWidget(self.pool)
        self.pool.doubleClicked.connect(self.open_chat)
        buttons(pool, [('打开历史', self.open_chat), ('编辑助手', self.edit),
                       ('换模型 / 重建', self.rebuild), ('刷新连接', window.refresh),
                       ('批量创建', window.batch_dialog)])
        queue = self.page('任务队列')
        self.queue = table(['通道', '助手', '状态', '上游任务数'])
        queue.addWidget(self.queue)
        queue.addWidget(QLabel('待发任务已加密保存在本机。连接恢复后自动继续。撤下待发任务会保留草稿。'))
        buttons(queue, [('打开任务', self.open_chat), ('撤下待发任务', self.cancel)])
        self.team_page(self.page('多助手协作'))
        usage = self.page('用量统计')
        self.period = QComboBox()
        for title, key in [('今天', 'today'), ('本周', 'week'), ('全部记录', 'all')]:
            self.period.addItem(title, key)
        usage.addWidget(self.period)
        self.totals = QLabel()
        usage.addWidget(self.totals)
        self.usage = table(['通道', '助手', '模型', '提交', '创建', '成功', '失败', '中止', '平均秒数'])
        usage.addWidget(self.usage)
        info = QLabel('仅统计本版本开始登记的子助手请求。耗时含取件等待，离线收取可能增加耗时。'
                      '平台剩余额度、重置时间与逐次扣费未提供。双击查看会话中的失败原因。')
        info.setWordWrap(True)
        usage.addWidget(info)
        self.usage.doubleClicked.connect(self.open_chat)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.filter.textChanged.connect(self.refresh)
        self.period.currentIndexChanged.connect(self.refresh)
        self.tabs.currentChanged.connect(self.refresh)

    def page(self, title):
        panel = QWidget()
        self.tabs.addTab(panel, title)
        return QVBoxLayout(panel)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()
        self.timer.start(1500)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def refresh(self):
        w = self.w
        tab = self.tabs.currentIndex()
        if tab == 0:
            rows = []
            query = self.filter.text().casefold()
            for key, child in w.chats.items():
                name = ('★ ' if child.get('pinned') else '') + child['title']
                row = [channel(child), name, child.get('group', ''), child['model'],
                       EFFORTS[child['effort']], status(w, key, child),
                       '异常' if child.get('failed') else '匹配' if child.get('handle') else '待确认']
                if query in ' '.join(row).casefold():
                    rows.append([key, *row])
            fill(self.pool, rows)
        elif tab == 1:
            keys = [turn.key for turn in w.turns.values() if turn.finished is None]
            rows = []
            for key in dict.fromkeys([*keys, *w.chat_queue]):
                child = w.chats.get(key)
                if child:
                    job = w.chat_queue.get(key)
                    rows.append([key, channel(child), child['title'], status(w, key, child),
                                 len(job.sources) if job else 0])
            fill(self.queue, rows)
        elif tab == 2:
            choices = [(key, channel(c) + ' · ' + c['title']) for key, c in w.chats.items()
                       if c.get('handle') and not c.get('archived')]
            if choices != getattr(self, 'choices', None):
                self.choices = choices
                self.member.clear()
                for key, name in choices:
                    self.member.addItem(name, key)
        else:
            rows = []
            total = done = ok = 0
            for key, model, count, creates, completed, success, seconds, ended in usage_rows(w.h.db, self.period.currentData()):
                child = w.chats.get(key, {})
                rows.append([key, channel(child) if child else '—', child.get('title', '历史助手'), model,
                             count, creates, success, completed - success - ended, ended,
                             seconds if seconds is not None else '—'])
                total += count
                done += completed
                ok += success
            rate = f'{ok / done:.1%}' if done else '—'
            self.totals.setText(f'本地提交 {total} 次    ·    已结束 {done} 次    ·    待核对 {total-done} 次    ·    成功率 {rate}')
            fill(self.usage, rows)

    def open_chat(self):
        view = {0: self.pool, 1: self.queue, 3: self.usage}[self.tabs.currentIndex()]
        key = selected(view)
        if key in self.w.chats:
            self.hide()
            self.w.select(key)

    def cancel(self):
        key = selected(self.queue)
        if key in self.w.chat_queue:
            self.w.select(key)
            self.w.stop_current()
            self.refresh()

    def edit(self):
        key = selected(self.pool)
        child = self.w.chats.get(key)
        if not child:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('编辑子助手')
        form = QFormLayout(dialog)
        title = QLineEdit(child['title'])
        title.setMaxLength(48)
        group = QLineEdit(child.get('group', ''))
        group.setMaxLength(24)
        marker = QLineEdit(child.get('marker', ''))
        marker.setMaxLength(6)
        prompt = QPlainTextEdit(child.get('prompt', ''))
        prompt.setPlaceholderText('每次发送时附在消息开头，计入长度限制')
        pinned = QCheckBox('置顶')
        pinned.setChecked(bool(child.get('pinned')))
        archived = QCheckBox('归档并移出侧栏')
        archived.setChecked(bool(child.get('archived')))
        for name, widget in [('名称', title), ('分组', group), ('图标 / 短标记', marker), ('专属提示词', prompt)]:
            form.addRow(name, widget)
        form.addRow(pinned, archived)
        done = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        done.accepted.connect(dialog.accept)
        done.rejected.connect(dialog.reject)
        form.addRow(done)
        if dialog.exec() != QDialog.Accepted:
            return
        if not title.text().strip() or self.w.chats.get(key) != child or key in self.w.chat_queue:
            QMessageBox.warning(self, '未保存', '请填写名称，并在助手状态稳定且无待发任务时编辑。')
            return
        updated = dict(child, title=title.text().strip(), group=group.text().strip(), marker=marker.text().strip(),
                       pinned=pinned.isChecked(), archived=archived.isChecked(), prompt=prompt.toPlainText().strip())
        lane = child.get('lane', 'A')
        try:
            gen = self.w.states[lane]['generation']
            self.w.store.save(gen, updated)
            self.w.sync_chats(lane, gen)
        except (sqlite3.Error, RuntimeError, OSError):
            QMessageBox.warning(self, '未保存', '请检查本机存储。')
            return
        self.w.render()
        self.refresh()

    def rebuild(self):
        key = selected(self.pool)
        child = self.w.chats.get(key)
        if not child:
            return
        w = self.w
        lane = child.get('lane', 'A')
        if w.child_reference or w.images.get('new') or w.drafts.get('new') or (w.current == 'new' and w.editor.toPlainText()):
            QMessageBox.information(self, '重建助手', '请先处理新会话中的草稿、附件或引用。')
            return
        rows, _ = w.h.page(key, w.states[lane]['generation'])
        history = [side + ' · ' + body[:350] for _, side, body, _ in rows if side in ('我', 'Dot')]
        self.hide()
        w.new()
        w.child_lane.setCurrentIndex(w.child_lane.findData(lane))
        w.model.setCurrentText(child['model'])
        w.level.setCurrentIndex(w.level.findData(child['effort']))
        parts = [child.get('prompt'), '以下为旧会话摘录，仅作背景。请总结当前进度和待办。', *history[-5:]]
        w.editor.setPlainText('\n\n'.join(part for part in parts if part))

    def team_page(self, layout):
        self.mode = QComboBox()
        for text, mode in [('分别回答', 'compare'), ('依次接力', 'relay'), ('逐轮审查', 'review'), ('最后一位汇总', 'summary')]:
            self.mode.addItem(text, mode)
        layout.addWidget(self.mode)
        self.question = QPlainTextEdit()
        self.question.setPlaceholderText('输入共同任务。接力与审查会转发上一份答复，汇总会向最后一位转发全部前置答复。')
        layout.addWidget(self.question)
        row = QHBoxLayout()
        self.member = QComboBox()
        self.role = QLineEdit()
        self.role.setPlaceholderText('分工或额外要求（可选）')
        row.addWidget(self.member)
        row.addWidget(self.role, 1)
        add = QPushButton('加入')
        add.clicked.connect(self.add_member)
        row.addWidget(add)
        layout.addLayout(row)
        self.team = QListWidget()
        layout.addWidget(self.team)
        buttons(layout, [('移除选中', self.remove_member), ('核对并提交', self.launch)])

    def add_member(self):
        key = self.member.currentData()
        if not key or any(self.team.item(i).data(Qt.UserRole)[0] == key for i in range(self.team.count())):
            return
        item = QListWidgetItem(self.member.currentText() + '    ' + self.role.text())
        item.setData(Qt.UserRole, (key, self.role.text()))
        self.team.addItem(item)
        self.role.clear()

    def remove_member(self):
        self.team.takeItem(self.team.currentRow())

    def launch(self):
        w = self.w
        members = []
        for index in range(self.team.count()):
            key, role = self.team.item(index).data(Qt.UserRole)
            child = w.chats.get(key, {})
            lane = child.get('lane', 'A')
            if not child or child.get('archived') or not w.verified(lane):
                QMessageBox.warning(self, '未提交', '成员已变更或连接不可用，请重新选择。')
                return
            members.append((child, w.states[lane]['generation'], role))
        try:
            jobs = team_jobs(members, self.question.toPlainText(), self.mode.currentData())
            names = ' → '.join(channel(c) for c, _, _ in members)
            if QMessageBox.question(self, '确认协作', f'{self.mode.currentText()} · {names}\n'
                                    f'预计 {len(jobs)} 次请求，按所选模式共享任务与答复。确定提交？',
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            for key, job in jobs.items():
                if (not w.verified(job.lane) or w.states[job.lane]['generation'] != job.generation
                        or not job.matches(w.chats.get(key, {})) or key in w.chat_queue or w.drafts.get(key)
                        or w.images.get(key) or (w.current == key and w.editor.toPlainText())):
                    raise ValueError('请核对助手绑定，先处理成员的草稿或待发任务。')
            w.outbox.save(jobs)
        except (ValueError, sqlite3.Error, OSError, RuntimeError) as exc:
            QMessageBox.warning(self, '未提交', str(exc) if isinstance(exc, ValueError) else '请检查本机存储。')
            return
        w.restore_jobs(jobs)
        self.question.clear()
        self.tabs.setCurrentIndex(1)
