import json
import time
import unittest
from unittest.mock import patch

from windowbridge.children import Threads, choices, command, default, receipt
from windowbridge.workspace import History, QApplication, QMessageBox, Window


class ChildTests(unittest.TestCase):
    def setUp(self):
        self.h = History(":memory:")
        self.addCleanup(self.h.db.close)
        self.t = Threads(self.h)
        self.c = self.t.new("g", "试验", "gpt-6.2-astra", "low")
        self.obj = {
            "alias": self.c["alias"],
            "mid": "m",
            "ok": True,
            "handle": "h1",
            "model": self.c["model"],
            "reasoning_effort": "low",
            "reply": "hello",
        }

    def test_matrix(self):
        self.assertEqual(default("gpt-6-sol"), "medium")
        self.assertEqual(default("gpt-6.2-astra"), "low")
        self.assertEqual(choices("gpt-5.5")[-1], "xhigh")
        self.assertEqual(choices("gpt-6-luna")[-1], "max")
        with self.assertRaises(ValueError):
            command(dict(self.c, effort="persistent"), "m", "test")
        with self.assertRaises(ValueError):
            command(self.c, "m", "窗" * 4000)

    def test_reopen_resume_and_deduplicate(self):
        payload = self.t.begin("g", self.c, "m", "hello")
        self.assertEqual(json.loads(payload.splitlines()[-1])["op"], "create")
        self.assertIsNone(self.t.finish("other", "m", json.dumps(self.obj)))
        for _ in range(2):
            self.t.finish("g", "m", json.dumps(self.obj))
        c = Threads(self.h).all("g")[self.c["alias"]]
        self.assertEqual(len(list(self.h.items(c["alias"], "g"))), 2)
        self.assertEqual(self.t.all("other"), {})
        data = json.loads(command(c, "m2", "next").splitlines()[-1])
        self.assertEqual((data["op"], data["handle"]), ("resume", "h1"))

    def test_invalid_receipts(self):
        for fields in [
            {"alias": "x"},
            {"mid": "z"},
            {"ok": False},
            {"model": "wrong"},
            {"handle": ""},
            {"reasoning_effort": "high"},
            {"reply": ""},
        ]:
            with self.assertRaises(ValueError):
                receipt(self.c, "m", json.dumps({**self.obj, **fields}))
        with self.assertRaises(ValueError):
            receipt(dict(self.c, handle="old"), "m", json.dumps(self.obj))

    def test_refuse_reused_reference(self):
        self.t.begin("g", self.c, "m", "hello")
        self.t.finish("g", "m", json.dumps(self.obj))
        c = self.t.new("g", "two", "gpt-6.2-astra", "low")
        self.t.begin("g", c, "n", "hello")
        self.t.finish("g", "n", json.dumps(dict(self.obj, mid="n", alias=c["alias"])))
        self.assertNotIn("handle", self.t.all("g")[c["alias"]])

    def test_widgets(self):
        app = QApplication.instance() or QApplication([])
        w = Window(self.h, True)
        self.addCleanup(w.close)
        for lane in "AB":
            w.apply_state(
                lane,
                {
                    "generation": "g",
                    "sessionBound": True,
                    "stage": "idle",
                    "passes": 2,
                    "expires": time.time() * 1000 + 60000,
                },
            )
        w.toggle()
        self.assertTrue(w.side.isHidden())
        w.toggle()
        w.new()
        w.editor.setPlainText("草稿")
        w.select("B")
        self.assertEqual(w.editor.toPlainText(), "")
        w.new()
        self.assertEqual(w.editor.toPlainText(), "草稿")
        self.assertTrue(w.go.isEnabled())
        w.model.setCurrentText("gpt-5.5")
        self.assertEqual(w.level.count(), 4)
        self.assertEqual(w.level.currentData(), "medium")
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
            patch.object(w, "task") as task,
        ):
            w.send()
            self.assertEqual(task.call_args.args[:2], ("A", "send"))
            self.assertEqual(w.chats[w.current]["model"], "gpt-5.5")
            self.assertTrue(w.model.isHidden())
        w.search.setText("草稿")
        self.assertEqual(w.list.count(), 1)
        app.processEvents()
