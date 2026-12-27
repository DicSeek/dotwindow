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
                "model": w.data["model"],
                "reasoning_effort": w.data["effort"],
                "ok": True,
                "handle": handle,
                "reply": reply,
            }
        )
        lane = w.data.get("lane", "A")
        self.owner.apply_state(
            lane,
            dict(
                self.owner.states[lane],
                stage="answered",
                seen=False,
                kind="send",
                mid=mid,
                answer=raw,
            ),
        )
        self.owner.states[lane]["seen"] = True

    def test_dynamic_pool(self):
        w = self.create()
        self.owner.set_pool("BCZ")
        self.assertEqual(w.channel.findData("A"), -1)
        self.assertEqual(w.channel.findData("Z"), 3)
        b = self.owner.states["B"]
        self.owner.apply_state("Z", dict(b, generation="z"))
        self.owner.apply_state("C", dict(b, generation="c", passes=1))
        self.owner.busy["B"] = "send"
        self.send(w)
        self.assertEqual(self.task.call_args.args[:2], ("Z", "send"))
        with self.assertRaises(ValueError):
            self.owner.set_pool("B")
        self.owner.states["Z"]["expires"] = 0
        self.assertEqual(w.pick_lane(), "Z")
        self.assertEqual(self.owner.best_lane(), "B")
        self.assertFalse(self.owner.available("C"))
        self.assertFalse(self.owner.available("Z"))

    def test_batch_creates_local_windows_only(self):
        with patch.object(
            QFileDialog, "getExistingDirectory", return_value=self.folder
        ):
            self.hub.create(3)
        for w in self.hub.windows.values():
            self.addCleanup(w.close)
            self.assertEqual(w.data["mode"], "read-only")
        self.assertEqual(len({w.data["alias"] for w in self.hub.windows.values()}), 3)
        self.task.assert_not_called()

    def test_cancel_before_binding(self):
        w = self.create()
        w.editor.setPlainText("test")
        with patch.object(w, "approve", return_value=False):
            w.send()
        self.assertNotIn("generation", w.data)
        self.assertEqual(w.channel.currentData(), "")

    def test_queue_and_resume(self):
        a, b = self.create(), self.create()
        first = self.send(a)
        self.assertEqual(first["model"], "Dot 默认")
        self.assertEqual(first["reasoning_effort"], "low")
        self.assertIn("test.txt", first["message"])
        self.assertIn("example", first["message"])
        self.assertNotIn(self.folder, first["message"])
        self.assertEqual(self.task.call_args.args[:2], ("A", "send"))
        self.owner.busy["A"] = "send"
        b.channel.setCurrentIndex(b.channel.findData("A"))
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
        w.channel.setCurrentIndex(w.channel.findData("A"))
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

    def authorize(self, w):
        with patch.object(w, "approve", return_value=True) as consent:
            w.mode.setCurrentIndex(2)
        consent.assert_not_called()
        w.include.setChecked(False)
        w.editor.setPlainText("test")
        with patch.object(w, "approve", side_effect=AssertionError):
            w.send()
        self.assertTrue(w.proc)

    def test_parallel(self):
        self.owner.set_pool("AB")
        for lane in "AB":
            self.owner.apply_state(
                lane,
                {
                    "stage": "idle",
                    "sessionBound": True,
                    "generation": "g",
                    "passes": 2,
                    "expires": time.time() * 1000 + 60000,
                },
            )
        a, b = self.create(), self.create()
        self.authorize(a)
        self.owner.busy["A"] = "send"
        self.authorize(b)
        self.assertEqual([c.args[0] for c in self.task.call_args_list], ["A", "B"])
        self.assertEqual(self.hub.queue, [])
        self.assertFalse(self.hub.receive("g", b.job[0], "{}", "A"))
        self.owner.busy.clear()
        msg = json.dumps({"op": "read", "path": "test.txt", "step": a.session.step})
        self.answer(a, "h1", msg)
        self.assertTrue(a.proc)
        self.assertIn("example", a.job[1])
        self.hub.pump()
        self.assertEqual(self.task.call_args.args[:2], ("A", "send"))
        self.assertEqual(self.hub.records[a.current]["mode"], "read-only")
        self.answer(b, "h2", "done")
        self.assertFalse(b.proc)
        write = json.dumps(
            {"op": "create", "path": "out.txt", "new": "hello", "step": a.session.step}
        )
        self.answer(a, "h1", write)
        self.assertEqual((Path(self.folder) / "out.txt").read_text(), "hello")
        self.hub.pump()
        self.answer(a, "h1", "done")
        self.assertFalse(a.proc)
        key = a.current
        a.close()
        self.hub.open(key)
        reopened = self.hub.windows[key]
        self.addCleanup(reopened.close)
        self.assertIsNone(reopened.session)
        self.assertEqual(reopened.mode.currentData(), "read-only")

    def test_revoke_and_replay(self):
        w = self.create()
        self.authorize(w)
        action = json.dumps(
            {"op": "create", "path": "no.txt", "new": "no", "step": w.session.step}
        )
        w.cancel()
        self.answer(w, "h1", action)
        self.assertFalse((Path(self.folder) / "no.txt").exists())
        self.assertIsNone(w.session)
        self.authorize(w)
        self.answer(w, "h1", action)
        self.assertFalse((Path(self.folder) / "no.txt").exists())
        self.assertFalse(w.proc)
        self.assertIn("步骤", w.status.text())

    def test_deny_unknown_check(self):
        w = self.create()
        self.authorize(w)
        with patch.object(w, "run_check") as run:
            self.answer(
                w,
                "h",
                json.dumps({"op": "check", "name": "echo hi", "step": w.session.step}),
            )
            run.assert_not_called()
        self.assertFalse(w.proc)

    def test_check_output_resumes_same_window(self):
        w = self.create()
        self.authorize(w)
        (Path(self.folder) / "test_sample.py").write_text(
            "import unittest\nfrom pathlib import Path\n"
            "class Test(unittest.TestCase):\n"
            "    def test_file(self): self.assertEqual(Path('test.txt').read_text(), 'example')\n"
        )
        with patch.object(w, "approve", side_effect=AssertionError):
            self.answer(
                w,
                "h1",
                json.dumps(
                    {"op": "check", "name": "python unittest", "step": w.session.step}
                ),
            )
            deadline = time.monotonic() + 20
            while w.check and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
        self.assertIsNone(w.check)
        payload = json.loads(w.job[1].splitlines()[-1])
        self.assertEqual(payload["handle"], "h1")
        self.assertIn("检查退出码 0", payload["message"])
        self.assertIn("Ran 1 test", payload["message"])

    def test_switch_back_revokes_access(self):
        w = self.create()
        with patch.object(w, "approve", side_effect=AssertionError):
            w.mode.setCurrentIndex(2)
            self.assertIsNotNone(w.session)
            w.mode.setCurrentIndex(0)
        self.assertIsNone(w.session)
        self.assertEqual(w.mode.currentData(), "read-only")

    def test_persistent_models(self):
        from windowbridge.children import MODELS

        w = self.create()
        w.persistent.click()
        for model in MODELS:
            w.model.setCurrentText(model)
            self.assertTrue(w.model.isEnabled())
            self.assertTrue(w.level.isEnabled())
            self.assertEqual(w.level.findData("persistent"), -1)
            w.level.setCurrentIndex(w.level.findData("high"))
            w.persistent.click()
            w.persistent.click()
            self.assertEqual(
                (w.model.currentText(), w.level.currentData()), (model, "high")
            )

    def test_persistent(self):
        w = self.create()
        w.model.setCurrentText("gpt-5.5")
        w.level.setCurrentIndex(w.level.findData("high"))
        w.persistent.click()
        req = self.send(w)
        self.assertEqual((req["model"], req["reasoning_effort"]), ("gpt-5.5", "high"))
        self.assertFalse(w.persistent.isEnabled())
        with patch.object(w, "approve", side_effect=AssertionError):
            for result, flag in [("分析", "MORE"), ("结果", "DONE"), ("复核", "DONE")]:
                self.answer(w, "h1", result + "\n" + w.run.marker + flag)
                if w.run:
                    self.hub.pump()
                    req = json.loads(w.job[1].splitlines()[-1])
                    self.assertEqual(
                        (
                            req["op"],
                            req["handle"],
                            req["model"],
                            req["reasoning_effort"],
                        ),
                        ("resume", "h1", "gpt-5.5", "high"),
                    )
        self.assertFalse(w.proc)
        self.assertIn("复核完成", w.status.text())
        key = w.current
        w.close()
        self.hub.open(key)
        w = self.hub.windows[key]
        self.addCleanup(w.close)
        self.assertTrue(w.persistent.isChecked())
        self.assertTrue(w.persistent.isEnabled())
        w.persistent.click()
        self.assertNotIn("Persistent", self.send(w)["message"])

    def test_persistent_stop(self):
        w = self.create()
        w.persistent.click()
        self.send(w)
        marker = w.run.marker
        w.cancel()
        self.answer(w, "h1", "progress\n" + marker + "MORE")
        self.assertFalse(w.proc)
        self.assertEqual(
            [c.args[1] for c in self.task.call_args_list if c.args[1] == "send"],
            ["send"],
        )

    def test_persistent_limits(self):
        from windowbridge.persistent import PersistentRun

        run = PersistentRun()
        run.prompt("first", False)
        self.assertTrue(run.advance("progress\nDOT_first_MORE")[0])
        run.prompt("second", False)
        self.assertIsNone(run.advance("progress\nDOT_second_MORE")[0])
        self.assertIsNone(run.advance("changed\nDOT_first_MORE")[0])
        run.round = run.limit
        self.assertIsNone(run.advance("changed\nDOT_second_MORE")[0])

    def test_persistent_project(self):
        w = self.create()
        w.persistent.click()
        self.authorize(w)
        self.answer(
            w,
            "h1",
            json.dumps({"op": "read", "path": "test.txt", "step": w.session.step}),
        )
        self.hub.pump()
        self.assertEqual(w.run.round, 2)
        self.assertEqual(w.session.remaining, 23)
        self.answer(w, "h1", "需决定\n" + w.run.marker + "BLOCKED")
        self.assertFalse(w.proc)
        self.assertIn("等待用户", w.status.text())

    def test_per_agent_model(self):
        w, other = self.create(), self.create()
        w.model.setCurrentText("gpt-6.3-astra")
        self.assertTrue(w.model.model().item(w.model.currentIndex()).isEnabled())
        self.assertGreaterEqual(w.level.findData("ultra"), 0)
        w.level.setCurrentIndex(w.level.findData("ultra"))
        self.assertEqual(other.model.currentText(), "Dot 默认")
        self.assertEqual(other.level.currentData(), "low")
        req = self.send(w)
        self.assertEqual(
            (req["model"], req["reasoning_effort"]), ("gpt-6.3-astra", "ultra")
        )
        self.answer(w, "h1", "ok")
        key = w.current
        w.close()
        self.hub.open(key)
        w = self.hub.windows[key]
        self.addCleanup(w.close)
        self.assertEqual(w.model.currentText(), "gpt-6.3-astra")
        self.assertEqual(w.level.currentData(), "ultra")
        self.assertFalse(w.model.isEnabled())
        self.assertFalse(w.level.isEnabled())
        self.assertEqual(self.send(w)["model"], "gpt-6.3-astra")
        other.model.setCurrentText("gpt-5.5")
        self.assertEqual(other.level.count(), 4)
