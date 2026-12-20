import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from windowbridge.agents import QFileDialog
from windowbridge.project_tools import project
from windowbridge.workspace import History, QApplication, Window


class DotTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.history = History(":memory:")
        self.addCleanup(self.history.db.close)
        self.owner = Window(self.history, True)
        self.addCleanup(self.owner.close)
        self.hub = self.owner.agents
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.task = self.enterContext(patch.object(self.owner, "task"))
        for lane in "AB":
            self.owner.states[lane] = {
                "generation": "g",
                "passes": 2,
                "sessionBound": True,
                "stage": "idle",
                "expires": time.time() * 1000 + 60000,
            }
        (Path(self.folder) / "test.txt").write_text("example")

    def create(self):
        with patch.object(
            QFileDialog, "getExistingDirectory", return_value=self.folder
        ):
            self.hub.create()
        win = list(self.hub.windows.values())[-1]
        self.addCleanup(win.close)
        return win

    def send(self, w):
        if not w.editor.toPlainText():
            w.editor.setPlainText("sample")
        with patch.object(w, "approve", return_value=True):
            w.send()
        self.assertTrue(w.proc)
        return json.loads(w.job[1].splitlines()[-1])

    def answer(self, w, handle, reply):
        mid = w.job[0]
        raw = json.dumps(
            {
                "mid": mid,
                "alias": w.data["alias"],
                "model": "gpt-6-luna",
                "reasoning_effort": "low",
                "ok": True,
                "handle": handle,
                "reply": reply,
            }
        )
        self.owner.apply_state(
            "A",
            dict(
                self.owner.states["A"],
                stage="answered",
                seen=False,
                kind="send",
                mid=mid,
                answer=raw,
            ),
        )
        self.owner.states["A"]["seen"] = True

    def test_queue_and_resume(self):
        a, b = self.create(), self.create()
        first = self.send(a)
        self.assertEqual(first["model"], "gpt-6-luna")
        self.assertEqual(first["reasoning_effort"], "low")
        self.assertIn("test.txt", first["message"])
        self.assertIn("example", first["message"])
        self.assertNotIn(self.folder, first["message"])
        self.assertEqual(self.task.call_args.args[:2], ("A", "send"))
        self.owner.busy["A"] = "send"
        self.send(b)
        self.assertEqual(self.hub.queue, [b.current])
        self.owner.busy.clear()
        self.answer(a, "one", '{"op":"read","path":"test.txt"}')
        self.hub.pump()
        self.answer(b, "two", "ok")
        self.assertEqual(b.data["handle"], "two")
        self.assertFalse(a.editor.toPlainText())
        a.editor.setPlainText("continue")
        resumed = self.send(a)
        self.assertEqual(resumed["handle"], "one")
        self.assertEqual(resumed["op"], "resume")
        self.answer(a, "two", "wrong")
        self.assertIn("引用", a.status.text())
        self.assertEqual(a.data["handle"], "one")

    def test_cancel_and_offline(self):
        w = self.create()
        self.owner.busy["A"] = "send"
        self.send(w)
        w.cancel()
        self.assertEqual(self.hub.queue, [])
        self.owner.states.clear()
        w.send()
        self.assertFalse(w.proc)
        self.task.assert_not_called()

    def test_reviewed_edits(self):
        def act(op, allow=True, **kwargs):
            return project(self.folder, dict(op=op, **kwargs), allow, lambda *_: True)

        for path in ("../test.txt", ".env", "a:b", "/root", "credentials.json"):
            with self.assertRaises(ValueError):
                act("read", path=path)
        with self.assertRaises(ValueError):
            act("create", False, path="new.txt", new="hi")
        act("create", path="new.txt", new="hi")
        act("replace", path="new.txt", old="hi", new="ok")
        self.assertIn("ok", act("read", path="new.txt"))
