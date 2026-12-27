"""Parity tests for WebP/GIF images, Files expires_after & Chat file_id, inline PDF, and resources."""

from __future__ import annotations

import base64
import io
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QColor, QImage

from windowbridge.api.files import FileError, Files
from windowbridge.api.history_summary import SummaryError
from windowbridge.api.pdf import PdfError, resolve_pdf_input
from windowbridge.api.resources import NativeResources, ResourceError, compact_local
from windowbridge.responses_images import extract_images
from windowbridge.responses_protocol import Invalid


def _qt_data_url(fmt: str, mime: str) -> tuple[bytes, str]:
    img = QImage(8, 8, QImage.Format_ARGB32)
    img.fill(QColor("#228844"))
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    ok = img.save(buf, fmt)
    assert ok, f"Qt failed to encode {fmt}"
    raw = bytes(buf.data())
    return raw, f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def _static_gif_bytes() -> bytes:
    # Minimal valid 1x1 GIF89a with a single image frame.
    return (
        b"GIF89a"
        + struct.pack("<HHBBB", 1, 1, 0x80, 0, 0)
        + b"\x22\x88\x44\x00\x00\x00"  # 2-color global color table
        + b"\x2c" + struct.pack("<HHHHB", 0, 0, 1, 1, 0)
        + b"\x02\x02\x44\x01\x00"  # LZW code size 2 + 1 sub-block + terminator
        + b"\x3b"
    )


def _animated_gif_bytes() -> bytes:
    # Two-frame GIF89a containing NETSCAPE2.0 loop extension.
    return (
        b"GIF89a"
        + struct.pack("<HHBBB", 1, 1, 0x80, 0, 0)
        + b"\x22\x88\x44\x00\x00\x00"
        + b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x00\x00\x00"
        + b"\x2c" + struct.pack("<HHHHB", 0, 0, 1, 1, 0) + b"\x02\x02\x44\x01\x00"
        + b"\x2c" + struct.pack("<HHHHB", 0, 0, 1, 1, 0) + b"\x02\x02\x44\x01\x00"
        + b"\x3b"
    )


def _animated_webp_bytes() -> bytes:
    # RIFF/WEBP with VP8X animation flag (0x02) + ANIM chunk.
    vp8x_body = bytes([0x02, 0, 0, 0, 0, 0, 0, 0, 0, 0])
    vp8x = b"VP8X" + struct.pack("<I", len(vp8x_body)) + vp8x_body
    anim_body = b"\x00" * 6
    anim = b"ANIM" + struct.pack("<I", len(anim_body)) + anim_body
    inner = b"WEBP" + vp8x + anim
    return b"RIFF" + struct.pack("<I", len(inner)) + inner


def _multipart(fields: list[tuple[str, str, bytes | str, str | None]]) -> tuple[bytes, str]:
    boundary = "----dwparitytest123"
    out = bytearray()
    for name, filename, data, ctype in fields:
        out.extend(f"--{boundary}\r\n".encode("ascii"))
        if filename:
            out.extend(
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'.encode("utf-8")
            )
            if ctype:
                out.extend(f"Content-Type: {ctype}\r\n".encode("ascii"))
            out.extend(b"\r\n")
            out.extend(data if isinstance(data, bytes) else data.encode("utf-8"))
        else:
            out.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
            out.extend(data if isinstance(data, bytes) else data.encode("utf-8"))
        out.extend(b"\r\n")
    out.extend(f"--{boundary}--\r\n".encode("ascii"))
    return bytes(out), f"multipart/form-data; boundary={boundary}"


class ResponsesImagesParityTests(unittest.TestCase):
    def test_static_webp_and_gif_accepted_and_animated_rejected(self):
        try:
            _raw_webp, webp_url = _qt_data_url("WEBP", "image/webp")
        except AssertionError:
            webp_url = None
        if webp_url is not None:
            cleaned, photos = extract_images(
                {"input": [{"role": "user", "content": [{"type": "input_image", "image_url": webp_url}]}]}
            )
            self.assertEqual(len(photos), 1)
            self.assertEqual(cleaned["input"][0]["content"][0]["type"], "input_text")

        gif_raw = _static_gif_bytes()
        gif_url = "data:image/gif;base64," + base64.b64encode(gif_raw).decode("ascii")
        _cleaned, gif_photos = extract_images(
            {"input": [{"role": "user", "content": [{"type": "input_image", "image_url": gif_url}]}]}
        )
        self.assertEqual(len(gif_photos), 1)

        anim_gif_url = "data:image/gif;base64," + base64.b64encode(_animated_gif_bytes()).decode("ascii")
        with self.assertRaises(Invalid):
            extract_images(
                {"input": [{"role": "user", "content": [{"type": "input_image", "image_url": anim_gif_url}]}]}
            )

        anim_webp_url = "data:image/webp;base64," + base64.b64encode(_animated_webp_bytes()).decode("ascii")
        with self.assertRaises(Invalid):
            extract_images(
                {"input": [{"role": "user", "content": [{"type": "input_image", "image_url": anim_webp_url}]}]}
            )

    def test_allow_history_and_detail_hints_opt_in(self):
        _raw, png_url = _qt_data_url("PNG", "image/png")
        body = {
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": png_url, "detail": "original"}],
                },
                {"role": "assistant", "content": "I see it."},
                {"role": "user", "content": "What color was it?"},
            ]
        }
        with self.assertRaises(Invalid):
            extract_images(body)
        with self.assertRaises(Invalid):
            extract_images(body, allow_history=True)
        cleaned, photos = extract_images(body, allow_history=True, allow_detail_hints=True)
        self.assertEqual(len(photos), 1)
        self.assertIn("detail_hint=original", cleaned["input"][0]["content"][0]["text"])

        bad_detail = {
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": png_url, "detail": "ultra_hd"}],
                }
            ]
        }
        with self.assertRaises(Invalid):
            extract_images(bad_detail, allow_detail_hints=True)


class FilesAndPdfParityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = [1_700_000_000.0]
        self.files = Files(Path(self.tmp.name) / "files.sqlite3", clock=lambda: self.now[0])

    def test_multipart_expires_after_and_chat_history_file_id_resolution(self):
        raw_png, _url = _qt_data_url("PNG", "image/png")
        body, ctype = _multipart(
            [
                ("purpose", "", "vision", None),
                ("expires_after[anchor]", "", "created_at", None),
                ("expires_after[seconds]", "", "3600", None),
                ("file", "sample.png", raw_png, "image/png"),
            ]
        )
        status, uploaded = self.files.dispatch("owner-a", "POST", "/v1/files", body, ctype)
        self.assertEqual(status, 200)
        fid = uploaded["id"]
        self.assertEqual(uploaded["expires_at"], int(self.now[0]) + 3600)

        # Invalid expires_after anchor rejected.
        bad_body, bad_ct = _multipart(
            [
                ("purpose", "", "vision", None),
                ("expires_after[anchor]", "", "never", None),
                ("expires_after[seconds]", "", "60", None),
                ("file", "sample.png", raw_png, "image/png"),
            ]
        )
        with self.assertRaises(FileError):
            self.files.dispatch("owner-a", "POST", "/v1/files", bad_body, bad_ct)

        # Chat history file_id resolution (image_url.file_id and file.file_id).
        chat_body = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"file_id": fid}},
                    ],
                },
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "describe"},
            ]
        }
        # Strict default leaves/rejects history image.
        with self.assertRaises(FileError):
            self.files.resolve_images("owner-a", chat_body, chat=True)

        resolved = self.files.resolve_images("owner-a", chat_body, chat=True, allow_history=True)
        resolved_url = resolved["messages"][0]["content"][0]["image_url"]["url"]
        self.assertTrue(resolved_url.startswith("data:image/png;base64,"))

        # Cross-owner isolation: owner-b cannot resolve owner-a's file.
        with self.assertRaises(FileError) as ctx:
            self.files.resolve_images("owner-b", chat_body, chat=True, allow_history=True)
        self.assertEqual(ctx.exception.status, 404)

    def test_pdf_inline_data_and_chat_file_parts_opt_in(self):
        fake_pdf = b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF"
        pdf_url = "data:application/pdf;base64," + base64.b64encode(fake_pdf).decode("ascii")
        resp_body = {
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_file", "filename": "doc.pdf", "file_data": pdf_url}],
                }
            ]
        }
        # Default strict mode rejects inline PDF file_data.
        with self.assertRaises(PdfError):
            resolve_pdf_input(self.files, "owner-a", resp_body, wheel="/fake/pypdf.whl")

        mock_result = {"mode": "text", "page_count": 1, "pages": [{"page": 1, "text": "Extracted PDF text"}]}
        with patch("windowbridge.api.pdf._run_worker", return_value=mock_result):
            out = resolve_pdf_input(
                self.files,
                "owner-a",
                resp_body,
                wheel="/fake/pypdf.whl",
                allow_inline_data=True,
            )
            self.assertIn("Extracted PDF text", out["input"][0]["content"][0]["text"])

            chat_pdf = {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "file", "file": {"filename": "c.pdf", "file_data": pdf_url}}
                        ],
                    }
                ]
            }
            out_chat = resolve_pdf_input(
                self.files,
                "owner-a",
                chat_pdf,
                wheel="/fake/pypdf.whl",
                chat=True,
                allow_inline_data=True,
            )
            self.assertIn("Extracted PDF text", out_chat["messages"][0]["content"][0]["text"])


class ResourcesPaginationAndCompactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.res = NativeResources(Path(self.tmp.name) / "res.sqlite3")
        self.addCleanup(self.res.close)

    def test_before_cursor_include_validation_and_compact_local(self):
        _st, conv = self.res.dispatch(
            "owner-a",
            "POST",
            "/v1/conversations",
            {
                "items": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"m{i}"}]}
                    for i in range(4)
                ]
            },
        )
        cid = conv["id"]
        _st, all_items = self.res.dispatch("owner-a", "GET", f"/v1/conversations/{cid}/items?order=asc")
        item_ids = [row["id"] for row in all_items["data"]]
        self.assertEqual(len(item_ids), 4)

        # after + before mutually exclusive.
        with self.assertRaises(ResourceError):
            self.res.dispatch(
                "owner-a", "GET", f"/v1/conversations/{cid}/items?after={item_ids[0]}&before={item_ids[3]}"
            )

        # before cursor in asc order returns preceding entries.
        _st, page = self.res.dispatch(
            "owner-a", "GET", f"/v1/conversations/{cid}/items?order=asc&before={item_ids[2]}"
        )
        self.assertEqual([row["id"] for row in page["data"]], item_ids[:2])

        # Missing before cursor fails 400.
        with self.assertRaises(ResourceError):
            self.res.dispatch(
                "owner-a", "GET", f"/v1/conversations/{cid}/items?order=asc&before=msg_" + "0" * 32
            )

        # Store a response to verify include validation on GET /v1/responses/{id}.
        ctx, _out = self.res.prepare("owner-a", "responses", {"model": "dot-window", "input": "hi", "store": True})
        saved = self.res.finish(
            ctx,
            {
                "id": "resp_" + "a" * 32,
                "object": "response",
                "created_at": 1,
                "status": "completed",
                "model": "dot-window",
                "output": [
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "hello", "annotations": []}],
                    }
                ],
                "usage": None,
            },
        )
        st, got = self.res.dispatch(
            "owner-a", "GET", f"/v1/responses/{saved['id']}?include=message.input_image.image_url"
        )
        self.assertEqual(st, 200)
        self.assertEqual(got["id"], saved["id"])

        with self.assertRaises(ResourceError) as ctx_inc:
            self.res.dispatch(
                "owner-a", "GET", f"/v1/responses/{saved['id']}?include=reasoning.encrypted_content"
            )
        self.assertEqual(ctx_inc.exception.code, "unsupported_parameter")

        # compact_local returns honest local summary and refuses official/unresolved calls.
        compacted = compact_local(
            {
                "model": "dot-window",
                "input": [
                    {"role": "user", "content": "Rule: always use UTF-8."},
                    {"role": "assistant", "content": "Understood."},
                    {"role": "user", "content": "Fact: port is 8765."},
                    {"role": "assistant", "content": "Noted."},
                    {"role": "user", "content": "Now summarize."},
                ],
            }
        )
        self.assertEqual(compacted["object"], "response.compaction")
        self.assertTrue(compacted["dotwindow_local_summary"])
        self.assertIsNone(compacted["usage"])
        self.assertTrue(compacted["id"].startswith("cmp_"))

        with self.assertRaises(SummaryError):
            compact_local(
                {
                    "model": "dot-window",
                    "official_format": True,
                    "input": [{"role": "user", "content": "hi"}],
                }
            )
        with self.assertRaises(SummaryError) as ctx_tc:
            compact_local(
                {
                    "model": "dot-window",
                    "input": [
                        {
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "ping",
                            "arguments": "{}",
                        }
                    ],
                }
            )
        self.assertEqual(ctx_tc.exception.code, "pending_tool_calls")


if __name__ == "__main__":
    unittest.main()
