from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path

from windowbridge.api.files import FileError, Files, MAX_FILE, _multipart

MARKER = b"synthetic explicitly nonsecret file marker"
BOUNDARY = "dw-test-001"


def upload(filename="example.txt", content=MARKER, purpose="user_data"):
    return (f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"purpose\"\r\n\r\n"
            f"{purpose}\r\n--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
            .encode("ascii") + content + f"\r\n--{BOUNDARY}--\r\n".encode("ascii"))


class FilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "test.sqlite"
        self.files = Files(self.db)

    def test_five_operations_encryption_and_restart(self):
        status, row = self.files.dispatch("a", "POST", "/v1/files", upload(),
                                          "multipart/form-data; boundary=" + BOUNDARY)
        file_id = row["id"]
        path = "/v1/files/" + file_id
        self.assertEqual((status, row["bytes"]), (200, len(MARKER)))
        with closing(sqlite3.connect(self.db)) as db:
            sealed = db.execute("SELECT blob FROM api_files").fetchone()[0]
        self.assertTrue(sealed.startswith(b"DWBDP1\0"))
        self.assertNotIn(MARKER, sealed)
        reopened = Files(self.db)
        self.assertEqual(reopened.dispatch("a", "GET", path), (200, row))
        self.assertEqual(reopened.dispatch("a", "GET", path + "/content"), (200, MARKER))
        self.assertEqual(reopened.dispatch("a", "GET", "/v1/files?limit=1")[1]["data"], [row])
        self.assertEqual(reopened.dispatch("a", "DELETE", path)[1]["deleted"], True)
        with self.assertRaises(FileError) as err:
            reopened.dispatch("a", "GET", path)
        self.assertEqual(err.exception.status, 404)

    def test_ownership_and_cursor(self):
        first = self.files.create("a", "a", "vision", b"a")["id"]
        self.files.create("a", "b", "vision", b"b")
        secret = self.files.create("b", "a", "vision", b"secret")["id"]
        page = self.files.list("a", order="asc", limit=1)
        self.assertTrue(page["has_more"])
        follow = self.files.list("a", order="asc", limit=1, after=page["last_id"])
        self.assertFalse(follow["has_more"])
        self.assertIn(first, (page["last_id"], follow["last_id"]))
        for action in (self.files.get, self.files.contents, self.files.delete,
                       lambda owner, token: self.files.list(owner, after=token)):
            with self.assertRaises(FileError) as err:
                action("a", secret)
            self.assertEqual(err.exception.status, 404)

    def test_multipart_bounds_and_no_filesystem_references(self):
        content_type = "multipart/form-data; boundary=" + BOUNDARY
        body = upload()
        self.assertEqual(_multipart(body, content_type), ("example.txt", "user_data", MARKER))
        for b, ct in ((body + b"junk", content_type), (body, "application/json"),
                      (body, content_type + "\r\nInjected: true"), (body[:10], content_type)):
            with self.assertRaises(FileError):
                _multipart(b, ct)
        for filename in ("../x", "a/b", "a\\b", "C:x", "x\n"):
            with self.assertRaises(FileError):
                self.files.create("a", filename, "vision", b"x")
        with self.assertRaises(FileError) as err:
            self.files.create("a", "x", "vision", b"x" * (MAX_FILE + 1))
        self.assertEqual(err.exception.status, 413)

    def test_image_references_are_owned_and_prefix_only_at_this_layer(self):
        file_id = self.files.create("a", "image.png", "vision", b"\x89PNG\r\n\x1a\nfixture")["id"]
        payload = {"input": [{"role": "user", "content": [
            {"type": "input_image", "file_id": file_id, "detail": "auto"}
        ]}]}
        image = self.files.resolve_images("a", payload)["input"][0]["content"][0]
        self.assertNotIn("file_id", image)
        self.assertTrue(image["image_url"].startswith("data:image/png;base64,"))
        self.assertEqual(payload["input"][0]["content"][0]["file_id"], file_id)
        with self.assertRaises(FileError) as missing:
            self.files.resolve_images("b", payload)
        self.assertEqual(missing.exception.status, 404)

    def test_no_route_claim_for_other_resources(self):
        self.assertIsNone(self.files.dispatch("a", "GET", "/v1/models"))


if __name__ == "__main__":
    unittest.main()
