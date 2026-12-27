"""Offline checks for the combined local portable release."""

from io import BytesIO
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from scripts import build_native_bundle as bundle


def packed(files):
    stream = BytesIO()
    with ZipFile(stream, "w") as z:
        for path, value in files.items():
            z.writestr(path, value)
    return stream.getvalue()


class BundleTests(unittest.TestCase):
    def test_paths_and_windows_collisions_rejected(self):
        base = {"DotWindow/A.exe": b"a"}
        for name in ("root/test", "DotWindow/../config", "DotWindow/.openai/id", "DotWindow/A.exe ",
                     "DotWindow/a.exe", "DotWindow/x:stream", "DotWindow//tmp"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                bundle.members(packed({**base, name: b"b"}), "DotWindow/")
        # Windows normalizes the separator when writing ZIPs. Preserve a literal
        # backslash in both headers to exercise the actual on-disk name check.
        raw = packed({"DotWindow/x/test": b"b"}).replace(b"x/test", b"x\\test")
        with self.assertRaises(ValueError):
            bundle.members(raw, "DotWindow/")

    def test_equal_bytecode_permutations_allowed_but_other_runtime_changes_fail(self):
        name = "_internal/base_library.zip"
        dll = "_internal/python313.dll"
        original = {name: packed({"one": b"a", "two": b"b"}), dll: b"runtime"}
        shuffled = {name: packed({"two": b"b", "one": b"a"}), dll: b"runtime"}
        self.assertNotEqual(original[name], shuffled[name])
        bundle.verify_runtime(original, shuffled)
        for change in ({dll: b"new"}, {name: packed({"one": b"c", "two": b"b"})},
                       {"_internal/extra.dll": b"a"}):
            with self.assertRaises(ValueError):
                bundle.verify_runtime(original, {**shuffled, **change})

    def test_only_checked_pdf_runtime_and_explicit_launcher_are_added(self):
        wheel = "pypdfium2-test.whl"
        pdf = {wheel: b"synthetic"}
        data = {"windowbridge/api/pdf.py": b"helper"}
        agent = {"pdf-runtime/" + wheel: pdf[wheel], "pdf-runtime/pdf.py": b"helper",
                 "DotWindow-AgentPreview.exe": b"exe", "01-Diagnostics.cmd": b"check",
                 "02-Offline-Smoke.cmd": b"smoke", "build-id.txt": b"version",
                 "other.txt": b"unlisted"}
        with (patch.object(bundle.preview, "PDF_FILES", [wheel]),
              patch.dict(bundle.preview.INPUT_HASHES, {"pdf-runtime": bundle.preview.digest_files(pdf)})):
            files = bundle.additions(agent, data)
            self.assertNotIn("other.txt", files)
            cmd = files["Start-DotWindow-NativeAPI.cmd"]
            self.assertIn(b'"%~dp0DotWindow-AgentPreview.exe" --desktop --full-parity --progressive-parts', cmd)
            self.assertIn(b'--pdf-wheel "%~dp0pdf-runtime\\pypdfium2-test.whl"', cmd)
            self.assertNotIn(b"--lanes", cmd)
            with self.assertRaises(ValueError):
                bundle.additions(agent, {"windowbridge/api/pdf.py": b"changed"})
            agent["pdf-runtime/" + wheel] = b"changed"
            with self.assertRaises(ValueError):
                bundle.additions(agent, data)
