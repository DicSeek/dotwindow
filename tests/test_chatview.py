"""Offline checks for the chat surface and launcher."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QAbstractSlider,
    QApplication,
    QLineEdit,
    QListWidget,
    QPushButton,
)

from windowbridge.chatview import (
    Activity,
    Body,
    Launcher,
    Transcript,
    markdown_cache,
    switcher,
)
from windowbridge.workspace import History, Window


class ChatViewTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.h = History(":memory:")
        self.addCleanup(self.h.db.close)
        self.win = Window(self.h, True)
        self.addCleanup(self.win.close)

    def test_legacy_and_current_feedback(self):
        for role in ("我", "本机反馈"):
            view = Transcript(self.win.agent_widgets)
            view.append("我", "项目如何？")
            view.append("Dot", '{"step":"abc","op":"read","path":"README.md"}')
            view.append(role, "read README.md\n原文")
            view.append("Dot", "**总结**")
            (activity,) = view.findChildren(Activity)
            self.assertIsNone(activity.detail)
            self.assertEqual(
                [b.toPlainText() for b in view.findChildren(Body)],
                ["项目如何？", "总结"],
            )
            activity.toggle.click()
            self.assertIn("原文", activity.detail.toPlainText())
            activity.toggle.click()
            self.assertTrue(activity.detail.isHidden())
            view.close()

    def test_bounded_markdown_cache_preserves_rendering(self):
        cache = markdown_cache()
        for raw in ("## Header\n\n* **bold**", "<b>literal</b>", "|a|b|\n|-|-|\n|c|d|", "正文" * 5000):
            plain = Body(raw, True)
            for _ in range(2):
                cached = Body(raw, True, cache)
                self.assertEqual(plain.document().toMarkdown(), cached.document().toMarkdown())
                cached.close()
            plain.close()
        self.assertEqual(cache.cache_info().hits, 3)
        self.assertEqual(cache.cache_info().currsize, 3)
        for i in range(80):
            cache(str(i))
        self.assertEqual(cache.cache_info().currsize, 64)

    def test_consecutive_operations(self):
        view = Transcript(self.win.agent_widgets)
        for n in range(3):
            view.append("Dot", '{"step":"abc","op":"read","path":"README.md"}')
            view.append(
                "本机反馈", "read README.md\n" + ("未执行" if n == 1 else "原文")
            )
        steps = view.steps
        self.assertIn("3 步", steps.summary.text())
        self.assertIn("1 步异常", steps.summary.text())
        self.assertTrue(all(a.isHidden() for a in steps.items))
        steps.summary.click()
        self.assertFalse(steps.items[0].isHidden())
        view.append("Dot", "完成")
        self.assertIsNone(view.steps)
        view.close()

    def test_history_and_selection(self):
        view = Transcript(self.win.agent_widgets)
        view.setAttribute(Qt.WA_DontShowOnScreen)
        view.show()
        view.append("我", "普通消息\n项目目录摘录\nfile.txt")
        view.append("Dot", '{"op":"read","path":"file.txt"}')
        view.append("Dot", "示例文本")
        self.app.processEvents()
        self.assertEqual(len(view.findChildren(Activity)), 1)
        body = view.findChildren(Body)[-1]
        body.selectAll()
        self.assertEqual(view.selected_text(), "示例文本")
        view.close()

    def settle(self):
        for _ in range(12):
            self.app.processEvents()

    def test_chat_reading_new_messages_do_not_move_reader_and_can_jump_to_end(self):
        w = self.win
        w.setAttribute(Qt.WA_DontShowOnScreen)
        w.show()
        for n in range(82):
            self.h.add("A", "g", str(n), "Dot A", f"reply {n}")
        w.apply_state("A", {"generation": "g", "stage": "idle"})
        w.select("A")
        self.settle()
        bar = w.scroll.verticalScrollBar()
        self.assertTrue(w.latest.isHidden())
        bar.setValue(230)
        self.settle()
        self.assertTrue(w.latest.isVisible())
        for n in range(2):
            self.h.add("A", "g", f"new-{n}", "Dot A", f"new {n}")
            w.render()
            w.render()
        self.settle()
        self.assertEqual(bar.value(), 230)
        self.assertIn("2 条新消息", w.latest.text())
        w.latest.click()
        self.settle()
        self.assertEqual(bar.value(), bar.maximum())
        self.assertTrue(w.latest.isHidden())
        bar.setValue(0)
        self.settle()
        self.assertIn("最新消息", w.latest.text())
        w.new()
        self.settle()
        self.assertTrue(w.latest.isHidden())

    def test_draft_restores_selection_direction_handles_emoji_and_avoids_empty_drafts(self):
        w = self.win
        w.set_pool("AB")
        w.select("A")
        w.editor.setPlainText("早上好 🌱\n第二段内容")
        cursor = w.editor.textCursor()
        cursor.setPosition(10)
        cursor.setPosition(4, QTextCursor.KeepAnchor)
        w.editor.setTextCursor(cursor)
        expected = cursor.selectedText()
        for key in ("A", "B", "new", "A"):
            w.select(key)
        current = w.editor.textCursor()
        self.assertEqual((current.anchor(), current.position()), (10, 4))
        self.assertEqual(current.selectedText(), expected)
        w.editor.clear()
        w.new()
        self.assertNotIn("A", w.drafts)
        self.assertNotIn("B", w.drafts)

    def test_long_header_fits_and_retains_the_full_title_after_resize(self):
        w = self.win
        w.setAttribute(Qt.WA_DontShowOnScreen)
        w.resize(830, 560)
        w.show()
        title = "测试会话" * 12
        w.chats["test"] = {"title": title, "lane": "A", "model": "Dot 默认", "effort": "low"}
        w.select("test")
        self.settle()
        self.assertEqual(w.title.toolTip(), title)
        self.assertEqual(w.title.accessibleName(), title)
        self.assertLessEqual(w.title.fontMetrics().horizontalAdvance(w.title.text()), w.title.width())
        w.resize(1600, 790)
        self.settle()
        self.assertEqual(w.title.text(), title)
        self.assertFalse(w.title.toolTip())

    def test_sidebar_search_does_not_rebuild_home_or_open_a_stale_result(self):
        w = self.win
        w.select("home")
        w.agents.records["demo"] = {"title": "Straße", "folder": "sample"}
        with patch.object(w, "refresh_recent") as refresh:
            w.search.setText("  STRASSE  ")
            self.assertEqual(w.list.count(), 1)
            w.search.setText("non-existing")
            self.assertEqual(w.list.count(), 0)
            self.assertFalse(w.no_results.isHidden())
            w.open_search()
            self.assertEqual(w.current, "home")
            w.search.clear()
            self.assertTrue(w.no_results.isHidden())
            refresh.assert_not_called()

    def test_virtual_chat_revisits_older_and_newer_pages_and_preserves_anchor(self):
        w = self.win
        w.setAttribute(Qt.WA_DontShowOnScreen)
        w.show()
        for n in range(480):
            self.h.add("A", "g", str(n), "Dot A", f"item {n} **bold** " + ("word " * (n % 18)))
        w.apply_state("A", {"generation": "g", "stage": "idle"})
        w.select("A")
        self.settle()
        paper = w.scroll.widget()
        bar = w.scroll.verticalScrollBar()
        while not paper.earlier.isHidden():
            bar.setValue(0)
            self.settle()
            anchor = paper.virtual.pages[0]
            before = anchor.mapTo(w.scroll.viewport(), QPoint()).y()
            paper.earlier.click()
            self.settle()
            self.assertEqual(anchor.mapTo(w.scroll.viewport(), QPoint()).y(), before)
            self.assertLessEqual(len(paper.findChildren(Body)), 160)
        self.assertEqual(len(paper.virtual.pages), 12)
        for i in (6, 3, 11, 1, 7, 0, 11):
            page = paper.virtual.pages[i]
            bar.setValue(page.y() + 40)
            self.settle()
            self.assertIsNotNone(page.content)
            self.assertTrue(page.findChildren(Body)[0].toPlainText().startswith(f"item {i*40} bold"))
            self.assertLessEqual(len(paper.findChildren(Body)), 160)
        w.new()
        self.settle()

    def test_project_live_pages_are_bounded_and_tool_pairs_survive_reload(self):
        view = Transcript(self.win.agent_widgets)
        self.addCleanup(view.close)
        view.setAttribute(Qt.WA_DontShowOnScreen)
        view.resize(660, 480)
        view.show()
        view.open_history(self.h, "project")
        for n in range(322):
            side, text = "Dot", f"plain {n}"
            if n == 39:
                text = '{"step":"123","op":"read","path":"file.txt"}'
            if n == 40:
                side, text = "本机反馈", "read file.txt\noriginal content"
            self.h.add("project", "local", str(n), side, text)
            view.append(side, text, rowid=self.h.latest_id("project", "local"))
            if n % 20 == 0:
                self.settle()
        self.settle()
        self.assertLessEqual(len(view.findChildren(Body)), 160)
        self.assertIsNone(view.virtual.pages[0].content)
        view.verticalScrollBar().setValue(0)
        self.settle()
        self.assertIsNotNone(view.virtual.pages[0].content)
        activity, = view.virtual.pages[0].findChildren(Activity)
        self.assertIn("original content", activity.raw)
        self.assertEqual(len(view.virtual.pages[0].findChildren(Body)), 39)
        view.scroll_latest()
        self.settle()
        self.assertEqual(view.virtual.pages[-1].findChildren(Body)[-1].toPlainText(), "plain 321")

    def test_page_prepend_keeps_anchor_and_append_reuses_widgets(self):
        w = self.win
        w.setAttribute(Qt.WA_DontShowOnScreen)
        w.show()
        for i in range(83):
            self.h.add("A", "g", str(i), "Dot A", f"**{i}**\n" + "wrapped text " * (i % 9 + 1))
        w.apply_state("A", {"generation": "g", "stage": "idle"})
        w.select("A")
        self.settle()
        bar = w.scroll.verticalScrollBar()
        paper = w.scroll.widget()
        self.assertEqual(bar.value(), bar.maximum())
        self.assertEqual(len(paper.findChildren(Body)), 40)
        self.assertEqual((paper.first, paper.last), (44, 83))
        for count in (80, 83):
            bar.setValue(0)
            anchor = paper.stack.itemAt(1).widget().findChildren(Body)[0]
            before = anchor.mapTo(w.scroll.viewport(), QPoint()).y()
            paper.earlier.click()
            self.settle()
            self.assertEqual(len(paper.findChildren(Body)), count)
            self.assertEqual(anchor.mapTo(w.scroll.viewport(), QPoint()).y(), before)
        self.assertTrue(paper.earlier.isHidden())
        bar.setValue(245)
        self.h.add("A", "g", "new", "Dot A", "new response")
        w.render()
        w.render()
        self.settle()
        self.assertIs(w.scroll.widget(), paper)
        self.assertIn(anchor, paper.findChildren(Body))
        self.assertEqual(bar.value(), 245)
        self.assertEqual(len(paper.findChildren(Body)), 84)
        bar.setValue(bar.maximum())
        self.h.add("A", "g", "latest", "Dot A", "latest")
        w.render()
        self.settle()
        self.assertEqual(bar.value(), bar.maximum())
        self.h.add("A", "new-generation", "other", "Dot A", "different generation")
        w.apply_state("A", {"generation": "new-generation", "stage": "idle"})
        self.settle()
        self.assertEqual([b.toPlainText() for b in w.scroll.widget().findChildren(Body)],
                         ["different generation"])

    def test_scroll_to_top_fetches_just_one_page_and_never_bleeds_into_other_chat(self):
        w = self.win
        w.setAttribute(Qt.WA_DontShowOnScreen)
        w.show()
        for i in range(100):
            self.h.add("A", "g", str(i), "Dot A", f"line {i}")
        w.apply_state("A", {"generation": "g", "stage": "idle"})
        w.select("A")
        self.settle()
        bar = w.scroll.verticalScrollBar()
        paper = w.scroll.widget()
        self.assertEqual(paper.first, 61)
        bar.triggerAction(QAbstractSlider.SliderToMinimum)
        self.settle()
        self.assertEqual(paper.first, 21)
        self.assertGreater(bar.value(), 0)
        bar.triggerAction(QAbstractSlider.SliderToMinimum)
        w.new()
        self.settle()
        self.assertEqual(w.current, "new")
        self.assertFalse(w.scroll.widget().findChildren(Body))

    def test_project_history_keeps_feedback_pair_and_live_step_separate(self):
        view = Transcript(self.win.agent_widgets)
        self.addCleanup(view.close)
        self.h.add("agent", "local", "first", "我", "first")
        self.h.add("agent", "local", "op", "Dot", '{"step":"1","op":"read","path":"a"}')
        self.h.add("agent", "local", "result", "本机反馈", "read a\nok")
        for i in range(39):
            self.h.add("agent", "local", str(i), "Dot", str(i))
        view.open_history(self.h, "agent")
        self.assertEqual(view.first, 2)
        self.assertEqual(len(view.findChildren(Body)), 39)
        (activity,) = view.findChildren(Activity)
        self.assertIn("read a\nok", activity.raw)
        view.append("Dot", '{"step":"2","op":"list","path":"b"}')
        pending = view.pending
        view.earlier.click()
        self.assertIs(view.pending, pending)
        view.append("本机反馈", "list b\nnew result")
        self.assertIn("new result", pending[2].raw)
        self.assertEqual(view.first, 1)
        self.assertTrue(view.earlier.isHidden())

    def test_home_and_switch(self):
        w = self.win
        w.set_pool("AB")
        w.setAttribute(Qt.WA_DontShowOnScreen)
        w.agents.records["demo"] = {"title": "样例项目", "folder": "demo"}
        for key in ("home", "new", "home"):
            w.select(key)
            self.app.processEvents()
        with patch.object(w.agents, "open") as opened:
            w.findChild(QPushButton, "recent").click()
            opened.assert_called_once_with("demo")

        def enter():
            dialog = self.app.activeModalWidget()
            dialog.findChild(QLineEdit).setText("窗桥 B")
            dialog.findChild(QListWidget).setCurrentRow(0)
            dialog.accept()

        QTimer.singleShot(0, enter)
        switcher(w, w)
        self.assertEqual(w.current, "B")

    def test_second_launch_activates_existing_window(self):
        with tempfile.TemporaryDirectory() as folder:
            first = Launcher(Path(folder))
            self.assertTrue(first.start())
            try:
                first.attach(self.win)
                with patch("windowbridge.chatview.focus_window") as focus:
                    self.assertFalse(Launcher(Path(folder)).start())
                    for _ in range(8):
                        self.app.processEvents()
                    focus.assert_called_once_with(self.win)
            finally:
                first.server.close()
                first.lock.unlock()
