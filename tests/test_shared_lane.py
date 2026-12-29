"""Offline UI and transport-order tests for two chats sharing a channel."""

import json
import sqlite3
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from windowbridge.workspace import History, QApplication, QMessageBox, Window


class SharedChannelTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        # These synthetic rows never leave SQLite memory; no Windows profile is required.
        self.enterContext(
            patch(
                "windowbridge.protect._transform",
                side_effect=lambda data, decrypt: data,
            )
        )
        self.h = History(":memory:")
        self.addCleanup(self.h.db.close)
        self.w = self.make_window()
        self.base = {
            "lane": "A",
            "generation": "fixture-gen",
            "passes": 2,
            "sessionBound": True,
            "expires": time.time() * 1000 + 60_000,
            "cancelVersion": 1,
            "stage": "idle",
        }
        self.w.apply_state("A", self.state())
        self.c1, self.m1 = self.add_chat("first")
        self.c2, self.m2 = self.add_chat("second", pending=False)
        self.w.sync_chats("A", self.base["generation"])
        self.remote = self.enterContext(patch("windowbridge.workspace.request"))
        self.agent_remote = self.enterContext(patch("windowbridge.agents.request"))

    def make_window(self):
        w = Window(self.h, True)
        self.addCleanup(w.close)
        return w

    def state(self, **fields):
        return {**self.base, **fields}

    def add_chat(self, title, *, pending=True):
        gen = self.base["generation"]
        c = self.w.store.new(gen, title, "gpt-6.2-astra", "ultra", pending=True)
        c.update(lane="A", handle="fixture-" + title)
        mid = str(uuid4())
        if pending:
            self.w.store.begin(gen, c, mid, title + " message")
        else:
            self.w.store.save(gen, c)
            self.h.add(c["alias"], gen, mid, "我", title + " message")
        return c, mid

    def status(self, stage, mid, **fields):
        return self.state(stage=stage, mid=mid, kind="send", **fields)

    def items(self, chat):
        return list(self.h.items(chat["alias"], self.base["generation"]))

    def use_queued_task(self, w):
        """Hold worker results until the test explicitly delivers them."""

        def queue(lane, op, fn):
            if w.busy.get(lane) not in (None, "poll"):
                return
            ticket = uuid4()
            w.busy[lane] = op
            w.tickets[lane] = ticket
            w.update_controls()
            return ticket

        return self.enterContext(patch.object(w, "task", side_effect=queue))

    def send_result(self, state, op="poll"):
        ticket = uuid4()
        self.w.busy["A"] = op
        self.w.tickets["A"] = ticket
        self.w.on_result("A", ticket, state)

    def test_repeated_seen_polls_do_not_reload_chat_metadata(self):
        self.w.select(self.c2["alias"])
        self.w.editor.setPlainText("keep this draft")
        with (patch.object(self.w.store, "all", wraps=self.w.store.all) as read,
              patch.object(self.w.store, "recover", wraps=self.w.store.recover) as recover):
            for _ in range(8):
                self.w.apply_state("A", self.status("answered", self.m2, seen=True))
            read.assert_not_called()
            recover.assert_not_called()
        self.assertEqual(self.w.current, self.c2["alias"])
        self.assertEqual(self.w.editor.toPlainText(), "keep this draft")

    def test_reenabling_api_lane_after_a_failed_reload_retries_even_with_same_binding(self):
        self.w.configure_api_lanes(("A",))
        self.w.set_pool("B")
        self.assertNotIn("A", self.w._loaded_bindings)
        self.assertNotIn(self.c2["alias"], self.w.chats)
        with patch.object(self.w.store, "all", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                self.w.set_pool("AB")
        self.send_result(self.state())
        self.assertIn(self.c2["alias"], self.w.chats)
        with patch.object(self.w.store, "all") as read:
            self.send_result(self.state())
            read.assert_not_called()

    def test_identical_generation_names_do_not_move_chats_between_lanes(self):
        self.w.set_pool("AB")
        gen = self.base["generation"]
        other = self.w.store.new(gen, "on B", "Dot 默认", "low", pending=True)
        other["lane"] = "B"
        self.w.store.save(gen, other)
        self.w.apply_state("B", self.state(lane="B"))
        self.w.sync_chats("A", gen)
        self.assertEqual(self.w.chats[other["alias"]]["lane"], "B")
        self.w.select(self.c1["alias"])
        self.w.editor.setPlainText("original draft")
        self.w.apply_state("B", self.state(lane="B", generation="other"))
        self.assertEqual(self.w.lane(), "A")
        self.assertEqual(self.w.editor.toPlainText(), "original draft")
        self.assertNotIn(other["alias"], self.w.chats)

    def test_temporarily_failed_chat_read_retries_same_generation_even_when_idle(self):
        child = self.w.store.new("next", "next child", "Dot 默认", "low")
        with patch.object(self.w.store, "all", side_effect=sqlite3.OperationalError):
            self.send_result(self.state(generation="next"))
        self.assertIn("A", self.w.errors)
        self.send_result(self.state(generation="next"))
        self.assertNotIn("A", self.w.errors)
        self.assertIn(child["alias"], self.w.chats)
        self.assertNotIn(self.c1["alias"], self.w.chats)

    def queue_second_chat(self):
        w = self.w
        w.apply_state("A", self.status("taken", self.m1))
        w.select(self.c2["alias"])
        w.editor.setPlainText("queued question")
        with patch("windowbridge.workspace.QMessageBox.question", return_value=QMessageBox.Yes):
            w.send()
        self.assertTrue(w.editor.isReadOnly())
        self.assertFalse(w.go.isEnabled())
        self.assertEqual(w.stop.text(), "取消排队")
        self.assertEqual(list(w.chat_queue), [self.c2["alias"]])

    def test_cancel_chat_queue_keeps_draft_and_other_turn(self):
        self.use_queued_task(self.w)
        self.queue_second_chat()
        self.w.stop.click()
        self.assertFalse(self.w.chat_queue)
        self.assertFalse(self.w.editor.isReadOnly())
        self.assertEqual(self.w.editor.toPlainText(), "queued question")
        self.assertEqual(self.w.turns["A"].mid, self.m1)
        self.assertFalse(self.w.stopping)
        self.remote.assert_not_called()

    def test_queued_resume_is_delivered_once_after_ack_in_background(self):
        w = self.w
        task = self.use_queued_task(w)
        self.queue_second_chat()
        w.select(self.c1["alias"])
        w.editor.setPlainText("independent draft")
        w.pump_chat_queue()
        task.assert_not_called()
        w.apply_state("A", self.status("answered", self.m1, seen=True))
        w.pump_chat_queue()
        w.pump_chat_queue()
        task.assert_called_once()
        self.assertEqual(task.call_args.args[:2], ("A", "send"))
        task.call_args.args[2]()
        payload = json.loads(self.remote.call_args.kwargs["text"].splitlines()[-1])
        self.assertEqual(payload["handle"], self.c2["handle"])
        self.assertEqual(payload["message"], "queued question")
        self.assertEqual(w.editor.toPlainText(), "independent draft")
        self.assertEqual(self.items(self.c2)[-1], ("我", "queued question"))
        self.assertFalse(w.chat_queue)

    def test_new_message_cannot_overtake_queue_during_ack(self):
        w = self.w
        task = self.use_queued_task(w)
        self.queue_second_chat()
        w.apply_state("A", self.status("answered", self.m1, seen=True))
        w.select(self.c1["alias"])
        w.editor.setPlainText("another turn")
        with patch("windowbridge.workspace.QMessageBox.question", return_value=QMessageBox.Yes):
            w.send()
        task.assert_not_called()
        self.assertEqual(list(w.chat_queue), [self.c2["alias"], self.c1["alias"]])
        w.pump_chat_queue()
        self.assertEqual(w.turns["A"].key, self.c2["alias"])
        self.assertEqual(list(w.chat_queue), [self.c1["alias"]])

    def test_new_binding_cannot_receive_old_queue(self):
        task = self.use_queued_task(self.w)
        self.queue_second_chat()
        self.w.apply_state("A", self.state(generation="replacement"))
        self.w.pump_chat_queue()
        self.assertFalse(self.w.chat_queue)
        self.assertFalse(self.w.editor.toPlainText())
        task.assert_not_called()

    def test_resume_queue_rejects_changed_reference(self):
        task = self.use_queued_task(self.w)
        self.queue_second_chat()
        self.w.chats[self.c2["alias"]]["handle"] = "changed"
        with patch("windowbridge.workspace.QMessageBox.warning") as warning:
            self.w.pump_chat_queue()
            warning.assert_called_once()
        self.assertFalse(self.w.chat_queue)
        self.assertEqual(self.w.editor.toPlainText(), "queued question")
        task.assert_not_called()

    def test_only_current_owner_has_stop_on_shared_channel(self):
        w = self.w
        self.use_queued_task(w)
        first, second = self.c1["alias"], self.c2["alias"]
        w.apply_state("A", self.status("taken", self.m1))
        w.select(second)
        self.assertTrue(w.stop.isHidden())
        self.assertFalse(w.stop_turn("A", second, self.m1))
        self.assertFalse(w.stop_turn("A", first, self.m2))
        self.remote.assert_not_called()
        w.select(first)
        self.assertFalse(w.stop.isHidden())
        self.assertTrue(w.stop_turn("A", first, self.m1))
        self.assertTrue(w.stop_requested("A", first, self.m1))
        self.assertFalse(w.stop_requested("A", second, self.m2))

    def test_restart_recovers_true_owner_not_current_selection(self):
        replacement = self.make_window()
        replacement.sync_chats("A", self.base["generation"])
        replacement.select(self.c2["alias"])
        replacement.apply_state("A", self.status("received", self.m1))
        replacement.update_controls()
        self.assertTrue(replacement.stop.isHidden())
        replacement.select(self.c1["alias"])
        self.assertFalse(replacement.stop.isHidden())
        self.assertEqual(replacement.turns["A"].key, self.c1["alias"])
        self.remote.assert_not_called()

    def test_unmapped_or_legacy_turn_never_gets_destructive_fallback(self):
        w = self.w
        task = self.use_queued_task(w)
        w.apply_state("A", self.status("taken", self.m1, cancelVersion=0))
        w.select(self.c1["alias"])
        with (
            patch("windowbridge.workspace.QMessageBox.information"),
            patch("windowbridge.workspace.QMessageBox.warning"),
        ):
            self.assertFalse(w.stop_turn("A", self.c1["alias"], self.m1))
        w.select("A")
        foreign = str(uuid4())
        w.apply_state("A", self.status("received", foreign))
        self.assertTrue(w.stop.isHidden())
        self.assertFalse(w.stop_turn("A", "A", foreign))
        self.assertFalse(
            any(
                c.args[1] in ("remove", "reset_test", "cancel")
                for c in task.call_args_list
            )
        )
        self.remote.assert_not_called()

    def test_terminal_status_is_local_idempotent_history_not_data_loss(self):
        w = self.w
        first, second = self.c1["alias"], self.c2["alias"]
        w.select(second)
        w.editor.setPlainText("unsent draft")
        for stage in ("rejected", "timed_out", "cancelled"):
            with self.subTest(stage=stage):
                if stage == "rejected":
                    chat, mid = self.c1, self.m1
                else:
                    chat, mid = self.add_chat(stage)
                    w.sync_chats("A", self.base["generation"])
                w.apply_state("A", self.status("taken", mid))
                self.assertFalse(w.available("A"))
                w.apply_state("A", self.status(stage, mid))
                self.assertTrue(w.available("A"))
                after = self.items(chat)
                self.assertEqual(len(after), 2)
                self.assertEqual(after[0][0], "我")
                w.apply_state("A", self.status(stage, mid))
                self.assertEqual(self.items(chat), after)
                self.assertEqual(self.items(self.c2), [("我", "second message")])
                self.assertEqual(w.editor.toPlainText(), "unsent draft")
        w.select(first)
        self.assertTrue(w.stop.isHidden())

    def test_restart_reconciles_persisted_stop_only_on_exact_mid(self):
        first = self.c1["alias"]
        self.w.apply_state("A", self.status("taken", self.m1))
        original_task = self.use_queued_task(self.w)
        self.assertTrue(self.w.stop_turn("A", first, self.m1))
        self.assertEqual(original_task.call_args.args[1], "cancel")

        replacement = self.make_window()
        replacement_task = self.use_queued_task(replacement)
        self.assertTrue(replacement.stop_requested("A", first, self.m1))
        replacement.apply_state("A", self.status("taken", self.m1))
        self.assertEqual(replacement_task.call_args.args[1], "cancel")
        self.assertFalse(replacement.stop.isVisible())
        replacement.apply_state("A", self.status("cancelled", self.m1))
        self.assertFalse(replacement.stop_requested("A", first, self.m1))
        replacement.busy.clear()

        next_chat, next_mid = self.add_chat("next")
        replacement.sync_chats("A", self.base["generation"])
        replacement.apply_state("A", self.status("taken", next_mid))
        self.assertEqual(replacement.turns["A"].key, next_chat["alias"])
        self.assertEqual(replacement_task.call_count, 1)

    def test_foreign_unread_response_is_neither_displayed_nor_acknowledged(self):
        task = self.use_queued_task(self.w)
        foreign = str(uuid4())
        self.w.select(self.c2["alias"])
        self.w.apply_state(
            "A", self.status("answered", foreign, seen=False, answer="foreign response")
        )
        self.assertEqual(self.items(self.c2), [("我", "second message")])
        self.assertEqual(list(self.h.items("A", self.base["generation"])), [])
        self.assertFalse(self.w.available("A"))
        task.assert_not_called()

    def test_old_transport_completion_cannot_displace_new_turn(self):
        w = self.w
        w.apply_state("A", self.status("taken", self.m1))
        w.apply_state("A", self.status("cancelled", self.m1))
        next_chat, next_mid = self.add_chat("next")
        w.sync_chats("A", self.base["generation"])
        w.apply_state("A", self.status("taken", next_mid))
        ticket = uuid4()
        w.tickets["A"] = ticket
        w.busy["A"] = "poll"
        w.on_result("A", uuid4(), self.status("received", self.m1))
        self.assertEqual(w.tickets["A"], ticket)
        self.assertEqual(w.turns["A"].mid, next_mid)
        self.assertEqual(w.turns["A"].key, next_chat["alias"])
        self.assertFalse(w.stop_turn("A", self.c1["alias"], self.m1))

    def test_stop_requested_during_send_is_not_sent_until_status_confirms(self):
        from windowbridge.workspace import Turn

        w = self.w
        task = self.use_queued_task(w)
        first = self.c1["alias"]
        w.select(first)
        w.turns["A"] = Turn(self.m1, first, time.monotonic())
        w.busy["A"] = "send"
        old = w.tickets["A"] = uuid4()
        w.update_controls()
        self.assertTrue(w.stop_turn("A", first, self.m1))
        self.assertFalse(any(c.args[1] == "cancel" for c in task.call_args_list))
        w.on_result("A", old, {"stage": "received", "mid": self.m1})
        self.send_result(self.status("taken", self.m1))
        cancels = [c for c in task.call_args_list if c.args[1] == "cancel"]
        self.assertEqual(len(cancels), 1)
        cancels[0].args[2]()
        self.remote.assert_any_call(
            "A", "cancel", generation=self.base["generation"], mid=self.m1
        )

    def test_unseen_answer_wins_against_stop_and_is_saved_before_ack(self):
        w = self.w
        task = self.use_queued_task(w)
        first = self.c1["alias"]
        w.apply_state("A", self.status("taken", self.m1))
        w.select(first)
        self.assertTrue(w.stop_turn("A", first, self.m1))
        answer = json.dumps(
            {
                "mid": self.m1,
                "alias": first,
                "ok": True,
                "reply": "completed before cancellation",
                "handle": self.c1["handle"],
                "model": self.c1["model"],
                "reasoning_effort": self.c1["effort"],
            }
        )
        self.send_result(self.status("answered", self.m1, seen=False, answer=answer))
        self.assertEqual(
            self.items(self.c1)[-1], ("Dot", "completed before cancellation")
        )
        self.assertEqual(self.items(self.c2), [("我", "second message")])
        self.assertTrue(any(c.args[1] == "ack" for c in task.call_args_list))
        w.update_controls()
        self.assertTrue(w.stop.isHidden())
