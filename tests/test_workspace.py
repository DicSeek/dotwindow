import json
import time
import unittest
from unittest.mock import patch

from windowbridge.children import Threads, choices, command, default, receipt
from windowbridge.workspace import History, QApplication, QInputDialog, QMessageBox, Window


class SubscriptionTests(unittest.TestCase):
    def test_batch_binding(self):
        from windowbridge.workspace import binding_step, pool_request

        s = dict(generation="g", stage="idle", expires=time.time()*1000+60000,
                 sessionBound=False, passes=0)
        self.assertIsNone(binding_step("D", s, set()))
        self.assertIsNotNone(binding_step("D", s, {0}))
        self.assertIn("配对", binding_step("C", dict(s, pairCVersion=1), set()))
        for code in "CDEF":
            self.assertIn("配对", binding_step(code, dict(s, pairVersion=1), set()))
            self.assertIsNone(binding_step(code, dict(s, pairVersion=1, sessionBound=True), set()))
        for stage in ("conversation_reused", "conversation_mismatch", "received",
                      "unknown", "sending", "taken", "unbound"):
            self.assertIsNotNone(binding_step("D", dict(s, stage=stage), set()))
        first = dict(s, stage="answered", passes=1, sessionBound=True, seen=False)
        self.assertIsNotNone(binding_step("D", first, {0}))
        self.assertIsNone(binding_step("D", dict(first, seen=True), {0}))
        self.assertIsNotNone(binding_step("D", dict(first, seen=True), {0,1}))
        done = dict(first, passes=2, seen=True)
        self.assertEqual(binding_step("D", done, {0,1}), "已验证")
        states = {"A":done,"D":s,"Q":{"stage":"unbound"},"R":{"stage":"unbound"}}
        rule = pool_request("ADQR", states, {"R":"error"})
        self.assertIn("尚未订阅：Q。", rule)
        self.assertIn("已有订阅待验证：D。", rule)
        self.assertEqual(pool_request("A", states, {}), "")

    def test_pool_dialog_batch(self):
        from PySide6.QtWidgets import QDialog, QPushButton
        from PySide6.QtCore import QTimer
        app = QApplication.instance() or QApplication([])
        h = History(":memory:")
        self.addCleanup(h.db.close)
        w = Window(h, True)
        self.addCleanup(w.close)
        w.set_pool("AB")
        ready = dict(generation="a", stage="idle", expires=time.time()*1000+60000,
                     sessionBound=True, passes=2)
        state = dict(ready, generation="b", passes=0, sessionBound=False)
        w.states.update(A=ready, B=state)

        def run(dialog):
            start = next(b for b in dialog.findChildren(QPushButton)
                         if b.text().startswith("一键绑定"))
            start.click()
            timer = next(t for t in dialog.findChildren(QTimer) if t.interval()==800)
            for passes in (0,0,1,1,2):
                w.states["A"] = ready.copy()
                w.states["B"] = dict(state, passes=passes, sessionBound=bool(passes))
                timer.timeout.emit()
            start.click()
            timer.timeout.emit()

        with (patch.object(QDialog, "exec", run), patch.object(w, "task") as task,
            patch("windowbridge.workspace.QApplication.clipboard") as clipboard
        ):
            w.manage_pool()
            clipboard.return_value.setText.assert_called_once()
            self.assertEqual([c.args[:2] for c in task.call_args_list], [("B","test")]*2)
        app.processEvents()

    def test_renewal_request(self):
        from windowbridge.workspace import renewal_rule

        for lane in "AZ":
            rule = renewal_rule(lane)
            self.assertIn("bridge.chat." + lane.lower(), rule)
            self.assertIn("省略期限参数", rule)
            self.assertNotIn("ttlMs", rule)
            self.assertIn("不要退订", rule)
            self.assertNotIn("PROJECT_V2", rule)

    def test_expiry_label(self):
        from windowbridge.workspace import subscription_expiry

        self.assertEqual(subscription_expiry({}), "未绑定")
        state = {"generation": "g", "expires": 253402214400000, "nonExpiring": True}
        self.assertEqual(subscription_expiry(state), "无固定到期时间")
        with patch("windowbridge.workspace.time.localtime", side_effect=OSError):
            state = {"generation": "g", "expires": 253402214399999}
            self.assertIn("超出", subscription_expiry(state))
        state = {"generation": "g", "expires": 1700000000000}
        self.assertTrue(subscription_expiry(state).startswith("到期 "))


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

    def test_binding_existing_reference_requires_the_same_handle(self):
        c = self.t.new("g", "existing", self.c["model"], self.c["effort"], pending=True)
        c.update(lane="A", expected_handle="remote-child")
        payload = json.loads(self.t.begin("g", c, "m", "hello").splitlines()[-1])
        self.assertEqual((payload["op"], payload["handle"]), ("resume", "remote-child"))
        self.t.finish("g", "m", json.dumps(dict(self.obj, alias=c["alias"])))
        self.assertNotIn("handle", self.t.all("g")[c["alias"]])
        self.assertEqual(list(self.h.items(c["alias"], "g"))[-1][0], "请求失败")

    def test_project_handle_reserved_before_import_and_on_receipt(self):
        app = QApplication.instance() or QApplication([])
        w = Window(self.h, True)
        self.addCleanup(w.close)
        w.agents.records = {"project": {"handle": "h1"}}
        with self.assertRaises(ValueError):
            w.store.begin("g", dict(self.c, expected_handle="h1"), "m", "hello")
        w.store.begin("g", self.c, "m", "hello")
        w.store.finish("g", "m", json.dumps(self.obj))
        self.assertNotIn("handle", self.t.all("g")[self.c["alias"]])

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
        w.set_pool("AB")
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

    def test_pool_reopen_and_child_routing(self):
        app = QApplication.instance() or QApplication([])
        w = Window(self.h, True)
        self.addCleanup(w.close)
        w.set_pool("CZ")
        state = {
            "stage": "idle",
            "expires": time.time() * 1000 + 60000,
            "passes": 2,
            "sessionBound": True,
        }
        w.apply_state("C", dict(state, generation="c"))
        w.apply_state("Z", dict(state, generation="z"))
        w.busy["C"] = "send"
        w.new()
        w.editor.setPlainText("new child")
        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
            patch.object(w, "task") as task,
        ):
            w.send()
            self.assertEqual(task.call_args.args[:2], ("Z", "send"))
        alias = w.current
        second = Window(self.h, True)
        self.addCleanup(second.close)
        self.assertEqual(second.lanes, "CZ")
        second.apply_state("Z", dict(state, generation="z"))
        second.apply_state("C", dict(state, generation="c"))
        second.select(alias)
        self.assertEqual(second.lane(), "Z")
        second.apply_state("C", dict(state, generation="c2"))
        self.assertEqual(second.current, alias)
        second.set_pool("C")
        self.assertNotIn(alias, second.chats)
        self.assertFalse(second.available("Z"))
        self.assertTrue(second.available("C"))
        self.assertIn(alias, self.t.all("z"))
        app.processEvents()

    def test_two_children_on_one_parent_keep_their_own_references_across_reopen(self):
        app = QApplication.instance() or QApplication([])
        w = Window(self.h, True)
        self.addCleanup(w.close)
        state = dict(stage="idle", expires=time.time() * 1000 + 60_000,
                     passes=2, sessionBound=True)
        lane = "A"
        gen = "parent-A"
        w.apply_state(lane, dict(state, generation=gen))
        aliases = {}
        with (
            patch.object(w, "task") as task,
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
            patch("windowbridge.workspace.request") as remote,
        ):
            for channel, model in (("A-01", "gpt-6.2-astra"), ("A-02", "gpt-5.5")):
                w.new()
                w.child_lane.setCurrentIndex(w.child_lane.findData(lane))
                w.model.setCurrentText(model)
                handle = "fixture-child-" + channel
                if channel == "A-02":
                    with patch.object(QInputDialog, "getText", return_value=(handle, True)):
                        w.child_ref.click()
                w.editor.setPlainText("fixture question " + channel)
                w.send()
                self.assertEqual(task.call_args.args[:2], (lane, "send"))
                task.call_args.args[2]()
                outbound = remote.call_args.kwargs
                payload = json.loads(outbound["text"].splitlines()[-1])
                self.assertEqual(payload["model"], model)
                self.assertEqual((payload["op"], payload["handle"]),
                                 ("create", "") if channel == "A-01" else ("resume", handle))
                aliases[channel] = payload["alias"]
                answer = json.dumps(dict(alias=payload["alias"], mid=outbound["mid"], ok=True,
                                         handle=handle, model=model,
                                         reasoning_effort=payload["reasoning_effort"], reply=channel))
                w.apply_state(lane, dict(state, generation=gen, mid=outbound["mid"],
                                         stage="answered", kind="send", answer=answer, seen=False))
                w.apply_state(lane, dict(state, generation=gen))

            reopened = Window(self.h, True)
            self.addCleanup(reopened.close)
            with patch.object(reopened, "task") as resumed:
                reopened.apply_state(lane, dict(state, generation=gen))
                for channel, alias in aliases.items():
                    self.assertEqual(reopened.chats[alias]["channel"], channel)
                    self.assertEqual(list(self.h.items(alias, gen))[-1], ("Dot", channel))
                    reopened.select(alias)
                    reopened.editor.setPlainText("fixture follow-up")
                    reopened.send()
                    self.assertEqual(resumed.call_args.args[:2], (lane, "send"))
                    resumed.call_args.args[2]()
                    payload = json.loads(remote.call_args.kwargs["text"].splitlines()[-1])
                    self.assertEqual((payload["op"], payload["handle"]),
                                     ("resume", "fixture-child-" + channel))
        app.processEvents()

    def test_batch_uses_one_parent_and_stops_on_duplicate_receipt(self):
        from PySide6.QtWidgets import QDialog
        from windowbridge.composer import Picker

        app = QApplication.instance() or QApplication([])
        w = Window(self.h, True)
        self.addCleanup(w.close)
        state = dict(stage="idle", generation="parent", passes=2, sessionBound=True,
                     expires=time.time() * 1000 + 60_000)
        w.apply_state("A", state)
        w.editor.setPlainText("keep this draft")
        sends = []

        def configure(dialog):
            models = [p for p in dialog.findChildren(Picker) if p.is_model]
            self.assertEqual(len(models), 3)
            from PySide6.QtWidgets import QPushButton
            next(b for b in dialog.findChildren(QPushButton) if b.text() == "添加助手").click()
            models[1].setCurrentText("gpt-5.5")
            models[2].setCurrentText("gpt-6.2-astra")
            return QDialog.Accepted

        def task(lane, op, fn):
            if op == "send":
                sends.append(fn())
                w.busy[lane] = op

        with (patch.object(QDialog, "exec", configure),
              patch.object(w, "task", side_effect=task),
              patch("windowbridge.workspace.request", side_effect=lambda lane, op, **kw: kw),
              patch.object(QMessageBox, "information")):
            w.batch_button.click()
            for index, expected in enumerate(("gpt-6-luna", "gpt-5.5", "gpt-6.2-astra")):
                w.pump_child_batch()
                self.assertEqual(len(sends), index + 1)
                outbound = sends[index]
                mid = outbound["mid"]
                payload = json.loads(outbound["text"].splitlines()[-1])
                self.assertEqual((payload["op"], payload["model"]), ("create", expected))
                alias = payload["alias"]
                self.assertEqual(w.chats[alias]["channel"], f"A-0{index+1}")
                w.busy.pop("A")
                answer = json.dumps(dict(alias=alias, mid=mid, ok=True, model=expected,
                                         reasoning_effort=payload["reasoning_effort"],
                                         handle="first" if index == 0 else "second", reply="ready"))
                receipt_state = dict(state, stage="answered", mid=mid, kind="send", seen=False,
                                     answer=answer)
                w.apply_state("A", receipt_state)
                w.pump_child_batch()
                self.assertEqual(len(sends), index + 1)
                w.apply_state("A", dict(receipt_state, seen=True))
                w.pump_child_batch()
            self.assertIsNone(w.child_batch)
            self.assertEqual(len(sends), 3)
            self.assertEqual(w.editor.toPlainText(), "keep this draft")
            self.assertNotIn("handle", w.chats[alias])
            self.assertEqual({c["channel"]: c.get("handle") for c in w.chats.values()},
                             {"A-01": "first", "A-02": "second", "A-03": None})
        app.processEvents()
