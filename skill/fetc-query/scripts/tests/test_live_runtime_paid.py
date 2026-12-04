"""LiveRuntime must finish the live flow on its own after the stage-2 OK.

Regression: tick() never advanced approved_final, so a signed stage-2 OK left
the payment waiting forever; and nothing reported the paid result on LINE.
"""
import os
import sqlite3
import sys
import unittest
import uuid
from contextlib import contextmanager
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fetc_live_runtime import LiveRuntime  # noqa: E402

PID = 'f84757e1-d997-477b-b00a-dda9a5ffde96'


class FakeExecutor:
    def __init__(self, state):
        self.state = state
        self.advanced = 0
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            "CREATE TABLE payments(id TEXT, state TEXT, amount_twd INT, sent_id TEXT, deadline INT);"
            "CREATE TABLE live_bindings(id TEXT, plate TEXT, bill_ref TEXT, receipt TEXT);")
        self.connection.execute("INSERT INTO payments VALUES (?,?,21,NULL,NULL)", (PID, state))
        self.connection.execute("INSERT INTO live_bindings VALUES (?,'ABC-1234','0000000002N',NULL)", (PID,))

    @contextmanager
    def db(self):
        yield self.connection

    def status(self, payment_id):
        return {'state': self.connection.execute('SELECT state FROM payments').fetchone()[0]}

    def binding(self, connection, row):
        return {'bill_ref':row['bill_ref']}

    def advance(self, payment_id):
        self.advanced += 1
        self.connection.execute("UPDATE payments SET state='paid'")
        self.connection.execute("UPDATE live_bindings SET receipt='paid-0000000002N-20261121'")
        return {'state': 'paid'}

    prompt_text = None

    def prompt(self, payment_id):
        stage = 1 if self.state == 'awaiting_first' else 2
        text = self.prompt_text or ('確認付款 ABC-1234' if stage == 1 else '請到台新 App 核准 NT$21\n核准後按下方按鈕')
        return {'sent': False, 'stage': stage, 'retry_key': str(uuid.uuid4()), 'expires_at': 1,
                'push': {'to': 'U', 'messages': [{'type': 'text', 'text': text, 'quickReply': {
                    'items': [{'type': 'action', 'action': {'type': 'postback', 'label': 'OK',
                                                            'data': 'pe:live:v1:2:tok'}}]}}]}}

    def mark_sent(self, *args):
        self.marked = args

    def clock(self):
        return 5


def runtime(state, sent):
    rt = LiveRuntime.__new__(LiveRuntime)
    rt.executor = FakeExecutor(state)
    rt.policy = mock.Mock(user='U' + '1' * 32, require_cvv=True)
    rt.send = lambda payload, key: (sent.append((payload, key)), {'message_id': '77'})[1]
    rt.last_error = None
    rt.last_error_at = None
    return rt


class LivePaidTests(unittest.TestCase):
    def test_approved_final_is_advanced_and_reported_once_paid(self):
        sent = []
        rt = runtime('approved_final', sent)
        rt.tick()
        self.assertEqual(rt.executor.advanced, 1)
        self.assertIsNone(rt.last_error)
        self.assertEqual(len(sent), 1)
        payload, key = sent[0]
        uuid.UUID(key)
        text = payload['messages'][0]['text']
        import fetc_live_runtime
        self.assertEqual(text, '遠通付款完成 ABC-1234\n帳單 0000000002N\nNT$21（%s）' % fetc_live_runtime.CARD_TEXT)
        self.assertNotIn(PID, text)
        rt.tick()  # paid is no longer pending: no second advance / notice
        self.assertEqual(rt.executor.advanced, 1)
        self.assertEqual(len(sent), 1)

    def test_stage_two_prompt_is_one_card_with_executor_text(self):
        sent = []
        rt = runtime('awaiting_final', sent)
        rt.send_prompt(PID)
        payload = sent[0][0]
        self.assertEqual(len(payload['messages']), 1)
        card = payload['messages'][0]
        self.assertEqual(card['template']['text'], '請到台新 App 核准 NT$21\n核准後按下方按鈕')
        self.assertEqual(card['altText'], '請到台新 App 核准 NT$21')
        action = card['template']['actions'][0]
        self.assertEqual(action['data'], 'pe:live:v1:2:tok')
        self.assertEqual((action['label'], action['displayText']), ('已在 App 核准', '已按：已在 App 核准'))

    def test_prompt_text_too_long_for_card_is_blocked_not_truncated(self):
        sent = []
        rt = runtime('awaiting_first', sent)
        rt.executor.prompt_text = 'x' * 161
        with self.assertRaises(Exception):
            rt.send_prompt(PID)
        self.assertEqual(sent, [])

    def test_approval_button_is_persistent_not_quick_reply(self):
        for state in ('awaiting_first', 'awaiting_final'):
            sent = []
            rt = runtime(state, sent)
            rt.send_prompt(PID)
            messages = sent[0][0]['messages']
            self.assertFalse(any('quickReply' in m for m in messages))
            card = messages[-1]
            self.assertEqual(card['type'], 'template')
            self.assertEqual(card['template']['type'], 'buttons')
            self.assertEqual(len(messages), 1)
            self.assertEqual([a['label'] for a in card['template']['actions']],
                             ['確認付款' if state == 'awaiting_first' else '已在 App 核准'])
            self.assertEqual(card['template']['actions'][0]['type'], 'postback')
            self.assertLessEqual(len(card['template']['text']), 160)


if __name__ == '__main__':
    unittest.main()
