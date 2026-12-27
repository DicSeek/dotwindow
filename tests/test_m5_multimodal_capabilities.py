"""M5 combined acceptance: desktop images, PDF text & visual render, strict JSON, and honest capabilities."""

from __future__ import annotations

import json
import os
import secrets
import struct
import threading
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from windowbridge.api.agent_turn import AgentConfig
from windowbridge.api.bridge import complete
from windowbridge.api.capacity import capability_snapshot
from windowbridge.api.http import start_native
from windowbridge.api.pdf import RENDER_NAME, WHEEL_NAME
from windowbridge.api.profiles import Profile
from windowbridge.responses_protocol import MODEL

V4_PDF_DIR = (
    Path(__file__).resolve().parents[2]
    / "releases"
    / "Native-API-Harness-20261221"
    / "portable-v4"
    / "DotWindow"
    / "pdf-runtime"
)


def _png_bytes(rgb: bytes) -> bytes:
    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(b"\x00" + rgb * 2 for _ in range(2))))
        + chunk(b"IEND", b"")
    )


def _minimal_pdf(pages_text: list[str | None]) -> bytes:
    """Build a valid multi-page PDF with optional text per page (None => blank/non-text page)."""
    objs = []
    # 1: Catalog, 2: Pages, 3: Font
    kids = []
    next_id = 4
    page_objs = []
    for text in pages_text:
        page_id = next_id
        content_id = next_id + 1
        next_id += 2
        kids.append(f"{page_id} 0 R")
        if text is None:
            stream = b""
        else:
            escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("ascii")
        page_objs.append((
            page_id,
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii"),
        ))
        page_objs.append((
            content_id,
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream",
        ))
    objs.append((1, b"<< /Type /Catalog /Pages 2 0 R >>"))
    objs.append((2, f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode("ascii")))
    objs.append((3, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"))
    objs.extend(page_objs)

    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for oid, body in objs:
        offsets[oid] = len(out)
        out.extend(f"{oid} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for oid in range(1, len(objs) + 1):
        out.extend(f"{offsets[oid]:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def _multipart(filename: str, purpose: str, content: bytes):
    boundary = "----DotWindowM5Boundary"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="purpose"\r\n\r\n'
        f"{purpose}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("ascii") + content + f"\r\n--{boundary}--\r\n".encode("ascii")
    return body, f"multipart/form-data; boundary={boundary}"


class M5MultimodalAndCapabilityTests(unittest.TestCase):
    def test_capability_snapshot_keeps_upstream_boundaries_honest(self):
        cap = capability_snapshot(
            {
                "apiTextVersion": 1,
                "apiTextMaxBytes": 720_000,
                "apiEnvelopeMaxBytes": 732_032,
                "imageVersion": 1,
                "replyPartsVersion": 1,
                "maxPartBytes": 16_384,
                "maxReplyBytes": 262_144,
            },
            reply_parts=True,
            dot_message_max=128_000,
        )
        self.assertEqual(cap["backend"], "dot")
        self.assertFalse(cap["paid_official_route"])
        self.assertEqual(cap["streaming_mode"], "buffered")
        self.assertEqual(cap["upstream_token_streaming"], "unavailable")
        self.assertFalse(cap["reply_parts_is_streaming"])
        self.assertEqual(cap["exact_usage"], "unavailable")
        self.assertEqual(cap["official_compaction"], "unavailable")
        self.assertEqual(cap["encrypted_reasoning"], "unavailable")
        self.assertEqual(cap["local_history_summary"], "available_adapter_only")
        self.assertEqual(cap["lane_capacity"]["dot_message_max"], 128_000)
        self.assertEqual(cap["lane_capacity"]["reply_max"], 262_144)

    def test_desktop_image_plus_strict_json_never_repairs_invalid_output(self):
        token = secrets.token_urlsafe(32)
        profile = Profile.codex_desktop(
            AgentConfig(frozenset({"read"})), models=(MODEL, "gpt-6.2-astra")
        )
        with TemporaryDirectory(prefix="dw-m5-img-") as tmp:
            files_db = Path(tmp) / "files.sqlite"
            srv, rt = start_native(
                0, token, lanes=("A",), native_timeout=30,
                files_path=files_db, profile=profile,
            )
            rt.desktop_priority = True
            rt.verified_generations = {"A": "gen-m5"}
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)

            # Upload an owned vision PNG image via /v1/files.
            mp_body, mp_ct = _multipart("sample.png", "vision", _png_bytes(b"\xff\x00\x00"))
            req = Request(
                f"http://127.0.0.1:{srv.server_port}/v1/files",
                data=mp_body,
                headers={"Authorization": "Bearer " + token, "Content-Type": mp_ct},
            )
            with urlopen(req, timeout=10) as r:
                file_obj = json.loads(r.read())
            file_id = file_obj["id"]

            schema_fmt = {
                "type": "json_schema",
                "name": "color_report",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "dominant": {"type": "string", "enum": ["red", "blue"]},
                        "verified": {"type": "boolean"},
                    },
                    "required": ["dominant", "verified"],
                    "additionalProperties": False,
                },
            }

            def send_turn(model_reply: str):
                body = {
                    "model": MODEL,
                    "store": False,
                    "text": {"format": schema_fmt},
                    "input": [{
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Inspect the attached image and return strict JSON."},
                            {"type": "input_image", "file_id": file_id, "detail": "original"},
                        ],
                    }],
                }

                def do_post():
                    r = Request(
                        f"http://127.0.0.1:{srv.server_port}/v1/responses",
                        data=json.dumps(body).encode("utf-8"),
                        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                    )
                    try:
                        with urlopen(r, timeout=10) as resp:
                            return resp.status, json.loads(resp.read()), dict(resp.headers)
                    except HTTPError as exc:
                        return exc.code, json.loads(exc.read()), dict(exc.headers)

                with ThreadPoolExecutor(max_workers=1) as pool:
                    fut = pool.submit(do_post)
                    while not fut.done():
                        work = rt.get_for({"A": "gen-m5"})
                        if work is None:
                            threading.Event().wait(0.005)
                            continue
                        call, lane = work
                        self.assertEqual(len(call.photos), 1)
                        self.assertIn('"detail_hint":"original"', call.text)
                        self.assertTrue(rt.dispatch(call))
                        call.route = (lane, "gen-m5", call.native_lease.mid)
                        rt.sent(call)
                        rt.taken(call)
                        try:
                            res = complete(call, model_reply)
                            call.finish(200, res)
                        except Exception as exc:  # noqa: BLE001
                            call.finish(
                                getattr(exc, "status", 502),
                                {"error": {"code": getattr(exc, "code", "invalid_backend_reply"), "message": str(exc)}},
                            )
                        rt.acknowledge(call)
                    return fut.result(timeout=10)

            # 1) Non-conforming JSON (fenced / wrong enum) must fail closed with 502, never repaired.
            for bad in ('```json\n{"dominant":"red","verified":true}\n```', '{"dominant":"green","verified":true}', "red"):
                status, err, _ = send_turn(bad)
                self.assertEqual(status, 502)
                self.assertEqual(err["error"]["code"], "invalid_backend_reply")

            # 2) Exact strict JSON succeeds with honest headers and usage=None.
            status, ok_obj, headers = send_turn('{"dominant":"red","verified":true}')
            self.assertEqual(status, 200)
            self.assertEqual(headers["X-DotWindow-Streaming"], "buffered")
            self.assertEqual(headers["X-DotWindow-Usage"], "unavailable")
            self.assertEqual(headers["X-DotWindow-Image-Detail"], "hint-only; normalized-jpeg")
            self.assertIsNone(ok_obj["usage"])
            self.assertEqual(
                json.loads(ok_obj["output"][0]["content"][0]["text"]),
                {"dominant": "red", "verified": True},
            )

    def test_pdf_text_extraction_and_page_render_with_blank_page_honesty(self):
        pypdf_wheel = Path(os.getenv("DOTWINDOW_TEST_PDF_WHEEL") or V4_PDF_DIR / WHEEL_NAME)
        render_wheel = Path(os.getenv("DOTWINDOW_TEST_RENDER_WHEEL") or V4_PDF_DIR / RENDER_NAME)
        if not pypdf_wheel.is_file() or not render_wheel.is_file():
            self.skipTest("Pinned local PDF wheels not available in this checkout.")

        token = secrets.token_urlsafe(32)
        profile = Profile.codex_desktop(AgentConfig(frozenset({"read"})), models=(MODEL,))
        with TemporaryDirectory(prefix="dw-m5-pdf-") as tmp:
            files_db = Path(tmp) / "files.sqlite"
            mixed_pdf = _minimal_pdf(["M5_PAGE_ONE_FACT", None])
            blank_pdf = _minimal_pdf([None])

            def upload(port, name, content):
                body, ct = _multipart(name, "user_data", content)
                req = Request(
                    f"http://127.0.0.1:{port}/v1/files",
                    data=body,
                    headers={"Authorization": "Bearer " + token, "Content-Type": ct},
                )
                with urlopen(req, timeout=10) as r:
                    return json.loads(r.read())["id"]

            # Part A: Text-only PDF wheel (pypdf) marks page 2 honestly as no_extractable_text,
            # and refuses an all-blank PDF instead of inventing OCR.
            srv_txt, rt_txt = start_native(
                0, token, lanes=("A",), native_timeout=30,
                files_path=files_db, pdf_wheel=str(pypdf_wheel), profile=profile,
            )
            rt_txt.verified_generations = {"A": "gen-pdf"}
            try:
                mixed_id = upload(srv_txt.server_port, "mixed.pdf", mixed_pdf)
                blank_id = upload(srv_txt.server_port, "blank.pdf", blank_pdf)

                # All-blank PDF fails honestly with pdf_text_unavailable.
                req_blank = Request(
                    f"http://127.0.0.1:{srv_txt.server_port}/v1/responses",
                    data=json.dumps({
                        "model": MODEL, "store": False, "prompt_cache_key": "pdf-blank",
                        "input": [{"role": "user", "content": [{"type": "input_file", "file_id": blank_id}]}],
                    }).encode("utf-8"),
                    headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                )
                with self.assertRaises(HTTPError) as exc:
                    urlopen(req_blank, timeout=10)
                self.assertEqual(exc.exception.code, 400)
                self.assertEqual(json.loads(exc.exception.read())["error"]["code"], "pdf_text_unavailable")

                # Mixed PDF extracts page 1 text and labels page 2 as no_extractable_text.
                observed_prompt = []
                with ThreadPoolExecutor(max_workers=1) as pool:
                    fut = pool.submit(
                        urlopen,
                        Request(
                            f"http://127.0.0.1:{srv_txt.server_port}/v1/responses",
                            data=json.dumps({
                                "model": MODEL, "store": False, "prompt_cache_key": "pdf-mixed",
                                "input": [{"role": "user", "content": [
                                    {"type": "input_text", "text": "Read PDF."},
                                    {"type": "input_file", "file_id": mixed_id},
                                ]}],
                            }).encode("utf-8"),
                            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                        ),
                        timeout=10,
                    )
                    while not fut.done():
                        work = rt_txt.get_for({"A": "gen-pdf"})
                        if work is None:
                            threading.Event().wait(0.005)
                            continue
                        call, lane = work
                        observed_prompt.append(call.text)
                        self.assertEqual(call.photos, ())
                        rt_txt.dispatch(call)
                        call.route = (lane, "gen-pdf", call.native_lease.mid)
                        rt_txt.sent(call)
                        rt_txt.taken(call)
                        call.finish(200, complete(call, "PDF_TEXT_OK"))
                        rt_txt.acknowledge(call)
                    with fut.result(timeout=10) as r:
                        self.assertEqual(r.status, 200)
                self.assertIn("M5_PAGE_ONE_FACT", observed_prompt[0])
                self.assertIn("no_extractable_text", observed_prompt[0])
            finally:
                srv_txt.shutdown()
                srv_txt.server_close()

            # Part B: Visual PDF render wheel (pypdfium2) renders both pages (including the blank/image page)
            # into 2 normalized JPEG image attachments for the desktop route.
            srv_vis, rt_vis = start_native(
                0, token, lanes=("A",), native_timeout=30,
                files_path=files_db, pdf_wheel=str(render_wheel), profile=profile,
            )
            rt_vis.desktop_priority = True
            rt_vis.verified_generations = {"A": "gen-pdf-vis"}
            try:
                observed_photos = []
                with ThreadPoolExecutor(max_workers=1) as pool:
                    fut = pool.submit(
                        urlopen,
                        Request(
                            f"http://127.0.0.1:{srv_vis.server_port}/v1/responses",
                            data=json.dumps({
                                "model": MODEL, "store": False, "prompt_cache_key": "pdf-vis",
                                "input": [{"role": "user", "content": [
                                    {"type": "input_text", "text": "Inspect rendered PDF pages."},
                                    {"type": "input_file", "file_id": mixed_id},
                                ]}],
                            }).encode("utf-8"),
                            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                        ),
                        timeout=10,
                    )
                    while not fut.done():
                        work = rt_vis.get_for({"A": "gen-pdf-vis"})
                        if work is None:
                            threading.Event().wait(0.005)
                            continue
                        call, lane = work
                        observed_photos.append(len(call.photos))
                        self.assertIn("PDF page 1 of 2", call.text)
                        self.assertIn("PDF page 2 of 2", call.text)
                        rt_vis.dispatch(call)
                        call.route = (lane, "gen-pdf-vis", call.native_lease.mid)
                        rt_vis.sent(call)
                        rt_vis.taken(call)
                        call.finish(200, complete(call, "PDF_RENDER_OK"))
                        rt_vis.acknowledge(call)
                    with fut.result(timeout=10) as r:
                        self.assertEqual(r.status, 200)
                self.assertEqual(observed_photos, [2])
            finally:
                srv_vis.shutdown()
                srv_vis.server_close()


if __name__ == "__main__":
    unittest.main()
