"""The gateway middleware must accept the combined (live + waiting) runtime.

Regression: the runtime once lacked the policy the middleware reads, so every
LINE webhook POST raised AttributeError in the middleware and a live approval
button never reached the executor.
"""
import asyncio
import json
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fetc_live_runtime import CombinedRuntime  # noqa: E402
from fetc_payment_gateway import payment_middleware  # noqa: E402

USER = 'U' + '1' * 32
BOT = 'U' + '2' * 32


class FakeRequest:
    method = 'POST'
    path = '/line/webhook'

    def __init__(self, body):
        self._body = body
        self.headers = {'X-Line-Signature': 'sig'}

    async def read(self):
        return self._body


POLICY = SimpleNamespace(user=USER, bot=BOT)


class Live:
    def __init__(self):
        self.received = []

    def is_armed(self):
        return True

    def approval_target(self):
        return True, '1001'

    def recorded_prompt_ids(self, ids):
        return set()

    def receive(self, raw, signature, verify):
        self.received.append(raw)
        return {'approved': [{'id': 'x'}], 'cancelled': []}

    def tick(self):
        return {'state': 'idle'}


class LiveGatewayTests(unittest.TestCase):
    def test_live_postback_reaches_live_runtime(self):
        live = Live()
        runtime = CombinedRuntime(live, lambda payload, key: {'message_id': '1'}, POLICY)
        event = {'type': 'postback', 'mode': 'active', 'webhookEventId': '0' * 26, 'timestamp': 1,
                 'source': {'type': 'user', 'userId': USER},
                 'postback': {'data': 'pe:live:v1:1:' + 'a' * 36}}
        raw = json.dumps({'destination': BOT, 'events': [event]}).encode()
        adapter = SimpleNamespace(webhook_path='/line/webhook', _dispatch_event=None)
        out = []

        def respond(data, status=200):
            out.append((status, data))
            return data

        async def run_payment(operation, *args):
            return operation(*args)

        middleware = payment_middleware(adapter, runtime, lambda body, sig: True, respond,
                                        run_payment=run_payment)

        async def handler(request):
            raise AssertionError('payment postback must not reach the core handler')

        asyncio.run(middleware(FakeRequest(raw), handler))
        self.assertEqual(out[0][0], 200)
        self.assertEqual(live.received, [raw])

    def test_ordinary_event_passes_through(self):
        runtime = CombinedRuntime(Live(), lambda payload, key: {'message_id': '1'}, POLICY)
        raw = json.dumps({'destination': BOT, 'events': [
            {'type': 'message', 'source': {'type': 'user', 'userId': USER},
             'message': {'type': 'text', 'text': 'hello'}}]}).encode()
        adapter = SimpleNamespace(webhook_path='/line/webhook')
        middleware = payment_middleware(adapter, runtime, lambda b, s: True, lambda d, status=200: d)
        seen = []

        async def handler(request):
            seen.append(True)
            return 'core'

        asyncio.run(middleware(FakeRequest(raw), handler))
        self.assertEqual(seen, [True])


if __name__ == '__main__':
    unittest.main()
