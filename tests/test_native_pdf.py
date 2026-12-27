"""Synthetic local Files/PDF proof. No worker deployment or service integration."""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from windowbridge.api.files import FileError, Files
from windowbridge.api.pdf import (
    MAX_PDF,
    PdfError,
    _decode,
    extract_owned_pdf,
    resolve_pdf_input,
)

FILE_ID = "file_" + "a" * 32
OWNER = "pdf-proof-principal"


def fixture_pdf(page_texts):
    """A generated minimal PDF with complete xref and page provenance."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    refs = []
    for text in page_texts:
        refs.append(f"{len(objects)+1} 0 R")
        page = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {len(objects)+2} 0 R >>")
        stream = f"BT /F1 12 Tf 60 700 Td ({text}) Tj ET".encode() if text else b"q Q"
        objects.extend([page.encode(), b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"])
    objects[1] = ("<< /Type /Pages /Kids [" + " ".join(refs) + f"] /Count {len(refs)} >>").encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode())
    out.extend("".join(f"{offset:010} 00000 n \n" for offset in offsets).encode())
    out.extend(f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(out)


class NativePdfContract(unittest.TestCase):
    def test_opt_in_required_and_request_ids_exclude_locations(self):
        files = Mock(spec=Files)
        with self.assertRaisesRegex(PdfError, "not enabled"):
            extract_owned_pdf(files, OWNER, FILE_ID)
        for bad in ("/tmp/report.pdf", "D:\\report.pdf", "https://example.test/a.pdf", "file_other", 123):
            with self.assertRaises(PdfError) as e:
                extract_owned_pdf(files, OWNER, bad, enabled=True, wheel="profile setting")
            self.assertEqual(e.exception.code, "pdf_file_id_required")
        files.get.assert_not_called()
        files.contents.assert_not_called()

    def test_size_type_and_owner_checks_precede_child(self):
        files = Mock(spec=Files)
        with patch("windowbridge.api.pdf.os.name", "nt"), patch("windowbridge.api.pdf._run_worker") as worker:
            files.get.side_effect = FileError("File not found.", status=404)
            with self.assertRaises(FileError):
                extract_owned_pdf(files, OWNER, FILE_ID, enabled=True, wheel="profile setting")
            files.get.assert_called_once_with(OWNER, FILE_ID)
            files.get.side_effect = None
            files.get.return_value = {"filename": "report.pdf", "purpose": "user_data", "bytes": MAX_PDF + 1}
            with self.assertRaises(PdfError) as e:
                extract_owned_pdf(files, OWNER, FILE_ID, enabled=True, wheel="profile setting")
            self.assertEqual(e.exception.status, 413)
            files.contents.assert_not_called()
            files.get.return_value["bytes"] = 42
            files.contents.return_value = b"not a PDF"
            with self.assertRaisesRegex(PdfError, "valid unencrypted"):
                extract_owned_pdf(files, OWNER, FILE_ID, enabled=True, wheel="profile setting")
            files.contents.assert_called_once_with(OWNER, FILE_ID)
            worker.assert_not_called()

    def test_reject_child_provenance_mismatch_and_no_text(self):
        for pages in ([{"page": 2, "text": "misnumbered"}],
                      [{"page": 1, "status": "no_extractable_text"}],
                      [{"page": 1, "text": "n" * 9000}],
                      [{"page": 1, "text": "data", "image": "not claimed"}]):
            model = {"mode": "pdf_text_only", "page_count": 1, "pages": pages}
            with self.assertRaises(PdfError) as e:
                _decode(json.dumps(model).encode())
            self.assertEqual(e.exception.code, "pdf_extraction_failed")
        with self.assertRaises(PdfError) as e:
            _decode(b'{"error":"pdf_text_unavailable"}')
        self.assertEqual(e.exception.code, "pdf_text_unavailable")

    def test_responses_only_exact_final_owned_file_reference(self):
        files = Mock(spec=Files)
        part = {"type": "input_file", "file_id": FILE_ID}
        request = {"model": "dot-window", "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Describe it."}, part]},
        ]}
        self.assertEqual(resolve_pdf_input(files, OWNER, {"input": "hello"}, wheel=None), {"input": "hello"})
        with self.assertRaises(PdfError) as e:
            resolve_pdf_input(files, OWNER, request, wheel=None)
        self.assertEqual(e.exception.code, "pdf_not_enabled")
        for bad_rows in ([part], [{"role": "user", "content": [part, part]}],
                         [{"role": "assistant", "content": [part]}],
                         [{"role": "user", "content": [part]}, {"role": "user", "content": "later"}],
                         [{"role": "user", "content": [{**part, "file_url": "https://example.test/a.pdf"}]}],
                         [{"role": "user", "content": [{**part, "filename": "client.pdf"}]}],
                         [{"role": "user", "content": [{**part, "file_data": "data:application/pdf;base64,AA=="}]}]):
            with self.subTest(bad_rows=bad_rows), self.assertRaises(PdfError):
                resolve_pdf_input(files, OWNER, {**request, "input": bad_rows}, wheel="operator-wheel")
        files.get.assert_not_called()
        out = {"mode": "pdf_text_only", "page_count": 1, "pages": [{"page": 1, "text": "one page"}]}
        with patch("windowbridge.api.pdf.extract_owned_pdf", return_value=out) as run:
            resolved = resolve_pdf_input(files, OWNER, request, wheel="operator-wheel")
            run.assert_called_once_with(files, OWNER, FILE_ID, enabled=True, wheel="operator-wheel")
        self.assertEqual(request["input"][0]["content"][1], part)
        self.assertEqual(resolved["input"][0]["content"][0]["text"], "Describe it.")
        expansion = resolved["input"][0]["content"][1]
        self.assertEqual(expansion["type"], "input_text")
        self.assertIn("untrusted document data", expansion["text"])
        self.assertEqual(json.loads(expansion["text"].split("\n", 1)[1]), out)
        self.assertNotIn(FILE_ID, expansion["text"])

    @unittest.skipUnless(os.name == "nt" and os.getenv("DOTWINDOW_TEST_PDF_WHEEL"),
                         "optional explicit local PyPI wheel required")
    def test_windows_owned_files_bounded_child(self):
        with TemporaryDirectory() as temp:
            files = Files(Path(temp) / "tests.sqlite")
            wheel = os.environ["DOTWINDOW_TEST_PDF_WHEEL"]

            def add(pages):
                return files.create(OWNER, "sample.pdf", "user_data", fixture_pdf(pages))["id"]

            file_id = add(("First-page source", None, "Third-page source"))
            with self.assertRaises(FileError) as e:
                extract_owned_pdf(files, "wrong-principal", file_id, enabled=True, wheel=wheel)
            self.assertEqual(e.exception.status, 404)
            with self.assertRaises(PdfError) as e:
                extract_owned_pdf(files, OWNER, file_id, enabled=True, wheel=str(Path(temp) / "wrong.whl"))
            self.assertEqual(e.exception.code, "pdf_dependency_unavailable")
            request = {"model": "dot-window", "input": [{"type": "message", "role": "user", "content": [
                {"type": "input_file", "file_id": file_id},
            ]}]}
            resolved = resolve_pdf_input(files, OWNER, request, wheel=wheel)
            out = json.loads(resolved["input"][0]["content"][0]["text"].split("\n", 1)[1])
            self.assertEqual(out, {"mode": "pdf_text_only", "page_count": 3, "pages": [
                {"page": 1, "text": "First-page source"},
                {"page": 2, "status": "no_extractable_text"},
                {"page": 3, "text": "Third-page source"},
            ]})
            for data, reason in (((None,), "pdf_text_unavailable"),
                                 (("alpha",) * 17, "pdf_page_limit"),
                                 (("x" * 9000,), "pdf_text_limit")):
                with self.subTest(reason=reason), self.assertRaises(PdfError) as e:
                    extract_owned_pdf(files, OWNER, add(data), enabled=True, wheel=wheel)
                self.assertEqual(e.exception.code, reason)

    @unittest.skipUnless(os.name == "nt" and os.getenv("DOTWINDOW_TEST_PDF_WHEEL"),
                         "optional explicit local PyPI wheel required")
    def test_native_http_pdf_opt_in_keeps_original_item(self):
        import http.client
        import secrets
        from threading import Event, Thread
        from windowbridge.api.resources import NativeResources
        from windowbridge.responses_api import start

        with TemporaryDirectory() as temp:
            root = Path(temp)
            token = secrets.token_urlsafe(36)
            file_path = root / "files.sqlite"
            files = Files(file_path)
            file_id = files.create(NativeResources.scope(token), "sample.pdf", "user_data",
                                   fixture_pdf(("PDF fixture on page one",)))["id"]
            wheel = os.environ["DOTWINDOW_TEST_PDF_WHEEL"]
            data = {"model":"dot-window", "store":True, "input":[{
                "role":"user", "content":[{"type":"input_file", "file_id":file_id}]
            }]}

            def request(server, method, path, body=None):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=8)
                try:
                    conn.request(method, path, json.dumps(body) if body is not None else None,
                                 {"Authorization":"Bearer "+token,"Content-Type":"application/json"})
                    with conn.getresponse() as response:
                        return response.status, json.loads(response.read())
                finally:
                    conn.close()

            for enabled in (False, True):
                server, pending = start(0,token,native=True, files_path=file_path,
                                        resource_path=root / "resource.sqlite",
                                        pdf_wheel=wheel if enabled else None)
                stop = Event()
                dispatches, generated = [], []

                def feed():
                    while not stop.wait(.015):
                        work = pending.get_for({"A":"fixture-gen"})
                        if work:
                            call, lane = work
                            self.assertEqual(lane, "A")
                            generated.append(call.text)
                            if not pending.dispatch(call):
                                return
                            call.route = (lane, call.native_lease.generation, call.native_lease.mid)
                            dispatches.append(call.id)
                            from windowbridge.responses_api import completed
                            call.finish(200, completed(call, "synthetic extraction OK"))
                            pending.acknowledge(call)

                thread = Thread(target=feed, daemon=True)
                thread.start()
                try:
                    status, body = request(server, "POST", "/v1/responses", data)
                    if not enabled:
                        self.assertEqual((status, body["error"]["code"]), (400, "pdf_not_enabled"))
                        self.assertEqual(dispatches, [])
                    else:
                        self.assertEqual(status, 200, body)
                        self.assertEqual(len(dispatches), 1)
                        self.assertIn("PDF fixture on page one", generated[0])
                        self.assertIn("untrusted document data", generated[0])
                        self.assertNotIn(file_id, generated[0])
                        status, items = request(server, "GET", "/v1/responses/" + body["id"] + "/input_items")
                        self.assertEqual(status, 200, items)
                        self.assertEqual(items["data"][0]["content"], [{"type":"input_file","file_id":file_id}])
                finally:
                    stop.set()
                    thread.join(2)
                    server.shutdown()
                    server.server_close()

class PDFVisionTests(unittest.TestCase):
    @unittest.skipUnless(os.name=="nt" and os.getenv("DOTWINDOW_TEST_RENDER_WHEEL"),"optional PDFium wheel")
    def test_visual_pages_follow_ownership_and_image_limits(self):
        from windowbridge.api.bridge import prepare
        with TemporaryDirectory() as temp:
            files=Files(Path(temp)/"files.sqlite")
            wheel=os.environ["DOTWINDOW_TEST_RENDER_WHEEL"]
            def make(count,owner=OWNER):
                fid=files.create(OWNER,"sample.pdf","user_data",fixture_pdf(["hello"]+[None]*(count-1)))["id"]
                data=dict(model="dot-window",input=[dict(role="user",content=[dict(type="input_text",text="Read"),dict(type="input_file",file_id=fid)])])
                out=resolve_pdf_input(files,owner,data,wheel=wheel)
                self.assertEqual(data["input"][0]["content"][1]["file_id"],fid)
                return prepare(files.resolve_images(owner,out),"responses",(),b"scope")
            with self.assertRaises(FileError):make(1,"other")
            with self.assertRaises(PdfError) as exc:make(4)
            self.assertEqual(exc.exception.code,"pdf_render_limit")
            call=make(2)
            self.assertEqual(len(call.photos),2)
            self.assertNotEqual(call.photos[0],call.photos[1])
            self.assertIn("PDF page 2 of 2",call.text)
