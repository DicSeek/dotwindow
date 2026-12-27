import hashlib
import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from windowbridge import __version__, config


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.local = Path(tmp) / "首次 使用"
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.local)))

    def test_packaged_and_desktop_share_config_history_and_lock_path(self):
        direct = config.profile()
        cached = self.local / "Packages/OpenAI.Codex_2p2nqsd0c76g0/LocalCache/Local/DotWindow"
        direct.mkdir(parents=True)
        (direct / "chats.sqlite3").touch()
        cached.mkdir(parents=True)
        stored = cached / "site.dpapi"
        stored.touch()
        self.assertEqual(config.profile(), cached)
        self.assertEqual(config.settings(), stored)
        with self.assertRaises(FileExistsError):
            config.install("other.chatgpt.site", "example")
        native = direct / "site.dpapi"
        native.hardlink_to(stored)
        self.assertEqual(config.profile(), cached)
        native.unlink()
        native.touch()
        self.assertEqual(config.profile(), direct)

    def test_private_worker_check_is_explicit_capabilities_only_and_redacts_errors(self):
        from windowbridge.worker_check import check_worker

        success = {
            "workerVersion": __version__, "apiTextVersion": 1, "replyPartsVersion": 1,
            "replyBatchVersion": 1, "maxBatchParts": 8, "maxBatchBytes": 32768, "cancelVersion": 1,
        }
        with patch("windowbridge.worker_check.request", return_value=success) as call:
            self.assertTrue(check_worker()[0])
            call.assert_called_once_with("A", "capabilities")
            call.return_value = dict(success, workerVersion="1.3.2")
            self.assertEqual(check_worker(), (True, "站点版本 1.3.2 兼容，支持批量读取回复。"))
            for reply in ({"error": "binding_changed"}, dict(success, replyBatchVersion=True),
                          dict(success, workerVersion="private canary"), None):
                call.return_value = reply
                matched, message = check_worker()
                self.assertFalse(matched)
                self.assertNotIn("private canary", message)
            for err in (ConnectionError(403), FileNotFoundError(), RuntimeError("private canary")):
                call.side_effect = err
                matched, message = check_worker()
                self.assertFalse(matched)
                self.assertNotIn("private canary", message)
            for status in (401, 403, 503):
                call.side_effect = ConnectionError(status, "private canary")
                matched, message = check_worker()
                self.assertFalse(matched)
                self.assertIn(f"HTTP {status}", message)
                self.assertNotIn("private canary", message)

    def test_packaged_wizard_review_save_reopen_and_manual_check(self):
        from desktop import Pairing, QApplication, QLineEdit, QMessageBox

        app = QApplication.instance() or QApplication([])
        first = Pairing(self.local)
        self.addCleanup(first.close)
        self.assertTrue(first.check.isHidden())
        self.assertEqual(first.token.echoMode(), QLineEdit.Password)
        first.host.setText("https://example.chatgpt.site/")
        first.token.setText("fixture-credential")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            first.submit()
        self.assertFalse(config.settings().exists())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            first.submit()
        stored = config.settings().read_bytes()
        self.assertFalse(first.token.text())
        self.assertTrue(first.token.isHidden())
        self.assertTrue(first.digest.isReadOnly())
        self.assertTrue(first.check.isEnabled())
        self.assertEqual(first.digest.text(), hashlib.sha256(config.load_site()[2].encode()).hexdigest())
        with patch("desktop.check_worker", return_value=(True, "fixture OK")) as remote:
            again = Pairing(self.local)
            self.addCleanup(again.close)
            app.processEvents()
            self.assertEqual(again.digest.text(), first.digest.text())
            self.assertNotIn("fixture-credential", again.description.text())
            remote.assert_not_called()
            again.check_site()
            again.check_site()
            again.check_result.result(timeout=2)
            again.finish_check()
            remote.assert_called_once_with()
            self.assertEqual(again.status.text(), "fixture OK")
            self.assertTrue(again.check.isEnabled())
        self.assertEqual(config.settings().read_bytes(), stored)

    def test_unreadable_pairing_is_preserved_and_cannot_be_overwritten_by_the_wizard(self):
        from desktop import Pairing, QApplication

        app = QApplication.instance() or QApplication([])
        config.profile().mkdir(parents=True)
        config.settings().write_bytes(b"unreadable fixture")
        dialog = Pairing(self.local)
        self.addCleanup(dialog.close)
        app.processEvents()
        self.assertTrue(dialog.save.isHidden())
        self.assertTrue(dialog.check.isHidden())
        self.assertTrue(dialog.digest.isHidden())
        self.assertEqual(config.settings().read_bytes(), b"unreadable fixture")

    def test_normalize_origin(self):
        self.assertEqual(
            config.site_host("https://DEMO.test.chatgpt.site/"),
            "demo.test.chatgpt.site",
        )
        for site in (
            "",
            "chatgpt.site",
            "https://a.chatgpt.site.evil",
            "http://a.chatgpt.site",
            "user@a.chatgpt.site",
            "a.chatgpt.site?x",
            "a.chatgpt.site:8080",
            "a.chatgpt.site/mcp",
            "a..chatgpt.site",
            "a- .chatgpt.site",
        ):
            with self.subTest(site=site), self.assertRaises(ValueError):
                config.site_host(site)

    def test_dpapi_round_trip_and_no_overwrite(self):
        digest = config.install("sample.chatgpt.site", "example-private-value")
        data = config.settings().read_bytes()
        host, token, key = config.load_site()
        self.assertEqual(
            (host, token), ("sample.chatgpt.site", "example-private-value")
        )
        self.assertEqual(digest, hashlib.sha256(key.encode()).hexdigest())
        for value in (host, token, key):
            self.assertNotIn(value.encode(), data)
        with self.assertRaises(FileExistsError):
            config.install("other.chatgpt.site", "example")
        self.assertEqual(config.settings().read_bytes(), data)

    def test_no_credentials_echoed_on_setup_or_repeat(self):
        out = io.StringIO()
        with (
            patch("builtins.input", return_value="fixture.chatgpt.site"),
            patch("getpass.getpass", return_value="example-private-value") as prompt,
            redirect_stdout(out),
        ):
            config.main()
            config.main()
        prompt.assert_called_once()
        _, token, key = config.load_site()
        self.assertNotIn(token, out.getvalue())
        self.assertNotIn(key, out.getvalue())
        self.assertEqual(out.getvalue().count("WINDOW_HASH="), 2)

    def test_invalid_token_writes_nothing(self):
        for token in ("", "two words", "one\r\ntwo", "x\0"):
            with self.assertRaises(ValueError):
                config.install("fixture.chatgpt.site", token)
        self.assertFalse(self.local.exists())

    def test_unconfigured_does_not_contact_a_default_site(self):
        from windowbridge.conversations import Channel

        with patch("http.client.HTTPSConnection") as transport:
            with self.assertRaises(FileNotFoundError):
                Channel("A").call("status", {})
            transport.assert_not_called()

    def test_launcher_offline_without_profile(self):
        root = Path(__file__).resolve().parents[1]
        for flag in ("--self-test", "--version"):
            run = subprocess.run(
                ["cmd.exe", "/d", "/c", "DotWindow.cmd", flag],
                cwd=root,
                capture_output=True,
                check=True,
                timeout=30,
            )
            self.assertIn(__version__.encode(), run.stdout)
        self.assertFalse(config.profile().exists())
