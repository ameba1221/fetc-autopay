import io
import json
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


class AdapterTests(unittest.TestCase):
    def test_line_transport_pins_recipient_and_uses_retry_key(self):
        import fetc_payment_io as io_module
        calls=[]
        class Response:
            status=200
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def read(self, limit=None): return b'{"sentMessages":[{"id":"641137762602844674"}]}'
        def open_request(request,timeout):
            calls.append(request)
            return Response()
        transport=io_module.LinePush('test-only-token','U'+'1'*32,open_request)
        payload={'to':'U'+'1'*32,'messages':[{'type':'text','text':'simulation fixture'}],
                 'notificationDisabled':False}
        self.assertEqual(transport(payload,'00000000-0000-0000-0000-000000000001')['message_id'],
                         '641137762602844674')
        self.assertEqual(calls[0].get_header('X-line-retry-key'),'00000000-0000-0000-0000-000000000001')
        with self.assertRaisesRegex(io_module.TransportError,'recipient_mismatch'):
            transport(dict(payload,to='U'+'3'*32),'00000000-0000-0000-0000-000000000001')
        self.assertEqual(len(calls),1)

    def test_line_409_accepts_original_receipt_with_same_retry_key(self):
        import urllib.error
        import fetc_payment_io as module
        calls=[]; key='00000000-0000-0000-0000-000000000001'
        def duplicate(request,timeout):
            calls.append((request,timeout))
            raise urllib.error.HTTPError(request.full_url,409,'Conflict',{},
                io.BytesIO(b'{"sentMessages":[{"id":"641137762602844674"}]}'))
        transport=module.LinePush('fixture-token','U'+'1'*32,duplicate)
        payload={'to':'U'+'1'*32,'notificationDisabled':False,'messages':[{'type':'text','text':'fixture'}]}
        self.assertEqual(transport(payload,key),{'message_id':'641137762602844674'})
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0][0].get_header('X-line-retry-key'),key)
        self.assertEqual(calls[0][1],15)

    def test_line_timeout_is_uncertain_and_never_leaks_transport_details(self):
        import fetc_payment_io as module
        calls=[]; key='00000000-0000-0000-0000-000000000001'
        def timeout(request,timeout):
            calls.append(request)
            raise TimeoutError('fixture-sensitive-details')
        transport=module.LinePush('fixture-token','U'+'1'*32,timeout)
        payload={'to':'U'+'1'*32,'notificationDisabled':False,'messages':[{'type':'text','text':'fixture'}]}
        with self.assertRaisesRegex(module.TransportError,'^line_delivery_unknown$') as error:
            transport(payload,key)
        self.assertNotIn('fixture-sensitive-details',str(error.exception))
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0].get_header('X-line-retry-key'),key)

    def test_line_malformed_receipts_fail_closed(self):
        import urllib.error
        import fetc_payment_io as module
        payload={'to':'U'+'1'*32,'notificationDisabled':False,'messages':[{'type':'text','text':'fixture'}]}
        key='00000000-0000-0000-0000-000000000001'
        for status in (200,409):
            for body in (b'{}',b'null',b'[]',b'{"sentMessages":[]}',
                         b'{"sentMessages":[{"id":null}]}',b'{"sentMessages":[{"id":123}]}',
                         b'{"sentMessages":[{"id":""}]}',b'{"sentMessages":[{"id":"invalid"}]}',b'not-json'):
                with self.subTest(status=status,body=body):
                    class Response:
                        def __enter__(self): return self
                        def __exit__(self,*args): pass
                        def read(self,limit=None): return body
                    def opener(request,timeout):
                        if status==409:
                            raise urllib.error.HTTPError(request.full_url,409,'Conflict',{},io.BytesIO(body))
                        return Response()
                    transport=module.LinePush('fixture-token','U'+'1'*32,opener)
                    with self.assertRaises(module.TransportError) as error: transport(payload,key)
                    self.assertTrue(str(error.exception).startswith('line_'))
                    self.assertNotIn('fixture-token',str(error.exception))


