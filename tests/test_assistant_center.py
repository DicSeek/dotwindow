import http.client
import json
import time
import unittest
from threading import Thread
from unittest.mock import patch

from windowbridge.assistant_center import usage_rows
from windowbridge.assistant_jobs import team_jobs
from windowbridge.children import command
from windowbridge.responses_api import start
from windowbridge.workspace import QApplication, History, QMessageBox, Window


class CenterTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.enterContext(patch('windowbridge.protect._transform', side_effect=lambda data, decrypt: data[::-1]))
        self.h = History(':memory:')
        self.addCleanup(self.h.db.close)
        self.state = dict(stage='idle', sessionBound=True, passes=2, expires=time.time() * 1000 + 60000)
        self.w = self.open_window()
        self.members = []
        for n, lane in enumerate('ABA'):
            child = self.w.new_child(lane, lane, 'gpt-6-luna', 'low', 'helper' + str(n))
            child.update(handle='test-only-' + str(n), prompt='role-' + str(n))
            self.w.store.save(lane, child)
            self.w.sync_chats(lane, lane)
            self.members.append((child, lane, ''))
        self.keys = [c['alias'] for c, _, _ in self.members]
        self.remote = self.enterContext(patch('windowbridge.workspace.request'))

    def open_window(self):
        w = Window(self.h, True)
        self.addCleanup(w.close)
        w.set_pool('AB')
        for lane in 'AB':
            w.apply_state(lane, dict(self.state, generation=lane))
        return w

    def enqueue(self, mode):
        jobs = team_jobs(self.members, 'private question', mode)
        self.w.outbox.save(jobs)
        self.w.restore_jobs(jobs)
        return jobs

    def answer(self, w, lane, text='ok', success=True):
        turn = w.turns[lane]
        child = w.chats[turn.key]
        raw = json.dumps(dict(alias=turn.key, mid=turn.mid, ok=success, handle=child['handle'],
                              model=child['model'], reasoning_effort=child['effort'], reply=text))
        w.busy.pop(lane, None)
        state = dict(self.state, generation=lane, stage='answered', mid=turn.mid, kind='send', answer=raw)
        w.apply_state(lane, dict(state, seen=False))
        w.apply_state(lane, dict(state, seen=True))

    def test_outbox_restart_and_dependency_order(self):
        jobs = self.enqueue('summary')
        data = self.h.db.execute('SELECT data FROM assistant_outbox').fetchone()[0]
        self.assertNotIn(b'private question', data)
        w = self.open_window()
        self.assertEqual(w.chat_queue, jobs)
        with patch.object(w, 'task') as task:
            w.pump_chat_queue()
            w.busy['A'] = 'send'
            w.pump_chat_queue()
            self.assertEqual(set(w.turns), {'A', 'B'})
            self.answer(w, 'A', 'reply-one')
            w.pump_chat_queue()
            self.assertIn(self.keys[-1], w.chat_queue)
            self.answer(w, 'B', 'reply-two')
            w.pump_chat_queue()
            self.assertFalse(w.chat_queue)
            task.call_args.args[2]()
            body = json.loads(self.remote.call_args.kwargs['text'].splitlines()[-1])
            self.assertEqual(body['alias'], self.keys[-1])
            self.assertIn('reply-one', body['message'])
            self.assertIn('reply-two', body['message'])
            self.assertTrue(body['message'].startswith('role-2'))
            self.answer(w, 'A')
        self.assertFalse(self.open_window().chat_queue)
        for period in ('today', 'week', 'all'):
            self.assertEqual(sum(row[5] for row in usage_rows(self.h.db, period)), 3)

    def test_restart_after_dispatch_never_replays_or_waits_forever(self):
        jobs = self.enqueue('relay')
        with patch.object(self.w, 'task'):
            self.w.pump_chat_queue()
        w = self.open_window()
        self.assertNotIn(self.keys[0], w.chat_queue)
        self.assertEqual(w.h.db.execute('SELECT done FROM routes WHERE mid=?',
                                      (jobs[self.keys[0]].mid,)).fetchone(), (1,))
        with patch.object(w, 'task') as task, patch.object(QMessageBox, 'warning'):
            w.pump_chat_queue()
            w.pump_chat_queue()
            task.assert_not_called()
        self.assertFalse(w.chat_queue)

    def test_failed_review_halts_downstream(self):
        self.enqueue('review')
        with patch.object(self.w, 'task') as task, patch.object(QMessageBox, 'warning'):
            self.w.pump_chat_queue()
            self.answer(self.w, 'A', success=False)
            self.w.pump_chat_queue()
            self.w.pump_chat_queue()
            self.assertEqual([c.args[1] for c in task.call_args_list], ['send', 'ack'])
        self.assertFalse(self.w.chat_queue)
        self.assertFalse(self.open_window().chat_queue)

    def test_cancellation_and_offline_recovery(self):
        self.enqueue('relay')
        self.w.select(self.keys[0])
        self.w.stop_current()
        self.assertTrue(self.w.editor.toPlainText())
        w = self.open_window()
        self.assertNotIn(self.keys[0], w.chat_queue)
        w.errors.update(A='offline', B='offline')
        w.pump_chat_queue()
        self.assertEqual(len(w.chat_queue), 2)
        self.remote.assert_not_called()

    def test_center_widgets_and_templates(self):
        w = self.w
        w.show_center()
        self.addCleanup(w.center.close)
        center = w.center
        self.assertEqual(center.pool.rowCount(), 3)
        center.filter.setText('B-01')
        self.assertEqual(center.pool.rowCount(), 1)
        w.outbox.save_template('saved', [('gpt-6-luna', 'low')])
        self.assertEqual(w.outbox.templates()['saved'], [['gpt-6-luna', 'low']])
        center.tabs.setCurrentIndex(2)
        for n in range(2):
            center.member.setCurrentIndex(n)
            center.add_member()
        center.question.setPlainText('work')
        with patch.object(QMessageBox, 'question', return_value=QMessageBox.Yes):
            center.launch()
        self.assertEqual(center.queue.rowCount(), 2)
        center.tabs.setCurrentIndex(3)
        self.assertIn('本地提交', center.totals.text())
        w.apply_preset(3)
        self.assertEqual(w.level.currentData(), 'ultra')
        w.level.setCurrentIndex(0)
        self.assertEqual(w.preset.currentIndex(), 0)
        with self.assertRaises(ValueError):
            command(dict(self.members[0][0], prompt='x' * 12000), 'm', 'test')

    def test_api_returns_validated_child_reply_only(self):
        w = self.w
        w.select(self.keys[0])
        w.api_turn = None
        token = 'z' * 43
        server, pending = start(0, token, assistant_catalog=lambda: w.assistant_catalog)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        received = []

        def client():
            conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=6)
            try:
                headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token}
                conn.request('GET', '/v1/models', headers=headers)
                received.append(json.loads(conn.getresponse().read()))
                body = json.dumps({'model': 'dot-window-A-01', 'input': 'hello'})
                conn.request('POST', '/v1/responses', body, headers)
                received.append(json.loads(conn.getresponse().read()))
            finally:
                conn.close()

        thread = Thread(target=client)
        thread.start()
        end = time.monotonic() + 3
        while pending.empty() and time.monotonic() < end:
            time.sleep(0.01)
        with (patch.object(w, 'task'), patch.object(w, 'isActiveWindow', return_value=True),
              patch.object(QMessageBox, 'exec', return_value=QMessageBox.Yes)):
            w.review_response_request(pending, 'A')
            self.assertEqual(w.turns['A'].key, self.keys[0])
            self.answer(w, 'A', 'just this')
        thread.join(4)
        self.assertIn('dot-window-A-01', [item['id'] for item in received[0]['data']])
        self.assertEqual(received[1]['model'], 'dot-window-A-01')
        self.assertEqual(received[1]['output'][0]['content'][0]['text'], 'just this')
        self.assertNotIn('test-only-', json.dumps(received))
