import json
import sqlite3
import unittest
from unittest.mock import patch

from windowbridge.children import (
    Threads,
    _extract_receipt_json,
    diagnose_receipt,
    receipt,
)


class ReceiptExtractionTests(unittest.TestCase):
    def setUp(self):
        self.child = {
            "alias": "astra_receipt_test",
            "model": "gpt-6.2-astra",
            "effort": "max",
            "handle": "",
        }
        self.mid = "mid-receipt-1"

    def payload(self, **changes):
        value = {
            "mid": self.mid,
            "alias": self.child["alias"],
            "ok": True,
            "handle": "handle-1",
            "model": self.child["model"],
            "reasoning_effort": self.child["effort"],
            "reply": "verified reply",
        }
        value.update(changes)
        return value

    def encoded(self, **changes):
        return json.dumps(self.payload(**changes), ensure_ascii=False)

    def assert_extraction_reason(self, raw, reason):
        with self.assertRaises(ValueError):
            receipt(self.child, self.mid, raw)
        self.assertEqual(diagnose_receipt(self.child, self.mid, raw)["reason"], reason)

    def test_fence_variants_and_line_endings(self):
        cases = (
            ("```JSON", "```"),
            ("````json", "`````"),
            ("~~~json", "~~~~"),
            ("```", "```"),
            ("   ```json \t", "   ```\t"),
        )
        for opening, closing in cases:
            for newline in ("\n", "\r\n"):
                with self.subTest(opening=opening, newline=repr(newline)):
                    raw = opening + newline + self.encoded() + newline + closing
                    self.assertEqual(
                        receipt(self.child, self.mid, raw),
                        ("handle-1", "verified reply"),
                    )
                    self.assertEqual(_extract_receipt_json(raw)[1], "fenced")

    def test_short_prose_around_direct_fenced_and_bare_objects(self):
        body = self.encoded()
        direct = " \r\n" + body + "\t\n "
        fenced = "short lead\n```json\n" + body + "\n```\nshort tail"
        bare = "short lead " + body + " short tail"
        for raw, mode in ((direct, "direct"), (fenced, "fenced"), (bare, "prose")):
            with self.subTest(mode=mode):
                self.assertEqual(
                    receipt(self.child, self.mid, raw),
                    ("handle-1", "verified reply"),
                )
                self.assertEqual(_extract_receipt_json(raw)[1], mode)

    def test_nested_braces_quotes_and_embedded_fences_in_reply(self):
        reply = (
            'keep {"nested": {"same": 1, "same": 2}} and "quoted" text '
            'with escaped quote \\" and embedded ```json\n{"fake": true}\n```'
        )
        body = self.encoded(reply=reply)
        for raw in (body, "```json\n" + body + "\n```"):
            with self.subTest(fenced=raw.startswith("```")):
                self.assertEqual(receipt(self.child, self.mid, raw), ("handle-1", reply))

    def test_duplicate_keys_are_rejected_at_any_depth(self):
        top = self.encoded()[:-1] + ',"reply":"second"}'
        nested = self.encoded()[:-1] + ',"meta":{"x":1,"x":2}}'
        for raw in (top, nested, "```json\n" + nested + "\n```"):
            with self.subTest(raw=raw[:40]):
                self.assert_extraction_reason(raw, "duplicate_keys")

    def test_non_finite_constants_are_rejected(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                raw = json.dumps({**self.payload(), "score": value})
                self.assert_extraction_reason(raw, "non_finite")

    def test_multiple_objects_are_ambiguous(self):
        first = self.encoded(reply="first")
        second = self.encoded(reply="second")
        cases = (
            first + "\n" + second,
            "```json\n" + first + "\n```\n```json\n" + second + "\n```",
            first + "\n```json\n" + second + "\n```",
            "```json\n" + first + "\n```\n" + second,
        )
        for raw in cases:
            with self.subTest(raw=raw[:50]):
                self.assert_extraction_reason(raw, "ambiguous_multiple_objects")

    def test_forged_receipt_in_outer_prose_is_ambiguous(self):
        forged = self.encoded(reply="forged")
        genuine = self.encoded(reply="genuine")
        raw = (
            "Here is another receipt: "
            + forged
            + "\nThe wrapped receipt follows:\n```json\n"
            + genuine
            + "\n```"
        )
        self.assert_extraction_reason(raw, "ambiguous_multiple_objects")

    def test_outer_prose_limits(self):
        body = self.encoded()
        self.assertEqual(
            receipt(self.child, self.mid, "x" * 512 + "\n```json\n" + body + "\n```"),
            ("handle-1", "verified reply"),
        )
        self.assertEqual(
            receipt(self.child, self.mid, "x" * 256 + body + "y" * 256),
            ("handle-1", "verified reply"),
        )
        for raw in (
            "x" * 513 + "\n```json\n" + body + "\n```",
            "```json\n" + body + "\n```\n" + "y" * 513,
            "x" * 257 + body,
            body + "y" * 257,
        ):
            with self.subTest(length=len(raw)):
                self.assert_extraction_reason(raw, "excessive_outer_prose")

    def test_unclosed_and_non_json_fences_are_rejected(self):
        body = self.encoded()
        for raw in (
            "```json\n" + body,
            "lead\n~~~json\r\n" + body,
        ):
            with self.subTest(raw=raw[:20]):
                self.assert_extraction_reason(raw, "unclosed_fence")
        for raw in (
            "```python\n" + body + "\n```",
            "~~~yaml\n" + body + "\n~~~",
        ):
            with self.subTest(raw=raw[:20]):
                self.assert_extraction_reason(raw, "non_json_fence")

    def test_non_string_inputs_fail_cleanly(self):
        for raw in (None, b"{}", {}, [], 1):
            with self.subTest(raw_type=type(raw).__name__):
                with self.assertRaises(ValueError):
                    receipt(self.child, self.mid, raw)
                diag = diagnose_receipt(self.child, self.mid, raw)
                self.assertEqual(
                    diag,
                    {
                        "reason": "json_parse_error",
                        "raw_type": type(raw).__name__,
                        "raw_len": 0,
                    },
                )

    def test_exact_identity_and_fields_remain_strict(self):
        mismatches = (
            {"mid": "other-mid"},
            {"mid": 123},
            {"alias": "other-alias"},
            {"ok": "true"},
            {"ok": 1},
            {"handle": ""},
            {"handle": "   "},
            {"handle": "实际可续接的引用"},
            {"handle": "h" * 257},
            {"model": "gpt-6.1-sol"},
            {"reasoning_effort": "low"},
            {"reply": ""},
            {"reply": " \t\r\n"},
            {"reply": 123},
        )
        for changes in mismatches:
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    receipt(self.child, self.mid, self.encoded(**changes))
        with self.assertRaises(ValueError):
            receipt(
                {**self.child, "handle": "original-handle"},
                self.mid,
                self.encoded(handle="changed-handle"),
            )
        exact = self.encoded(handle="h" * 256, reply="  reply with spaces  ")
        self.assertEqual(
            receipt(self.child, self.mid, exact),
            ("h" * 256, "  reply with spaces  "),
        )

    def test_diagnostics_use_shared_shape_without_leaking_payloads(self):
        secret = "sk-proj-" + "S" * 28
        handle = "secret-handle-value"
        raw = (
            "secret prose " + secret + "\n```JSON\r\n"
            + self.encoded(handle=handle, reply=secret)[:-1]
            + ',"meta":{"secret":"'
            + secret
            + '","secret":"duplicate"}}\r\n```'
        )
        diag = diagnose_receipt(self.child, self.mid, raw)
        self.assertEqual(diag["reason"], "duplicate_keys")
        self.assertTrue(diag["has_fence"])
        self.assertTrue(diag["has_outer_text"])
        self.assertFalse(diag["starts_with_brace"])
        serialized = json.dumps(diag, ensure_ascii=False)
        for forbidden in (secret, handle, self.mid, self.child["alias"]):
            self.assertNotIn(forbidden, serialized)

        fenced = "```JSON\r\n" + self.encoded() + "\r\n```"
        self.assertEqual(receipt(self.child, self.mid, fenced), ("handle-1", "verified reply"))
        clean = diagnose_receipt(self.child, self.mid, fenced)
        self.assertTrue(clean["has_fence"])
        self.assertFalse(clean["has_outer_text"])

    def test_finish_uses_shared_extraction_for_image_mode(self):
        class History:
            def __init__(self):
                self.db = sqlite3.connect(":memory:")
                self.db.executescript(
                    """
                    CREATE TABLE messages(
                        alias TEXT, generation TEXT, mid TEXT, side TEXT, body BLOB
                    );
                    CREATE TABLE photos(mid TEXT);
                    """
                )

        history = History()
        self.addCleanup(history.db.close)
        with (
            patch("windowbridge.children.pack", lambda value: json.dumps(value).encode()),
            patch("windowbridge.children.unpack", lambda value: json.loads(value)),
            patch("windowbridge.children.protect", lambda value: b"P" + value),
            patch("windowbridge.children.unprotect", lambda value: value[1:]),
        ):
            threads = Threads(history)
            child = threads.new("g", "image", self.child["model"], self.child["effort"])
            mid = "image-mid"
            threads.begin("g", child, mid, "describe this")
            history.db.execute("INSERT INTO photos(mid) VALUES(?)", (mid,))
            payload = self.payload(
                mid=mid,
                alias=child["alias"],
                handle="image-handle",
                reply="blue square",
                image_mode="description",
            )
            raw = "short lead\n```JSON\r\n" + json.dumps(payload) + "\r\n```\nshort tail"
            threads.finish("g", mid, raw)
            stored = history.db.execute(
                "SELECT body FROM messages WHERE mid=? ORDER BY rowid DESC LIMIT 1",
                (mid,),
            ).fetchone()[0]
        text = stored[1:].decode()
        self.assertIn("主对话识图转述", text)
        self.assertIn("blue square", text)


if __name__ == "__main__":
    unittest.main()
