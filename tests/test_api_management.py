"""Exercise the embedded API page with a disposable pairing and loopback port."""

import http.client
import os
import secrets
import socket
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QPushButton

from windowbridge.api.management import ApiManagementPage
from windowbridge.api.policy import save_desktop_lanes, saved_desktop_lanes
from windowbridge.history import History
from windowbridge.protect import protect
from windowbridge.workspace import Window


class ApiManagementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        local = self.enterContext(TemporaryDirectory())
        folder = Path(local) / "DotWindow"
        folder.mkdir()
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=local))
        self.enterContext(patch("windowbridge.workspace.profile", return_value=folder))
        self.enterContext(patch("windowbridge.api.desktop.PORT", 0))
        self.tray = self.enterContext(patch("windowbridge.tray.DotWindowTray"))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.session = folder / "native-local-session.dpapi"
        self.token = secrets.token_urlsafe(36)
        self.blob = protect(self.token.encode("ascii"))
        self.session.write_bytes(self.blob)
        history = History(folder / "chats.sqlite3")
        self.addCleanup(history.db.close)
        self.win = Window(history, offline=True)
        self.addCleanup(self.win.close)
        self.addCleanup(self.win.close_native_api)

    def page(self):
        self.win.api_manage_button.click()
        self.assertEqual(self.win.current, "api")
        self.assertTrue(self.win.api_manage_button.isChecked())
        page = self.win.scroll.widget()
        self.assertIsInstance(page, ApiManagementPage)
        return page

    def assert_private(self, page):
        for widget in [*page.findChildren(QLabel), *page.findChildren(QPushButton)]:
            self.assertNotIn(self.token, widget.text() + widget.toolTip() + widget.accessibleName())

    def test_manual_start_uses_paired_session_and_preserves_chat_draft(self):
        w = self.win
        w.set_pool("B")
        w.select("B")
        w.editor.setPlainText("草稿内容")
        page = self.page()
        self.assertTrue(w.foot.isHidden())
        self.assertEqual(w.api_badge.text(), "已关闭")
        self.assertIsNone(w.native_api)
        self.assertFalse(page.toggle.isChecked())
        self.assertFalse(page.pause.isEnabled())
        self.assertFalse(page.queue.isEnabled())

        page.toggle.click()
        self.assertTrue(page.toggle.isChecked(), page.error.text())
        self.assertEqual(w.api_badge.text(), "已开启")
        self.assertEqual((w.lanes, w.api_lanes), ("B", ("A",)))
        self.assertFalse(w.native_api.policy.auto)
        self.assertEqual(self.session.read_bytes(), self.blob)
        host, port = w.native_api.server.server_address
        self.assertEqual(host, "127.0.0.1")
        self.assertGreater(port, 0)
        url = f"http://{host}:{port}/v1"
        self.assertEqual(page.address.text(), url)
        with patch.object(QApplication, "clipboard") as clipboard:
            page.copy.click()
            clipboard.return_value.setText.assert_called_once_with(url)
        self.assert_private(page)
        with patch("windowbridge.api.queue_dialog.QueueDialog.present") as present:
            page.queue.click()
            present.assert_called_once()
            self.addCleanup(w.queue_panel.close)
        for headers, expected in (({}, 401), ({"Authorization": "Bearer " + self.token}, 200)):
            client = http.client.HTTPConnection(host, port, timeout=3)
            try:
                client.request("GET", "/v1/models", headers=headers)
                response = client.getresponse()
                response.read()
                self.assertEqual(response.status, expected)
            finally:
                client.close()

        w.select("B")
        self.assertFalse(w.foot.isHidden())
        self.assertFalse(w.api_manage_button.isChecked())
        self.assertEqual(w.editor.toPlainText(), "草稿内容")
        self.assertTrue(self.page().toggle.isChecked())
        self.tray.assert_called_once_with(w)

    def test_pause_survives_close_port_conflict_and_reopen(self):
        page = self.page()
        page.toggle.click()
        api = self.win.native_api
        address = api.server.server_address
        page.pause.click()
        self.assertTrue(api.paused)
        self.assertTrue(api.enabled)
        self.assertEqual(self.win.api_badge.text(), "已暂停")
        page.toggle.click()
        self.assertFalse(api.enabled)
        self.assertFalse(page.pause.isEnabled())
        self.assertEqual(self.win.api_badge.text(), "已关闭")
        with socket.socket() as other:
            other.bind(address)
            other.listen()
            page.toggle.click()
            self.assertFalse(page.toggle.isChecked())
            self.assertFalse(api.enabled)
            self.assertTrue(page.error.text())
            self.assertFalse(page.error.isHidden())
            self.assertEqual(self.win.api_badge.text(), "已关闭")
            self.warning.assert_not_called()

        page.toggle.click()
        self.assertTrue(page.error.isHidden())
        self.assertIs(self.win.native_api, api)
        self.assertTrue(api.enabled)
        self.assertEqual(api.server.server_address, address)
        self.assertTrue(api.paused)
        self.assertEqual(self.win.api_badge.text(), "已暂停")
        page.pause.click()
        self.assertTrue(api.pending.accepting)
        self.assertEqual(self.win.api_badge.text(), "已开启")

    def test_missing_or_invalid_pairing_is_preserved_and_retry_is_possible(self):
        self.session.unlink()
        page = self.page()
        for blob in (None, protect((self.token + " invalid").encode("ascii"))):
            if blob is not None:
                self.session.write_bytes(blob)
            page.toggle.click()
            self.assertIsNone(self.win.native_api)
            self.assertFalse(page.toggle.isChecked())
            self.assertEqual(self.win.api_badge.text(), "已关闭")
            self.assertTrue(page.error.text())
            self.assertFalse(page.error.isHidden())
            self.assert_private(page)
            self.warning.assert_not_called()
            self.tray.assert_not_called()
            self.assertEqual(self.session.read_bytes() if self.session.exists() else None, blob)
        self.session.write_bytes(self.blob)
        page.toggle.click()
        self.assertTrue(page.toggle.isChecked())
        self.assertTrue(page.error.isHidden())

    def test_default_lanes_apply_on_first_start_and_leave_running_policy_intact(self):
        page = self.page()
        with (
            patch("windowbridge.api.queue_dialog.QInputDialog.getText", side_effect=[("b,c", True), ("D", True)]),
            patch.object(QMessageBox, "information"),
        ):
            page.configure.click()
            self.assertEqual(saved_desktop_lanes(self.win.h.db), ("B", "C"))
            page.toggle.click()
            self.assertEqual(self.win.native_api.policy.lanes, ("B", "C"))
            page.configure.click()
        self.assertEqual(saved_desktop_lanes(self.win.h.db), ("D",))
        page.toggle.click()
        page.toggle.click()
        self.assertEqual(self.win.native_api.policy.lanes, ("B", "C"))
        self.assertEqual(self.win.lanes, "A")

    def test_invalid_saved_lanes_can_be_repaired_before_start(self):
        db = self.win.h.db
        save_desktop_lanes(db, "A")
        with db:
            db.execute("UPDATE api_channel_pool SET lanes=? WHERE id=1", ("A,A",))
        page = self.page()
        page.toggle.click()
        self.assertIsNone(self.win.native_api)
        self.assertFalse(page.toggle.isChecked())
        self.assertIn("设置默认通道", page.error.text())

        with (
            patch("windowbridge.api.queue_dialog.QInputDialog.getText", return_value=("B,C", True)) as edit,
            patch.object(QMessageBox, "information"),
        ):
            page.configure.click()
        self.assertEqual(edit.call_args.kwargs["text"], "")
        self.assertEqual(saved_desktop_lanes(db), ("B", "C"))
        page.toggle.click()
        self.assertTrue(page.toggle.isChecked(), page.error.text())
        self.assertEqual(self.win.native_api.policy.lanes, ("B", "C"))
        self.assertTrue(page.error.isHidden())


if __name__ == "__main__":
    unittest.main()
