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
