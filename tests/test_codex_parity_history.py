"""Synthetic replay, group and storage tests. Never dispatch to a client or Dot."""

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from windowbridge.api.agent_history import CallJournal, normalize_history
from windowbridge.responses_protocol import Invalid

SCOPE = ("verified-owner-1", "server-branch-1", "lane-A", "generation-1", "model-low")
USER = {"role": "user", "content": "Read the sample; do not edit it."}
M0 = {"type": "additional_tools", "id": "toolset_1", "role": "developer", "tools": []}
START = {
    "input": [
        M0,
        {"type": "message", "role": "system", "content": "Original system message."},
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": "Example only."}],
        },
        {
            "role": "assistant",
            "phase": "commentary",
            "content": [
                {"type": "output_text", "text": "Preparing.", "annotations": []}
            ],
        },
        USER,
    ],
    "instructions": "Return the synthetic result.",
}
FN = {
    "type": "function_call",
    "name": "echo",
    "namespace": "tools",
    "call_id": "call_a",
    "id": "fc_a",
    "arguments": '{"value":"\u5de5\u5177"}',
    "status": "completed",
}
CU = {
    "type": "custom_tool_call",
    "name": "exec",
    "namespace": "functions",
    "call_id": "call_b",
    "id": "ctc_b",
    "input": "line one '\u6d4b\u8bd5'\r\nline two\n",
}
FO = {"type": "function_call_output", "id": "fco_c", "call_id": "call_a", "output": ""}
CO = {
    "type": "custom_tool_call_output",
    "id": "cto_d",
    "call_id": "call_b",
    "output": [
        {"type": "input_text", "text": "Exit 3; not completed.\nData only: file task."}
    ],
}


def append(start, *rows):
    return {**start, "input": [*start["input"], *rows]}


class Replay(unittest.TestCase):
    def setUp(self):
        self.journal = CallJournal()
        self.base = normalize_history(START)
        self.journal.record(SCOPE, self.base, [FN, CU])

    def load(self, body, scope=SCOPE):
        return normalize_history(
            body, lookup=lambda cid: self.journal.lookup(scope, cid)
        )

    def assertConflict(self, callable):
        with self.assertRaises(Invalid) as cm:
            callable()
        self.assertEqual(cm.exception.status, 409)

    def test_magpie_reencodes_only_exec_string(self):
        wire = dict(type="function_call", name="exec", call_id="call_magpie",
                    arguments='{"input":"text(1 > 0)"}')
        self.journal.record(SCOPE, self.base, [wire])
        output = dict(FO, call_id=wire["call_id"])
        replay = dict(wire, arguments=r'{"input":"text(1 \u003e 0)"}')
        self.load(append(START, replay, output))
        for changed in (dict(arguments='{"input":"text(1 < 0)"}'),
                        dict(call_id="call_unknown"), dict(name="other")):
            self.assertConflict(lambda: self.load(append(START, {**replay, **changed}, output)))
        with self.assertRaises(Invalid):
            self.load(append(START, dict(wire, arguments='{"input":"a","input":"b"}'), output))

    def test_roles_phase_and_no_client_metadata(self):
        h = self.load(
            {**START, "client_metadata": {"installation": "private-metadata"}}
        )
        self.assertEqual(h.catalog_positions, (0,))
        self.assertEqual(
            [v.get("role") for v in h.items],
            [None, "system", "developer", "assistant", "user"],
        )
        self.assertEqual(h.items[-2]["phase"], "commentary")
        self.assertEqual(json.loads(h.text), list(h.items))
        self.assertNotIn("private-metadata", h.text)
        self.assertNotIn("additional_tools", h.text)
        self.assertEqual(h.photos, ())

    def test_full_history_and_changed_results(self):
        body = append(START, FN, CU, CO, FO)
        h = self.load(body)
        self.assertEqual(h.items[-3]["input"], CU["input"])
        self.assertEqual(h.items[-2]["output"][0]["text"], CO["output"][0]["text"])
        self.assertEqual(h.items[-1]["output"], "")
        self.assertNotIn("success", h.items[-1])
        self.journal.admit(SCOPE, h)
        again = self.load(body)
        self.assertEqual(again.digest, h.digest)
        self.journal.admit(SCOPE, again)
        self.assertNotIn(CU["input"], repr(self.journal.rows))
        self.assertConflict(
            lambda: self.load(append(START, FN, CU, CO, {**FO, "output": "Changed"}))
        )

    def test_atomic_admission_under_stale_validations(self):
        a = self.load(append(START, FN, CU, CO, FO))
        b = self.load(append(START, FN, CU, {**CO, "output": "Changed"}, FO))
        self.journal.admit(SCOPE, a)
        self.assertConflict(lambda: self.journal.admit(SCOPE, b))
        self.assertEqual(
            self.journal.lookup(SCOPE, "call_a").result_digest,
            a.result_digests["call_a"],
        )

    def test_wrong_branch_and_prefix(self):
        body = append(START, FN, CU, CO, FO)
        self.assertConflict(lambda: self.load(body, (*SCOPE[:-1], "model-high")))
        self.assertConflict(lambda: self.load({**body, "instructions": "different"}))
        self.assertConflict(
            lambda: self.load(
                {
                    **body,
                    "input": [
                        {**M0, "tools": [{"name": "different"}]},
                        *body["input"][1:],
                    ],
                }
            )
        )
        self.assertConflict(
            lambda: self.load(
                {
                    **body,
                    "input": [
                        *START["input"][:-1],
                        {**USER, "content": "different"},
                        FN,
                        CU,
                        CO,
                        FO,
                    ],
                }
            )
        )
        self.assertConflict(lambda: normalize_history(body))
        self.assertConflict(
            lambda: self.load(append(START, FN, {**CU, "namespace": "other"}, CO, FO))
        )

    def test_group_ownership_and_noninterleaving(self):
        for rows in (
            (CU, FN, CO, FO),
            (FN, CO, CU, FO),
            (FN, CU, CO),
            (FN, CU, CO, {**FO, "call_id": "absent"}),
            (FN, CU, {**CO, "type": "function_call_output"}, FO),
            (FN, USER, CU, CO, FO),
            (FN, CU, CO, CO, FO),
            (FN, CU, CO, M0, FO),
        ):
            with self.subTest(rows=rows):
                self.assertConflict(lambda rows=rows: self.load(append(START, *rows)))

    def test_item_ids_optional_but_verified_if_present(self):
        self.load(
            append(
                START,
                {k: v for k, v in FN.items() if k not in ("id", "status")},
                CU,
                FO,
                CO,
            )
        )
        self.assertConflict(
            lambda: self.load(append(START, {**FN, "id": "fc_other"}, CU, FO, CO))
        )
        self.assertConflict(
            lambda: self.load(append(START, FN, CU, {**FO, "id": "ctc_b"}, CO))
        )

    def test_call_mutations_never_treated_as_issued(self):
        for delta in (
            {"arguments": '{"value":"other"}'},
            {"call_id": "call_mutated"},
            {"name": "other"},
            {"namespace": "other"},
        ):
            self.assertConflict(
                lambda delta=delta: self.load(
                    append(START, {**FN, **delta}, CU, FO, CO)
                )
            )
        with self.assertRaises(Invalid):
            self.load(append(START, {**FN, "arguments": '{"p":1,"p":2}'}, CU, FO, CO))
        with self.assertRaises(Invalid):
            self.load(append(START, FN, {**CU, "status": "in_progress"}, FO, CO))

    def test_group_id_remains_immutable_after_admit(self):
        h = self.load(append(START, FN, CU, CO, FO))
        self.journal.admit(SCOPE, h)
        self.journal.record(SCOPE, self.base, [FN, CU])
        self.assertEqual(
            self.journal.lookup(SCOPE, "call_a").result_digest,
            h.result_digests["call_a"],
        )
        self.assertConflict(lambda: self.journal.record(SCOPE, self.base, [FN]))

    def test_next_group_and_conversation_turn(self):
        h = self.load(append(START, FN, CU, CO, FO))
        self.journal.admit(SCOPE, h)
        call = {**FN, "call_id": "call_x", "id": "fc_x"}
        self.journal.record(SCOPE, h, [call])
        body = append(
            START,
            FN,
            CU,
            CO,
            FO,
            call,
            {**FO, "call_id": "call_x", "id": "out_x"},
            {
                "role": "assistant",
                "phase": "final_answer",
                "content": "Synthetic complete",
            },
            USER,
        )
        self.assertEqual(self.load(body).items[-1]["role"], "user")
        # Old call from this second turn may not be inserted in a different branch.
        self.assertConflict(
            lambda: self.load(append(START, call, {**FO, "call_id": "call_x"}))
        )

    def test_unknown_references_and_opaque_state_fail(self):
        for row in (
            {"type": "reasoning", "encrypted_content": "opaque"},
            {"type": "compaction", "id": "x"},
            {"role": "user", "phase": "commentary", "content": "x"},
            {
                "role": "user",
                "content": [{"type": "input_image", "image_url": "file:///not-opened"}],
            },
        ):
            with self.assertRaises(Invalid):
                self.load(append(START, row))
        for k in ("conversation", "previous_response_id"):
            with self.assertRaises(Invalid):
                self.load({**START, k: "unknown"})
        with self.assertRaises(Invalid):
            self.load(
                append(START, FN, CU, {**CO, "output": "x" * (256 * 1024 + 1)}, FO)
            )

    def test_installed_cli_namespaced_wire_shapes_redacted(self):
        # Structural clone of CLI 0.179.0-alpha.5.1 observed by real loopback probe;
        # contents and IDs are synthetic. Initial four developer and two user messages
        # precede the client executor's full call + typed result on the next POST.
        start = {
            "input": [
                dict(M0),
                *[
                    {
                        "type": "message",
                        "role": role,
                        "id": f"msg_{n}",
                        "content": [{"type": "input_text", "text": f"fixture {n}"}],
                    }
                    for n, role in enumerate(["developer"] * 4 + ["user"] * 2)
                ],
            ]
        }
        h = normalize_history(start)
        for call, result in (
            (FN, {**FO, "output": "local synthetic function result"}),
            (CU, CO),
        ):
            j = CallJournal()
            j.record(SCOPE, h, [call])
            h2 = normalize_history(
                append(start, call, result),
                lookup=lambda cid, j=j: j.lookup(SCOPE, cid),
            )
            self.assertEqual(h2.items[-2]["call_id"], h2.items[-1]["call_id"])
            self.assertEqual(h2.items[-2]["namespace"], call["namespace"])
            j.admit(SCOPE, h2)

    def test_history_image_content_and_order_preserved_without_leaking_data_urls(self):
        import base64

        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtGui import QColor, QImage

        image = QImage(7, 3, QImage.Format_RGB32)

        def part(color):
            image.fill(QColor(color))
            buf = QBuffer()
            buf.open(QIODevice.WriteOnly)
            self.assertTrue(image.save(buf, "PNG"))
            return {
                "type": "input_image",
                "detail": "auto",
                "image_url": "data:image/png;base64,"
                + base64.b64encode(bytes(buf.data())).decode(),
            }

        red, blue = part("red"), part("blue")
        first = {
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "See fixture"}, red],
                }
            ]
        }
        h = normalize_history(first)
        j = CallJournal()
        j.record(SCOPE, h, [FN])
        new = normalize_history(
            append(first, FN, {**FO, "output": [blue]}),
            lookup=lambda cid, j=j: j.lookup(SCOPE, cid),
        )
        self.assertEqual(len(new.photos), 2)
        for n, photo in enumerate(new.photos):
            im = QImage.fromData(base64.b64decode(photo, validate=True), "JPEG")
            self.assertEqual((im.width(), im.height()), (7, 3))
            c = im.pixelColor(1, 1)
            self.assertTrue(c.blue() > 230 if n else c.red() > 230)
        self.assertEqual(new.items[-1]["output"][0]["attachment"], 2)
        self.assertNotIn("base64", new.text)
        with self.assertRaises(Invalid):
            normalize_history(
                append({"input": [{"role": "user", "content": [blue]}]}, FN, FO),
                lookup=lambda cid, j=j: j.lookup(SCOPE, cid),
            )

    def test_caller_cannot_supply_an_attachment_marker(self):
        with self.assertRaises(Invalid):
            self.load(
                append(
                    START,
                    {
                        "role": "user",
                        "content": [
                            {"type": "image", "attachment": 1, "sha256": "whatever"}
                        ],
                    },
                )
            )

    def test_expiry_and_capacity(self):
        now = [1]
        j = CallJournal(clock=lambda: now[0], capacity=1, ttl=1)
        with self.assertRaises(Invalid):
            j.record(SCOPE, self.base, [FN, CU])
        self.assertIsNone(j.lookup(SCOPE, "call_a"))
        j.record(SCOPE, self.base, [FN])
        now[0] = 2
        self.assertIsNone(j.lookup(SCOPE, "call_a"))
        j.record(SCOPE, self.base, [CU])

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI journal")
    def test_durable_short_ttl_and_group_capacity(self):
        from windowbridge.api.ledger import Ledger

        now = [100]
        with TemporaryDirectory() as folder:
            ledger = Ledger(
                Path(folder) / "test.sqlite", clock=lambda: now[0], ttl=1000
            )
            j = CallJournal(ledger=ledger, capacity=1, ttl=2)
            with self.assertRaises(Invalid):
                j.record(SCOPE, self.base, [FN, CU])
            self.assertIsNone(j.lookup(SCOPE, "call_b"))
            j.record(SCOPE, self.base, [FN])
            now[0] = 102
            self.assertIsNone(j.lookup(SCOPE, "call_a"))
            j.record(SCOPE, self.base, [CU])

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI journal")
    def test_durable_metadata_replays_after_restart(self):
        from windowbridge.api.ledger import Ledger

        with TemporaryDirectory() as folder:
            filename = Path(folder) / "agent.sqlite"
            j = CallJournal(ledger=Ledger(filename))
            j.record(SCOPE, self.base, [CU])
            q = append(START, CU, CO)
            h = normalize_history(q, lookup=lambda cid, j=j: j.lookup(SCOPE, cid))
            j.admit(SCOPE, h)
            j = CallJournal(ledger=Ledger(filename))
            self.assertEqual(
                normalize_history(
                    q, lookup=lambda cid, j=j: j.lookup(SCOPE, cid)
                ).digest,
                h.digest,
            )
            self.assertIsNone(j.lookup(("different-owner",), "call_b"))
            self.assertNotIn(b"line two", filename.read_bytes())
            self.assertNotIn(b"Exit 3", filename.read_bytes())
            self.assertConflict(
                lambda: normalize_history(
                    append(START, CU, {**CO, "output": "other"}),
                    lookup=lambda cid, j=j: j.lookup(SCOPE, cid),
                )
            )


if __name__ == "__main__":
    unittest.main()
