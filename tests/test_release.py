"""Offline source reproducibility, also runnable in a clean public source ZIP."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import release


class ReleaseTests(unittest.TestCase):
    def test_windows_build_refuses_private_configuration_or_local_state(self):
        from scripts import build_windows

        with tempfile.TemporaryDirectory() as temp:
            # Match the builder when Windows supplies an 8.3 alias for TEMP.
            root = Path(temp).resolve()
            for i, name in enumerate(("site/.openai/hosting.json", "site/hosting.json", "pairing.dpapi",
                                      "local.sqlite3", "local.log", ".env", "private.pem", "cert.p12",
                                      "settings/credentials.json", "AUTH.json", "chats.sqlite3-wal",
                                      "api.db-shm", "site.dpapi.old", "token.env", "user.PFX")):
                with self.subTest(name=name):
                    app = root / str(i) / "DotWindow"
                    build_windows.store(app, name, b"fixture")
                    with self.assertRaisesRegex(ValueError, "Unexpected build member"):
                        build_windows.pack(app, app.parent / "sample.zip")

    def test_both_builds_reject_site_addresses_and_binding_ids_without_echoing_values(self):
        host = "sample-tenant.example" + ".CHATGPT.SITE"
        generation = "-".join("a" * width for width in (8, 4, 4, 4, 12))
        for path, value in (("docs/history.md", host), ("scripts/probe.py", host),
                            ("tests/test_config.py", host), ("README.md", generation),
                            ("docs/history.md", "appgdep_" + "A" * 20)):
            with self.subTest(path=path), self.assertRaises(ValueError) as error:
                release.source_bytes(path, value.encode())
            self.assertIn(path, str(error.exception))
            self.assertNotIn(value, str(error.exception))
        placeholder = "https://….chatgpt.site".encode()
        self.assertEqual(release.source_bytes("README.md", placeholder), placeholder)

    def test_portable_launcher_and_worker_check_are_in_public_sources(self):
        _, files = release.collect()
        for entry in ("desktop.py", "scripts/build_windows.py", "windowbridge/worker_check.py"):
            self.assertIn(entry, files)
        self.assertNotIn("site/.openai/hosting.json", files)
        self.assertEqual(json.loads(files["site/hosting.example.json"])["project_id"], "REPLACE_WITH_YOUR_SITE_ID")

    def test_offline_api_start_keeps_separate_chat_draft(self):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "scripts.native_start_offline"],
            cwd=release.ROOT, capture_output=True, timeout=30, encoding="utf-8", check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        entry = json.loads(result.stdout)
        self.assertEqual(entry["routes"], {"/v1/responses": 200, "/v1/chat/completions": 200})
        self.assertEqual((entry["synthetic_send"], entry["synthetic_ack"], entry["real_Dot_requests"]), (2, 2, 0))

    def test_normalize_text_for_git_and_windows_without_touching_binary_samples(self):
        for text in (b"first\nsecond\n", b"first\r\nsecond\r\n", b"first\r\nsecond\n"):
            self.assertEqual(release.source_bytes("sample.py", text), b"first\nsecond\n")
            self.assertEqual(release.source_bytes("entry.cmd", text), b"first\r\nsecond\r\n")
        for suffix in (".gz", ".png"):
            raw = b"\xff\r\n\x00\n\xe1"
            self.assertEqual(release.source_bytes("sample" + suffix, raw), raw)

    def test_all_runtime_modules_are_released_once(self):
        _, files = release.collect()
        self.assertEqual(len(files), len(release.PUBLIC))
        modules = {
            (p.relative_to(release.ROOT)).as_posix() for p in (release.ROOT / "windowbridge").rglob("*.py")
        }
        self.assertEqual(modules, {n for n in files if n.startswith("windowbridge/") and n.endswith(".py")})

    def test_shared_inputs_are_identical_and_missing_preview_files_fail_closed(self):
        # The public archive intentionally does not ship preview-only inputs.
        _, public = release.collect()
        if not (release.ROOT / "scripts" / "build_codex_parity.py").exists():
            self.assertNotIn("scripts/build_codex_parity.py", public)
            return
        from scripts import build_codex_parity as preview

        files = preview.sources()
        self.assertEqual(public, {n: files[n] for n in public})
        self.assertFalse(set(public).intersection(preview.EXTRA))
        self.assertEqual(len(files), len(public) + len(preview.EXTRA))
        with (
            patch.object(preview, "EXTRA", [*preview.EXTRA, "missing-preview-input.md"]),
            self.assertRaisesRegex(ValueError, "missing-preview-input"),
        ):
            preview.sources()
