"""Regression: the CVV page link must reach LINE.

The first live attempt failed silently: the X-Line-Retry-Key was a 32 hex
string without dashes, LINE answered 400 ("The value for the
'X-Line-Retry-Key' parameter is invalid"), and the delivery error was
swallowed. A payment then waited for a link that was never delivered.

These tests pin the two properties that must hold:
  * the retry key is always a standard dashed UUID, validated before the CVV
    request is created (creating it consumes the request id);
  * a failed delivery freezes the payment instead of leaving it waiting.
"""
import json
import unittest
import uuid
from unittest import mock

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fetc_live_runtime import LiveRuntime  # noqa: E402


class FakeExecutor:
    def __init__(self, clock_value=1000):
        self.policy = mock.Mock(require_cvv=True)
        self.clock_value = clock_value
        self.frozen = []
        self.cvv_calls = 0
        self.status_value = {'mode': 'live', 'state': 'approved_first', 'amount_twd': 21}

    def clock(self):
        return self.clock_value

    def advance(self, payment_id):
        return dict(self.status_value)

    def cvv_link(self, payment_id):
        self.cvv_calls += 1
        return {'mode': 'live', 'url': 'https://pay.example.com/live/cvv/' + 'a' * 32,
                'expires_at': 9999}

    def freeze(self, payment_id):
        self.frozen.append(payment_id)

    def status(self, payment_id):
        return dict(self.status_value)


def make_runtime(send):
    runtime = LiveRuntime.__new__(LiveRuntime)
    runtime.send = send
    runtime.executor = FakeExecutor()
    runtime.policy = runtime.executor.policy
    runtime.last_error = None
    runtime.last_error_at = None
    return runtime


class CvvDeliveryTests(unittest.TestCase):
    def test_retry_key_is_standard_uuid(self):
        sent = []
        runtime = make_runtime(lambda payload, key: sent.append(key) or {'message_id': '1'})
        runtime.advance('57d9ccff-ed41-41b1-b62b-16a6ffbdc563')
        self.assertEqual(len(sent), 1)
        key = sent[0]
        # Must round-trip as a UUID: LINE rejects anything else with 400.
        self.assertEqual(str(uuid.UUID(key)), key)
        self.assertRegex(key, r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
        self.assertEqual(key.count('-'), 4)

    def test_delivery_failure_freezes_the_payment(self):
        def failing_send(payload, key):
            raise RuntimeError('line_send_rejected')

        runtime = make_runtime(failing_send)
        with self.assertRaises(RuntimeError):
            runtime.advance('57d9ccff-ed41-41b1-b62b-16a6ffbdc563')
        self.assertEqual(runtime.executor.frozen, ['57d9ccff-ed41-41b1-b62b-16a6ffbdc563'])

    def test_cvv_request_not_created_when_key_invalid(self):
        runtime = make_runtime(lambda payload, key: {'message_id': '1'})
        with mock.patch('fetc_live_runtime.uuid.uuid5', return_value='not-a-uuid'):
            with self.assertRaises(Exception):
                runtime.advance('57d9ccff-ed41-41b1-b62b-16a6ffbdc563')
        self.assertEqual(runtime.executor.cvv_calls, 0)
        self.assertEqual(runtime.executor.frozen, ['57d9ccff-ed41-41b1-b62b-16a6ffbdc563'])

    def test_link_message_contains_no_card_data(self):
        sent = []
        runtime = make_runtime(lambda payload, key: sent.append(payload) or {'message_id': '1'})
        runtime.advance('57d9ccff-ed41-41b1-b62b-16a6ffbdc563')
        body = json.dumps(sent[0]['messages'][0], ensure_ascii=False)
        self.assertIn('/live/cvv/', body)
        self.assertNotIn('cvv=', body)
        self.assertEqual(sent[0]['notificationDisabled'], False)


if __name__ == '__main__':
    unittest.main()
