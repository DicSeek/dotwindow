import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QMimeData, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDropEvent, QImage, QPixmap
from PySide6.QtWidgets import QDialog, QFileDialog, QLabel

from windowbridge.workspace import History, QApplication, QMessageBox, Window


class Images(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.h = History(":memory:")
        self.addCleanup(self.h.db.close)
        self.w = Window(self.h, True)
        self.addCleanup(self.w.close)
        self.w.set_pool("AB")
        for lane in "AB":
            self.w.apply_state(
                lane,
                {
                    "generation": "test",
                    "stage": "idle",
                    "sessionBound": True,
                    "passes": 2,
                    "expires": time.time() * 1000 + 100000,
                    "imageVersion": 1,
                },
            )
        self.photo = QImage(250, 122, QImage.Format_RGB32)
        self.photo.fill(QColor("red"))
        self.mime = QMimeData()
        self.mime.setImageData(self.photo)
        self.w.editor.insertFromMimeData(self.mime)
        self.task = self.enterContext(patch.object(self.w, "task"))
        self.ask = self.enterContext(
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes)
        )
        self.warn = self.enterContext(patch.object(QMessageBox, "warning"))

    def test_paste_switch_remove(self):
        w = self.w
        self.assertTrue(w.go.isEnabled())
        w.select("B")
        self.assertFalse(w.go.isEnabled())
        w.new()
        self.assertTrue(w.go.isEnabled())
        w.remove_image(0)
        self.assertFalse(w.go.isEnabled())

    def test_thumbnail_cache_avoids_redecoding_unchanged_draft(self):
        w = self.w
        self.assertEqual(len(w.thumbnails), 1)
        with patch("windowbridge.composer.thumbnail") as decode:
            w.refresh_images()
            w.select("A")
            w.new()
            decode.assert_not_called()
        self.assertEqual(len(next(iter(w.thumbnails))), 32)

    def test_clipboard_pixmap_preview(self):
        mime = QMimeData()
        mime.setImageData(QPixmap.fromImage(self.photo))
        self.w.editor.insertFromMimeData(mime)
        self.assertEqual(len(self.w.images["new"]), 2)
        seen = []

        def check_preview():
            preview = self.app.activeModalWidget()
            if isinstance(preview, QDialog):
                try:
                    seen.append(preview.findChild(QLabel).pixmap().size())
                finally:
                    preview.reject()

        QTimer.singleShot(10, check_preview)
        self.w.tiles.itemAt(1).widget().click()
        self.assertEqual(seen, [self.photo.size()])
        self.task.assert_not_called()

    def test_file_picker_and_drop(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "合成 截图.png"
            source = QImage(2048, 1024, QImage.Format_ARGB32)
            source.fill(Qt.transparent)
            source.setText("Comment", "metadata-marker")
            self.assertTrue(source.save(str(path), "PNG"))
            with patch.object(
                QFileDialog, "getOpenFileNames", return_value=([str(path)], "")
            ):
                self.w.photo.click()
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(path))])
            event = QDropEvent(
                QPointF(10, 10), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier
            )
            self.w.dropEvent(event)
            self.assertTrue(event.isAccepted())
            photos = self.w.images["new"]
            self.assertEqual(len(photos), 3)
            self.assertEqual(photos[1], photos[2])
            raw = base64.b64decode(photos[1])
            self.assertLessEqual(len(raw), 180000)
            self.assertNotIn(b"metadata-marker", raw)
            resized = QImage.fromData(raw)
            self.assertEqual((resized.width(), resized.height()), (1600, 800))
            self.assertEqual(resized.pixelColor(0, 0), QColor("white"))
            self.task.assert_not_called()

    def test_selected_menu_and_disabled_model(self):
        w = self.w
        menu = w.model.choice_menu()
        self.assertEqual(
            [a.text() for a in menu.actions() if not a.icon().isNull()],
            [w.model.currentText()],
        )
        self.assertFalse(menu.actions()[-1].isEnabled())
        w.model.setCurrentText("gpt-5.5")
        menu = w.level.choice_menu()
        self.assertEqual(
            [a.data() for a in menu.actions() if a.isEnabled()], list(range(4))
        )
        self.assertEqual(
            [a.text() for a in menu.actions() if not a.icon().isNull()], ["中 · medium"]
        )

    def test_cancel_and_legacy(self):
        self.ask.return_value = QMessageBox.No
        self.w.send()
        self.w.states["A"].pop("imageVersion")
        self.w.send()
        self.warn.assert_called_once()
        self.task.assert_not_called()
        self.assertEqual(len(self.w.images["new"]), 1)

    def test_limit_and_rollback(self):
        self.w.add_images([self.photo] * 3)
        self.warn.assert_called_once()
        self.w.editor.setPlainText("字" * 3900)
        self.w.send()
        self.task.assert_not_called()
        self.assertEqual(
            self.h.db.execute("SELECT COUNT(*) FROM photos").fetchone()[0], 0
        )

    def test_send_and_relay_receipt(self):
        w = self.w
        data = w.images["new"][0]
        w.send()
        self.assertTrue(data.startswith("/9j/"))
        with patch("windowbridge.workspace.request") as req:
            self.task.call_args.args[2]()
            kwargs = req.call_args.kwargs
            self.assertEqual(kwargs["images"], [data])
            self.assertIn("image_mode", kwargs["text"])
        self.assertNotIn(
            data.encode(), self.h.db.execute("SELECT data FROM photos").fetchone()[0]
        )
        self.assertEqual(next(iter(w.chat_rows(w.current, "test")))[2], [data])
        c = w.chats[w.current]
        mid = kwargs["mid"]
        answer = {
            "mid": mid,
            "ok": True,
            "alias": w.current,
            "model": c["model"],
            "reasoning_effort": c["effort"],
            "handle": "sample",
            "reply": "red",
            "image_mode": "description",
        }
        w.store.finish("test", mid, json.dumps(answer))
        self.assertIn("主对话识图转述", list(self.h.items(w.current, "test"))[-1][1])

    def test_direct_b(self):
        w = self.w
        w.select("B")
        w.add_images([self.photo] * 3)
        w.send()
        with patch("windowbridge.workspace.request") as req:
            self.task.call_args.args[2]()
            self.assertEqual(req.call_args.args, ("B", "send"))
            self.assertEqual(len(req.call_args.kwargs["images"]), 3)
