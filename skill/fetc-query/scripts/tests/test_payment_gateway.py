import base64
import hmac
import json
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def setup_case(self, events, valid=True, armed=True):
        raw=json.dumps({'destination':'U'+'2'*32,'events':events}).encode()
        signature=base64.b64encode(hmac.digest(b'fixture-only',raw,'sha256')).decode()
        if not valid:signature='invalid'
        class Request:
            path='/line/webhook'
            method='POST'
            headers={'X-Line-Signature':signature}
            async def read(self):return raw
        dispatched=[]
        async def dispatch(event):dispatched.append(event)
        adapter=SimpleNamespace(webhook_path='/line/webhook',_dispatch_event=dispatch,
                                _hermes_profile_name='default',_bot_user_id='U'+'2'*32,
                                allowed_users={'U'+'1'*32})
        seen=[];sent=[]
        class Runtime:
            policy=SimpleNamespace(user='U'+'1'*32,bot='U'+'2'*32)
            def is_armed(self):return armed
            def approval_target(self):return armed,None
            def recorded_prompt_ids(self,message_ids):return set()
            def receive(self,body,sig,verify):
                assert verify(body,sig);seen.append(body);return {'approved':[],'cancelled':[]}
            def send(self,payload,key):sent.append(payload);return {'message_id':'1001'}
        def verify(body,sig):return hmac.compare_digest(base64.b64encode(hmac.digest(b'fixture-only',body,'sha256')).decode(),sig)
        def respond(data,status=200):return SimpleNamespace(status=status,data=data)
        return Request(),adapter,Runtime(),verify,respond,seen,dispatched,sent,raw

    async def test_ordinary_chat_never_touches_payment_path_when_not_armed(self):
        import fetc_payment_gateway as g
        event={'type':'message','source':{'type':'user','userId':'U'+'1'*32},'message':{'type':'text','text':'hello'}}
        req,a,r,v,reply,seen,dispatched,sent,raw=self.setup_case([event],armed=False)
        async def original(request):
            self.assertEqual(seen,[]);self.assertEqual(sent,[]);return reply({'original':True})
        result=await g.payment_middleware(a,r,v,reply)(req,original)
        self.assertEqual(result.status,200);self.assertEqual(dispatched,[])

    async def test_raw_payment_and_ordinary_events_keep_signature_and_dispatch(self):
        import fetc_payment_gateway as g
        events=[{'type':'postback','source':{'type':'user','userId':'U'+'1'*32},'postback':{'data':'pe:v1:1:fixture'}},
                {'type':'message','source':{'type':'user','userId':'U'+'1'*32},'message':{'type':'text','text':'hello'}}]
        req,adapter,runtime,verify,respond,seen,dispatched,sent,raw=self.setup_case(events)
        middleware=g.payment_middleware(adapter,runtime,verify,respond)
        async def original(request):self.fail('mixed payment envelope must not dispatch payment to model')
        result=await middleware(req,original)
        self.assertEqual(result.status,200);self.assertEqual(seen,[raw])
        self.assertEqual(dispatched,[events[1]])

    async def test_bad_signature_cannot_reach_executor(self):
        import fetc_payment_gateway as g
        event={'type':'postback','source':{'type':'user','userId':'U'+'1'*32},'postback':{'data':'pe:v1:1:fixture'}}
        req,a,r,v,reply,seen,dispatched,sent,raw=self.setup_case([event],False)
        async def original(request):self.fail('invalid signature must not reach the core handler')
        result=await g.payment_middleware(a,r,v,reply)(req,original)
        self.assertEqual(result.status,401);self.assertEqual(seen,[]);self.assertEqual(dispatched,[])

    async def test_bad_signature_never_queries_approval_or_history(self):
        import fetc_payment_gateway as g
        candidate={'type':'message','source':{'type':'user','userId':'U'+'1'*32},
                   'message':{'type':'text','text':'OK','quotedMessageId':'unknown-id'}}
        ordinary={'type':'message','message':{'type':'text','text':'hello'}}
        req,a,r,v,reply,seen,dispatched,sent,raw=self.setup_case([candidate,ordinary],valid=False)
        lookups=[]
        def approval_target():
            lookups.append('approval_target')
            return True,'another-id'
        def recorded_prompt_ids(ids):
            lookups.append('recorded_prompt_ids')
            return ids
        r.approval_target=approval_target
        r.recorded_prompt_ids=recorded_prompt_ids
        async def original(request):self.fail('invalid candidate must not dispatch')
        result=await g.payment_middleware(a,r,v,reply)(req,original)
        self.assertEqual(result.status,401)
        self.assertEqual((lookups,seen,dispatched,sent),([],[],[],[]))

    async def test_plain_ok_gets_guidance_not_model_or_approval(self):
        import fetc_payment_gateway as g
        event={'type':'message','mode':'active','webhookEventId':'0'*25+'1','source':{'type':'user','userId':'U'+'1'*32},'message':{'type':'text','text':'OK'}}
        req,a,r,v,reply,seen,dispatched,sent,raw=self.setup_case([event])
        async def original(request):self.fail('plain OK during demo must not become an agent approval')
        result=await g.payment_middleware(a,r,v,reply)(req,original)
        self.assertEqual(result.status,200);self.assertEqual(len(sent),1)
        self.assertEqual(sent[0]['messages'][0]['text'],'打字不算，請按卡片上的按鈕。');self.assertEqual(dispatched,[])

    async def test_ok_replying_to_the_card_also_gets_guidance(self):
        import fetc_payment_gateway as g
        event={'type':'message','mode':'active','webhookEventId':'0'*25+'2','source':{'type':'user','userId':'U'+'1'*32},
               'message':{'type':'text','text':'OK','quotedMessageId':'prompt-1'}}
        req,a,r,v,reply,seen,dispatched,sent,raw=self.setup_case([event])
        r.approval_target=lambda:(True,'prompt-1')
        async def original(request):self.fail('a quoted OK must not reach the agent')
        result=await g.payment_middleware(a,r,v,reply)(req,original)
        self.assertEqual(result.status,200);self.assertEqual(len(sent),1)
        self.assertEqual(sent[0]['messages'][0]['text'],'打字不算，請按卡片上的按鈕。');self.assertEqual(dispatched,[])

    async def test_unarmed_stale_postbacks_never_reach_core(self):
        import fetc_payment_gateway as g
        events=[{'type':'postback','source':{'type':'group','groupId':'fixture'},
                 'postback':{'data':prefix+'fixture'}} for prefix in ('pe:v1:','fetc:cancel:')]
        ordinary={'type':'message','message':{'type':'text','text':'OK'}}
        for valid in (True,False):
            with self.subTest(valid=valid):
                req,a,r,v,reply,seen,dispatched,sent,raw=self.setup_case([*events,ordinary],valid,armed=False)
                async def original(request):self.fail('stale payment postbacks must not reach core')
                result=await g.payment_middleware(a,r,v,reply)(req,original)
                self.assertEqual(result.status,200 if valid else 401)
                self.assertEqual(dispatched,[ordinary] if valid else [])
                self.assertEqual((seen,sent),([],[]))

    async def test_mixed_ordinary_dispatch_survives_payment_or_fixture_failure(self):
        import fetc_payment_gateway as g
        event={'type':'postback','source':{'type':'user','userId':'U'+'1'*32},'postback':{'data':'pe:v1:1:fixture'}}
        ordinary={'type':'message','message':{'type':'text','text':'hello'}}
        def unavailable(*args):raise OSError('fixture only')
        for method in ('receive','is_armed'):
            with self.subTest(method=method):
                req,a,r,v,reply,seen,dispatched,sent,raw=self.setup_case([event,ordinary])
                setattr(r,method,unavailable)
                async def original(request):self.fail('must not forward the mixed envelope intact')
                result=await g.payment_middleware(a,r,v,reply)(req,original)
                self.assertEqual(result.status,503)
                self.assertEqual(dispatched,[ordinary])

    async def test_authenticated_quoted_ok_for_another_message_passes_to_core(self):
        import fetc_payment_gateway as g
        event={'type':'message','source':{'type':'user','userId':'U'+'1'*32},
               'message':{'type':'text','text':'OK','quotedMessageId':'ordinary-id'}}
        req,a,r,v,reply,seen,dispatched,sent,raw=self.setup_case([event])
        calls=[]
        def verify(body,signature):
            self.assertIs(body,raw)
            calls.append('verify')
            return v(body,signature)
        def approval_target():
            calls.append('approval_target')
            return True,'prompt-id'
        def recorded_prompt_ids(ids):
            calls.append('recorded_prompt_ids')
            return set()
        r.approval_target=approval_target
        r.recorded_prompt_ids=recorded_prompt_ids
        async def original(request):
            self.assertIs(request,req)
            return 'core'
        self.assertEqual(await g.payment_middleware(a,r,verify,reply)(req,original),'core')
        self.assertEqual(calls,['verify','approval_target','recorded_prompt_ids'])

    async def test_history_outage_holds_only_unclassified_approval(self):
        import fetc_payment_gateway as g
        candidate={'type':'message','source':{'type':'user','userId':'U'+'1'*32},
                   'message':{'type':'text','text':'OK','quotedMessageId':'historical'}}
        ordinary={'type':'message','message':{'type':'text','text':'hello'}}
        req,a,r,v,reply,seen,dispatched,sent,raw=self.setup_case([candidate,ordinary],armed=False)
        def unavailable(ids):raise OSError('history unavailable')
        r.recorded_prompt_ids=unavailable
        async def original(request):
            dispatched.extend(json.loads(await request.read())['events'])
            return reply({'core':True})
        middleware=g.payment_middleware(a,r,v,reply)
        result=await middleware(req,original)
        self.assertEqual(dispatched,[ordinary])
        self.assertEqual(result.status,503)
        self.assertEqual((seen,sent),([],[]))
        r.recorded_prompt_ids=lambda ids: {'historical'} & ids
        result=await middleware(req,original)
        self.assertEqual(result.status,200)
        self.assertNotIn(candidate,dispatched)
        self.assertEqual((seen,sent),([],[]))

    def test_family_adapter_is_never_eligible(self):
        import fetc_payment_gateway as g
        req,a,r,v,reply,seen,dispatched,sent,raw=self.setup_case([])
        self.assertTrue(g.adapter_eligible(a,r.policy))
        a._hermes_profile_name='family'
        self.assertFalse(g.adapter_eligible(a,r.policy))


if __name__=='__main__':unittest.main()
