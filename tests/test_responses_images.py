import base64
import struct
import unittest
import zlib
from unittest.mock import patch

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QColor, QImage

from windowbridge.responses_images import MAX_SOURCE_BYTES, PNG, extract_images
from windowbridge.responses_protocol import Invalid


def raw_image(color, fmt="PNG", w=13, h=9):
    image = QImage(w, h, QImage.Format_RGB32)
    image.fill(QColor(color))
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    assert image.save(buffer, fmt)
    return bytes(buffer.data())


def data(raw, fmt="png"):
    return f"data:image/{fmt};base64," + base64.b64encode(raw).decode("ascii")


def part(url):
    return {"type": "input_image", "image_url": url, "detail": "auto"}


def body(*parts):
    return {"model": "dot-window", "input": [{"role": "user", "content": list(parts)}]}


def chunk(tag, contents):
    return struct.pack(">I", len(contents)) + tag + contents + struct.pack(">I", zlib.crc32(tag + contents))


class ImageIngress(unittest.TestCase):
    def test_responses_actual_pixels_order_and_no_payload_in_transcript(self):
        first = data(raw_image("red"))
        second = data(raw_image("blue", "JPEG"), "jpeg")
        original = body({"type": "input_text", "text": "Compare."}, part(first), part(second))
        clean, photos = extract_images(original)
        self.assertNotIn("base64", str(clean))
        self.assertEqual(original["input"][0]["content"][1]["image_url"], first)
        self.assertEqual(len(photos), 2)
        for idx, blob in enumerate(photos):
            jpeg = base64.b64decode(blob, validate=True)
            self.assertTrue(jpeg.startswith(b"\xff\xd8\xff"))
            self.assertLessEqual(len(jpeg), 180000)
            im = QImage.fromData(jpeg, "JPEG")
            self.assertEqual((im.width(), im.height()), (13, 9))
            rgb = im.pixelColor(3, 2)
            self.assertTrue(rgb.red() > 230 if idx == 0 else rgb.blue() > 230)
            self.assertIn(f"image {idx + 1}", clean["input"][0]["content"][idx+1]["text"])

    def test_chat_shape_and_composer_normalization(self):
        url = data(raw_image("red", w=2200, h=256))
        req = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "Inspect."},
            {"type": "image_url", "image_url": {"url": url}}]}]}
        clean, photos = extract_images(req, chat=True)
        self.assertEqual(clean["messages"][0]["content"][1]["type"], "text")
        self.assertNotIn("base64", str(clean))
        im = QImage.fromData(base64.b64decode(photos[0]), "JPEG")
        self.assertEqual(im.width(), 1600)
        self.assertLessEqual(im.height(), 256)

    def test_unsupported_urls_mime_and_limits_reject_before_decoder(self):
        raw = raw_image("red")
        cases = [part("https://example.invalid/p.png"), part("file:///C:/private.png"),
                 {"type": "input_image", "file_id": "f"}, part("C:/photo.png"),
                 part("data:image/png;base64,!!!!"), part(data(raw, "jpeg")),
                 part(data(raw[:16])), part(data(raw + b"tail")),
                 {**part(data(raw)), "detail":"high"},
                 part("data:image/png;base64," + "A" * (4 * ((MAX_SOURCE_BYTES + 2) // 3) + 4))]
        with patch("windowbridge.responses_images.QImageReader") as reader:
            for bad in cases:
                with self.subTest(kind=list(bad)), self.assertRaises(Invalid):
                    extract_images(body(bad))
            reader.assert_not_called()

    def test_bounded_png_metadata_checks(self):
        raw = raw_image("blue")
        at = len(PNG) + 25
        for bad in (PNG + chunk(b"IHDR", struct.pack(">II5B", 65535, 65535, 8, 2, 0, 0, 0)) + raw[at:],
                    raw[:at] + chunk(b"acTL", struct.pack(">II", 2, 1)) + raw[at:],
                    raw[:at] + chunk(b"ZZZZ", b"") + raw[at:]):
            with self.assertRaises(Invalid):
                extract_images(body(part(data(bad))))
        # Ignored ancillary chunks do not reach Qt's metadata decompressor.
        with_comment = raw[:at] + chunk(b"zTXt", b"test\x00\x00not-deflate") + raw[at:]
        self.assertEqual(extract_images(body(part(data(with_comment))))[1],
                         extract_images(body(part(data(raw))))[1])

    def test_concurrent_decode_budget_rejects_without_work(self):
        with patch("windowbridge.responses_images._DECODERS") as slots:
            slots.acquire.return_value = False
            with self.assertRaises(Invalid) as caught:
                extract_images(body(part(data(raw_image("blue")))))
            self.assertEqual(caught.exception.status, 429)
            slots.release.assert_not_called()

    def test_current_user_only_limit_and_plain_identity(self):
        small = part(data(raw_image("green")))
        with self.assertRaises(Invalid):
            extract_images(body(*[small] * 4))
        for rows in ([{"role":"assistant", "content":[small]}],
                     [{"role":"user", "content":[small]}, {"role":"user", "content":"later"}]):
            with self.assertRaises(Invalid):
                extract_images({"input": rows})
        obj = {"input": "text"}
        self.assertIs(extract_images(obj)[0], obj)
        self.assertEqual(extract_images(obj)[1], ())

