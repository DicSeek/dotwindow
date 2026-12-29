"""Chat presentation only. Never execute requests while displaying history."""

import json
import math
import sqlite3
from functools import lru_cache

from PySide6.QtCore import QEvent, QLockFile, QObject, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut, QTextDocument, QTextDocumentFragment
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .composer import preview
from .history import PAGE_SIZE

STYLE = """
#main, #paper, QScrollArea {background:#fafbfd}
#composer {background:white;border:1px solid #d6deeb;border-radius:19px}
#composer[active="true"] {border-color:#7ba6ee}
#bubble {background:#e5efff;border-radius:16px}
#author {font-size:14px;font-weight:600;color:#225cb9}
#activity {background:#eff3f9;border-radius:11px}
#activity QPushButton {color:#435974;font-size:13px;padding:9px 12px}
#activity QPushButton:hover {background:#e4ebf6}
#steps {background:#ebf1fa;color:#344f72;font-size:13px;padding:11px 14px;border-radius:11px}
#steps:hover {background:#e1eaf7}
QScrollBar:horizontal {background:#eef2f8;height:8px}
QScrollBar::handle:horizontal {background:#c3cedd;border-radius:4px;min-width:30px}
QScrollBar::add-line:horizontal,QScrollBar::sub-line:horizontal {width:0}
#steps[warning="true"], #activity QPushButton[warning="true"] {color:#b6451c}
#detail {background:white;border-radius:8px;padding:8px}
#danger {color:#b33434;background:#ffeded;border-radius:16px;padding:7px 12px}
#danger:hover {background:#ffdfdf}
#tools {background:#f1f4f9;border-radius:16px;padding:7px 12px}
#tools:hover {background:#e6edf8}
#hint {color:#64748b}
#recent {background:white;border:1px solid #e2e8f0;padding:14px 18px;border-radius:12px}
#recent:hover {background:#edf4ff;border-color:#b8d0f5}
#primary {color:white;background:#2365cf;font-weight:600;border-radius:11px;padding:12px 20px}
#primary:hover {background:#1856b7}
#secondary {color:#215cb4;background:#e6efff;font-weight:600;border-radius:11px;padding:12px 20px}
#secondary:hover {background:#d9e7ff}
#earlier {color:#215cb4;background:#eef3fb;padding:7px 16px;border-radius:12px;text-align:center}
#earlier:hover {background:#dceafe}
#latest {color:#215cb4;background:#e5efff;font-size:13px;font-weight:600;border-radius:10px;padding:4px 12px;text-align:center}
#latest:hover, #latest:focus {background:#dceafe}
QCheckBox {font-size:13px;color:#52627a;spacing:6px}
QPushButton:focus {color:#195abc}
"""

OPS = {
    "read": "读取文件",
    "list": "查看目录",
    "check": "运行检查",
    "create": "新建文件",
    "replace": "修改文件",
}


def operation(text):
    raw = text.strip().removeprefix("```json").removesuffix("```").strip()
    if not raw.startswith("{"):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("step"), str):
        return None
    op = data.get("op")
    if isinstance(op, str) and op in OPS:
        return op, str(data.get("name" if op == "check" else "path", ""))


MARKDOWN = QTextDocument.MarkdownDialectGitHub | QTextDocument.MarkdownNoHTML


def markdown_cache():
    # Window-local, small documents only. Never serialize rendered content.
    return lru_cache(maxsize=64)(lambda text: QTextDocumentFragment.fromMarkdown(text, MARKDOWN))


class Body(QTextBrowser):
    """Selectable text sized to its document. Only the outer view scrolls."""

    def __init__(self, text, markdown=False, cache=None):
        super().__init__()
        self.setOpenLinks(False)
        self.setTextInteractionFlags(
            Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard
        )
        self.setOpenExternalLinks(False)
        self.setAcceptDrops(False)
        self.setStyleSheet(
            "QTextBrowser{background:transparent;border:none;font-size:15px;color:#192a40;selection-background-color:#b9d8ff}"
        )
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.horizontalScrollBar().rangeChanged.connect(
            lambda: self.fit(self.document().size())
        )
        self.document().setDocumentMargin(0)
        self.document().documentLayout().documentSizeChanged.connect(self.fit)
        if markdown and cache is not None and 0 < len(text) <= 8192:
            self.textCursor().insertFragment(cache(text))
        elif markdown:
            self.document().setMarkdown(text, MARKDOWN)
        else:
            self.setPlainText(text)

    def fit(self, size):
        extra = (
            self.horizontalScrollBar().sizeHint().height()
            if self.horizontalScrollBar().maximum()
            else 0
        )
        self.setFixedHeight(
            math.ceil(size.height())
            + 3
            + extra
            + (16 if self.objectName() == "detail" else 0)
        )

    def loadResource(self, kind, url):
        return None

    def wheelEvent(self, event):
        event.ignore()


def message(stack, widgets, side, text, selected=None, *, cache=None):
    _, box, btn, label = widgets
    mine = side.startswith("我")
    line = box(h=True, space=10)
    card = QWidget()
    body = Body(text, side.startswith("Dot"), cache)
    if selected:
        body.selectionChanged.connect(lambda: selected(body))
    if mine:
        line.addStretch()
        card.setObjectName("bubble")
        card.setMinimumWidth(0)
        card.setMaximumWidth(
            min(
                550,
                max(
                    60,
                    max(
                        (
                            body.fontMetrics().horizontalAdvance(s)
                            for s in text.splitlines()
                        ),
                        default=0,
                    )
                    + 36,
                ),
            )
        )
        block = box(card, pad=13)
    else:
        block = box(card, space=5)
        head = box(h=True)
        if side.startswith("Dot"):
            avatar = label("✦")
            avatar.setAlignment(Qt.AlignCenter)
            avatar.setFixedSize(26, 26)
            avatar.setStyleSheet(
                "background:#2365cf;color:white;font-size:18px;border-radius:9px"
            )
            head.addWidget(avatar)
        head.addWidget(label(side, "author" if side.startswith("Dot") else "alert"))
        head.addStretch()

        def copy():
            QApplication.clipboard().setText(text)
            copied.setText("已复制")
            QTimer.singleShot(1500, copied, copied.clear)

        copied = label("")
        head.addWidget(copied)
        head.addWidget(btn("copy", "复制原文", copy))
        block.addLayout(head)
    block.addWidget(body)
    if mine:
        line.setStretch(0, 1)
    line.addWidget(card, 3 if mine else 1)
    stack.addLayout(line)


class LatestMessages(QPushButton):
    """Offer a way back to the tail without interrupting a reader."""

    def __init__(self, scroll, jump):
        super().__init__("↓  最新消息", scroll)
        self.setObjectName("latest")
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("跳至最新消息")
        self.clicked.connect(jump)
        self.bar = scroll.verticalScrollBar()
        # Changing the height of the footer during valueChanged can emit a
        # nested rangeChanged before the paper has stopped following the tail.
        self.bar.valueChanged.connect(self.refresh, Qt.QueuedConnection)
        self.bar.rangeChanged.connect(self.refresh, Qt.QueuedConnection)
        self.reset()

    def reset(self):
        self.count = 0
        self.hide()

    def added(self, count=1):
        self.count += count
        self.refresh()

    def refresh(self):
        if self.bar.maximum() - self.bar.value() <= 24:
            self.reset()
            return
        title = f"{self.count} 条新消息" if self.count else "最新消息"
        self.setText("↓  " + title)
        self.setAccessibleName("跳至最新消息" + (f"，{title}" if self.count else ""))
        self.show()


class EarlierMessages(QPushButton):
    """Prepend a page without moving the lines already being read."""

    def __init__(self, scroll, load):
        super().__init__("加载更早消息")
        self.setObjectName("earlier")
        self.setCursor(Qt.PointingHandCursor)
        self.load = load
        self.bar = scroll.verticalScrollBar()
        self.anchor = None
        self.restoring = False
        self.scheduled = False
        self.bar.rangeChanged.connect(self._restore)
        self.bar.valueChanged.connect(self._moved)
        self.bar.actionTriggered.connect(self._on_scroll)
        self.clicked.connect(self._load)

    def _on_scroll(self):
        # Only a user scroll toward the top can initiate a read. Initial layout,
        # restoring an anchor and switching chats can also set the value to zero.
        if (not self.scheduled and not self.restoring and self.isVisible()
                and self.bar.sliderPosition() == self.bar.minimum() < self.bar.value()):
            self.scheduled = True
            QTimer.singleShot(0, self, self._at_top)

    def _at_top(self):
        if self.scheduled and self.isVisible() and self.bar.value() == self.bar.minimum():
            self._load()
        self.scheduled = False

    def _load(self):
        self.scheduled = False
        try:
            self.load()
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            QMessageBox.warning(self, "读取历史失败", "请检查本地聊天记录和当前用户权限。")

    def pin(self, block):
        self._moved()
        self.anchor = block
        self.offset = block.y() - self.bar.value()
        block.installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj is self.anchor and event.type() == QEvent.Move:
            self._restore()
        return False

    def _restore(self):
        # QTextBrowser can reflow multiple times after the first layout pass.
        # Track the old widget until the user scrolls, independent of timers.
        if self.anchor is not None:
            self.restoring = True
            try:
                self.bar.setValue(self.anchor.y() - self.offset)
            finally:
                self.restoring = False

    def _moved(self):
        if not self.restoring and self.anchor is not None:
            self.anchor.removeEventFilter(self)
            self.anchor = None


class MessagePage(QWidget):
    """Keep a measured placeholder when this page is outside the viewport."""

    def __init__(self, rows, content):
        super().__init__()
        self.first, self.last = rows[0][0], rows[-1][0]
        self.count = len(rows)
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(0, 0, 0, 0)
        self.content = content
        self.column.addWidget(content)

    def unload(self):
        self.setFixedHeight(max(1, self.height()))
        old, self.content = self.content, None
        self.column.removeWidget(old)
        old.hide()
        old.setParent(None)
        old.deleteLater()

    def restore(self, content):
        self.content = content
        self.column.addWidget(content)
        self.setMinimumHeight(0)
        self.setMaximumHeight(16777215)


class VirtualPages(QObject):
    """Only the viewport, its neighbours and the live tail retain rich widgets."""

    def __init__(self, view, scroll, history, route):
        super().__init__(view)
        self.view, self.scroll = view, scroll
        self.history, self.route = history, route
        self.pages = []
        self.bar = scroll.verticalScrollBar()
        self.scheduled = False
        self.bar.valueChanged.connect(self.schedule)
        self.bar.rangeChanged.connect(self.schedule)

    def insert(self, rows, content, *, prepend=False):
        page = MessagePage(rows, content)
        if prepend:
            self.pages.insert(0, page)
            self.view.stack.insertWidget(1, page)
        else:
            self.pages.append(page)
            self.view.stack.addWidget(page)
        self.schedule()
        return page

    def schedule(self, *_):
        if self.scheduled or len(self.pages) <= 3:
            return
        self.scheduled = True
        QTimer.singleShot(0, self, self.refresh)

    def refresh(self):
        self.scheduled = False
        if not self.view.isVisible() or not self.pages:
            return
        top = self.bar.value()
        bottom = top + self.scroll.viewport().height()
        anchor = self.view.earlier.anchor
        visible = [i for i, page in enumerate(self.pages)
                   if page.y() <= bottom and page.y() + page.height() >= top]
        if not visible:
            visible = [len(self.pages) - 1 if self.view.follow else 0]
        keep = set(range(max(0, visible[0] - 1), min(len(self.pages), visible[-1] + 2)))
        keep.add(len(self.pages) - 1)
        for i, page in enumerate(self.pages):
            if i not in keep and page is not anchor and page.content is not None:
                selection = getattr(self.view, "selection", None)
                if selection is not None and page.isAncestorOf(selection):
                    self.view.selection = None
                page.unload()
        for i in sorted(keep):
            page = self.pages[i]
            if page.content is None:
                try:
                    rows = self.history.block(*self.route, page.first, page.last)
                    if len(rows) != page.count:
                        raise ValueError("History page changed")
                    content = self.view.block(rows)
                except (OSError, RuntimeError, ValueError, sqlite3.Error):
                    content = QPushButton("暂时无法读取这页消息，点击重试")
                    content.clicked.connect(lambda _=False, p=page: self.retry(p))
                if i < visible[0] and anchor is None and not self.view.follow:
                    self.view.earlier.pin(self.pages[visible[0]])
                page.restore(content)

    def retry(self, page):
        if page.content is not None:
            page.unload()
        self.schedule()


class ChatPaper(QWidget):
    """Keep a bounded set of rich-text pages laid out for one chat generation."""

    def __init__(self, owner, key, generation, rows, more):
        super().__init__()
        self.setObjectName("paper")
        self.owner = owner
        self.route = key, generation
        self.first = rows[0][0]
        self.last = rows[-1][0]
        self.follow = True
        _, box, _, _ = owner.agent_widgets
        outer = box(self, h=True, space=0)
        column = QWidget()
        column.setMaximumWidth(810)
        outer.addWidget(column, 1)
        self.stack = box(column, pad=22, space=14)
        self.stack.setAlignment(Qt.AlignTop)
        self.earlier = EarlierMessages(owner.scroll, self.load_earlier)
        self.stack.addWidget(self.earlier, 0, Qt.AlignHCenter)
        self.earlier.setVisible(more)
        self.virtual = VirtualPages(self, owner.scroll, owner.h, self.route)
        self.virtual.insert(rows, self.block(rows))
        self.bar = owner.scroll.verticalScrollBar()
        self.bar.valueChanged.connect(self.track)
        self.bar.rangeChanged.connect(self.follow_end)

    def block(self, rows):
        group = QWidget()
        stack = self.owner.agent_widgets[1](group, space=14)
        self.fill(stack, rows)
        return group

    def fill(self, stack, rows):
        for _, side, text, photos in rows:
            if photos:
                tiles = self.owner.agent_widgets[1](h=True)
                tiles.addStretch()
                for data in photos:
                    tiles.addWidget(preview(self.owner, data))
                stack.addLayout(tiles)
            message(stack, self.owner.agent_widgets, side, text, cache=self.owner.markdown)

    def load_earlier(self):
        rows, more = self.owner.h.page(*self.route, before=self.first)
        if rows:
            self.follow = False
            self.earlier.pin(self.stack.itemAt(1).widget())
            self.virtual.insert(rows, self.block(rows), prepend=True)
            self.first = rows[0][0]
        self.earlier.setVisible(more)

    def append_new(self):
        while True:
            rows, more = self.owner.h.page(*self.route, after=self.last)
            if rows:
                page = self.virtual.pages[-1]
                if page.count + len(rows) <= PAGE_SIZE:
                    # Append to the current block instead of allocating a page
                    # per live message. Never rebuild existing selectable text.
                    self.fill(page.content.layout(), rows)
                    page.count += len(rows)
                    page.last = rows[-1][0]
                else:
                    self.virtual.insert(rows, self.block(rows))
                self.last = rows[-1][0]
                if not self.follow:
                    self.owner.latest.added(len(rows))
            if not more:
                break

    def track(self, value):
        self.follow = value >= self.bar.maximum() - 24

    def follow_end(self, low, high):
        if self.follow:
            self.bar.setValue(high)


class Activity(QWidget):
    def __init__(self, title, text, widgets, selected):
        super().__init__()
        _, box, _, _ = widgets
        self.setAttribute(Qt.WA_StyledBackground)
        self.setObjectName("activity")
        self.layout_box = box(self, space=0)
        self.toggle = QPushButton()
        self.toggle.setCursor(Qt.PointingHandCursor)
        self.toggle.setCheckable(True)
        self.toggle.toggled.connect(self.expand)
        self.layout_box.addWidget(self.toggle)
        self.raw = text
        self.title = title
        self.detail = None
        self.selected = selected
        self.expand(False)

    def expand(self, show):
        if show and self.isVisible():
            view = self.parentWidget()
            while view and not isinstance(view, Transcript):
                view = view.parentWidget()
            if view:
                view.follow = False
        if show and self.detail is None:
            self.detail = Body(self.raw)
            self.detail.setObjectName("detail")
            self.detail.fit(self.detail.document().size())
            self.detail.selectionChanged.connect(lambda: self.selected(self.detail))
            self.layout_box.addWidget(self.detail)
        if self.detail is not None:
            self.detail.setVisible(show)
        title = self.toggle.fontMetrics().elidedText(self.title, Qt.ElideMiddle, 525)
        self.toggle.setText(("▾   " if show else "▸   ") + title.replace("&", "&&"))
        self.toggle.setToolTip("收起原文" if show else "查看原文")

    def result(self, text):
        self.raw += "\n\n本机反馈\n" + text
        first = text.split("\n", 1)[0]
        failed = text.partition("\n")[2].startswith("未执行") or first.startswith(
            "本机未安装"
        )
        if first.startswith("检查退出码"):
            failed = first != "检查退出码 0"
            self.title += "   ·   " + first
        else:
            self.title += "   ·   " + ("未执行" if failed else "已有反馈")
        if failed:
            self.toggle.setProperty("warning", True)
            self.toggle.style().polish(self.toggle)
        if self.detail:
            self.detail.setPlainText(self.raw)
        self.expand(self.toggle.isChecked())


class Steps(QWidget):
    """Consecutive tool calls stay together, with raw details built on demand."""

    def __init__(self, view):
        super().__init__()
        self.view = view
        self.items = []
        self.column = view.widgets[1](self, space=5)
        self.summary = QPushButton()
        self.summary.setObjectName("steps")
        self.summary.setCursor(Qt.PointingHandCursor)
        self.summary.setCheckable(True)
        self.summary.toggled.connect(self.expand)
        self.column.addWidget(self.summary)

    def add(self, activity):
        self.items.append(activity)
        self.column.addWidget(activity)
        if activity is not self.items[0] and any(
            a.toggle.isChecked() for a in self.items
        ):
            self.summary.setChecked(True)
        self.refresh()

    def expand(self, opened):
        if opened:
            self.view.follow = False
        self.refresh()

    def refresh(self):
        count = len(self.items)
        self.summary.setVisible(count > 1)
        opened = self.summary.isChecked()
        for item in self.items:
            item.setVisible(count == 1 or opened)
        if count < 2:
            return
        failed = sum(bool(a.toggle.property("warning")) for a in self.items)
        label = f"项目操作   {count} 步"
        if failed:
            label += f"   ·   {failed} 步异常"
            self.summary.setProperty("warning", True)
            self.summary.style().polish(self.summary)
        if not opened:
            label += "    /    " + self.items[-1].title
        title = self.summary.fontMetrics().elidedText(label, Qt.ElideRight, 550)
        self.summary.setText(("▾   " if opened else "▸   ") + title.replace("&", "&&"))


class Transcript(QScrollArea):
    def __init__(self, widgets):
        super().__init__()
        self.widgets = widgets
        self.markdown = markdown_cache()
        _, box, _, label = widgets
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        paper = QWidget()
        paper.setObjectName("paper")
        outer = box(paper, h=True)
        column = QWidget()
        column.setMaximumWidth(850)
        outer.addWidget(column)
        self.stack = box(column, pad=8, space=12)
        self.stack.setAlignment(Qt.AlignTop)
        self.earlier = EarlierMessages(self, self.load_earlier)
        self.earlier.hide()
        self.stack.addWidget(self.earlier, 0, Qt.AlignHCenter)
        self.empty = label("想让 Dot 做什么？\n\n输入任务，或粘贴一张截图", "title")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setMinimumHeight(180)
        self.stack.addWidget(self.empty)
        self.setWidget(paper)
        self.pending = None
        self.steps = None
        self.selection = None
        self.follow = True
        bar = self.verticalScrollBar()
        bar.valueChanged.connect(self.track)
        bar.rangeChanged.connect(self.follow_end)
        self.latest = LatestMessages(self, self.scroll_latest)

    def open_history(self, history, key):
        self.history, self.key = history, key
        self.virtual = VirtualPages(self, self, history, (key, "local"))
        self.first = None
        self.load_earlier()

    def load_earlier(self):
        rows, more = self.history.page(self.key, "local", before=self.first)
        if not rows:
            self.earlier.hide()
            return
        older = self.first is not None
        # Keep a tool request together with its local feedback across a page
        # boundary. Never feed earlier rows into the live turn's pending step.
        if more and rows[0][1] in ("我", "本机反馈"):
            preceding, remaining = self.history.preceding_reply(self.key, "local", rows[0][0])
            if preceding and operation(preceding[2]):
                rows.insert(0, preceding)
                more = remaining
        if older:
            self.follow = False
            self.earlier.pin(self.stack.itemAt(1).widget())
        group = self.block(rows, live=not older)
        self.first = rows[0][0]
        self.virtual.insert(rows, group, prepend=older)
        self.earlier.setVisible(more)

    def block(self, rows, *, live=False):
        column = self.stack
        pending, steps = self.pending, self.steps
        group = QWidget()
        self.stack = self.widgets[1](group, space=12)
        self.pending = self.steps = None
        try:
            for _, side, text, _ in rows:
                self.append(side, text, history=True)
        finally:
            self.stack = column
            if not live:
                self.pending, self.steps = pending, steps
        return group

    def scroll_latest(self):
        self.follow = True
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    def track(self, value):
        self.follow = value >= self.verticalScrollBar().maximum() - 24

    def follow_end(self, low, high):
        if self.follow:
            self.verticalScrollBar().setValue(high)

    def remember(self, body):
        if body.textCursor().hasSelection():
            if self.selection and self.selection is not body:
                old = self.selection
                cursor = old.textCursor()
                cursor.clearSelection()
                old.setTextCursor(cursor)
            self.selection = body

    def selected_text(self):
        if self.selection and self.selection.isVisible():
            return self.selection.textCursor().selectedText().replace("\u2029", "\n")
        return ""

    def append(self, side, text, *, history=False, rowid=None):
        if not history and side == "我" and not self.pending:
            self.scroll_latest()
        if not history and rowid is not None and hasattr(self, "virtual"):
            pages = self.virtual.pages
            if pages and rowid <= pages[-1].last:
                return
            if not self.follow:
                self.latest.added()
            if not pages or pages[-1].count >= PAGE_SIZE and not self.pending:
                rows = [(rowid, side, text, [])]
                self.virtual.insert(rows, self.block(rows, live=True))
                if self.first is None:
                    self.first = rowid
            else:
                tail = pages[-1]
                column, self.stack = self.stack, tail.content.layout()
                try:
                    self.append(side, text, history=True)
                finally:
                    self.stack = column
                tail.last = rowid
                tail.count += 1
            return
        self.empty.hide()
        previous, self.pending = self.pending, None
        if previous and side in ("我", "本机反馈"):
            op, target, activity = previous
            # Older clients saved local feedback under the user role.
            if (
                side == "本机反馈"
                or text.startswith(f"{op} {target}\n")
                or (op == "check" and text.startswith(("检查退出码 ", "本机未安装 ")))
            ):
                activity.result(text)
                self.steps.refresh()
                return
        action = operation(text) if side == "Dot" else None
        if action:
            op, target = action
            title = OPS[op] + "   " + target.replace("\n", " ")[:46]
            activity = Activity(title, text, self.widgets, self.remember)
            if self.steps is None:
                self.steps = Steps(self)
                self.stack.addWidget(self.steps)
            self.steps.add(activity)
            self.pending = op, target, activity
            return
        self.steps = None
        if side == "本机反馈":
            self.stack.addWidget(Activity(side, text, self.widgets, self.remember))
        else:
            body, sep, info = (
                text.partition("\n项目目录摘录\n") if side == "我" else (text, "", "")
            )
            message(self.stack, self.widgets, side, body, self.remember, cache=self.markdown)
            if sep:
                self.stack.addWidget(
                    Activity("附带项目摘要", info, self.widgets, self.remember)
                )


def focus_window(win):
    if win.isMinimized():
        win.setWindowState(win.windowState() & ~Qt.WindowMinimized)
    win.show()
    win.raise_()
    win.activateWindow()


def switcher(owner, parent):
    dialog = QDialog(parent)
    dialog.setWindowTitle("切换会话")
    dialog.resize(520, 400)
    layout = QVBoxLayout(dialog)
    search = QLineEdit()
    search.setPlaceholderText("输入项目、路径或会话名，按 Enter 打开")
    layout.addWidget(search)
    rows = QListWidget()
    rows.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    layout.addWidget(rows)

    def fill():
        rows.clear()
        query = search.text().strip().casefold()

        def add(key, title, detail=""):
            if query in (title + " " + detail).casefold():
                item = QListWidgetItem(title)
                item.setData(Qt.UserRole, key)
                item.setToolTip(detail or title)
                rows.addItem(item)

        for key in dict.fromkeys([*owner.agents.windows, *owner.agents.records]):
            win = owner.agents.windows.get(key)
            data = win.data if win else owner.agents.records[key]
            add(
                key, ("已打开   " if win else "项目   ") + data["title"], data["folder"]
            )
        for key, data in owner.chats.items():
            if query or not data.get("archived"):
                add(key, data.get("channel", "聊天") + "   " + data["title"])
        add("home", "Agent 工作台")
        add("new", "新建 Dot 子助手", "新建 Dot 聊天")
        for key in getattr(owner, "lanes", "AB"):
            add(key, owner.name(key))
        rows.setCurrentRow(0)

    fill()
    search.textChanged.connect(fill)
    search.returnPressed.connect(dialog.accept)
    rows.itemClicked.connect(dialog.accept)
    rows.itemActivated.connect(dialog.accept)
    for key, step in (("Down", 1), ("Up", -1)):
        QShortcut(
            QKeySequence(key),
            dialog,
            activated=lambda d=step: rows.setCurrentRow(
                max(0, min(rows.count() - 1, rows.currentRow() + d))
            ),
        )
    if dialog.exec() and rows.currentItem():
        key = rows.currentItem().data(Qt.UserRole)
        if key in owner.agents.windows or key in owner.agents.records:
            owner.unread.discard(key)
            owner.agents.open(key)
            owner.sidebar()
        elif key in owner.chats or key in (
            "home",
            "new",
            *getattr(owner, "lanes", "AB"),
        ):
            owner.select(key)
            focus_window(owner)
    dialog.deleteLater()


class Launcher:
    """One client per local profile. Repeat launches only request focus."""

    def __init__(self, path):
        import hashlib

        path.mkdir(parents=True, exist_ok=True)
        self.name = (
            "DotWindow-"
            + hashlib.sha256(str(path).casefold().encode()).hexdigest()[:20]
        )
        self.lock = QLockFile(str(path / "workspace.lock"))
        self.lock.setStaleLockTime(0)
        self.server = QLocalServer()
        self.server.setSocketOptions(QLocalServer.UserAccessOption)

    def start(self):
        if not self.lock.tryLock(0):
            socket = QLocalSocket()
            socket.connectToServer(self.name)
            if not socket.waitForConnected(1000):
                raise OSError("未能唤起窗桥，请检查是否正在启动，或数据目录是否可写。")
            socket.disconnectFromServer()
            return False
        if not self.server.listen(self.name):
            raise OSError(self.server.errorString())
        return True

    def attach(self, window):
        def activate():
            while self.server.hasPendingConnections():
                self.server.nextPendingConnection().deleteLater()
            focus_window(QApplication.activeModalWidget() or window)

        self.server.newConnection.connect(activate)
        if self.server.hasPendingConnections():
            activate()
