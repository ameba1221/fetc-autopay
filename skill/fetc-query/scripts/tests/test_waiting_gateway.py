import base64
import hmac
import json
import unittest
from types import SimpleNamespace
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from fetc_payment_gateway import payment_middleware

class WaitingGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_before_receipt_retries_without_swallowing_ordinary(self):
        from pathlib import Path
        import tempfile
        from fetc_waiting_runtime import WaitingRuntime, PREFIX
        policy=SimpleNamespace(user='owner',bot='bot'); ordinary=[]; launched=[]
        with tempfile.TemporaryDirectory() as tmp:
            rt=WaitingRuntime(Path(tmp)/'wait.sqlite3',policy,lambda *a:{'message_id':'123'},lambda:False,
                SimpleNamespace(create=lambda r:launched.append(r) or {'id':'job'}),clock=lambda:1000)
            r=rt.notice('ABC-123',['B1'],21)
            with rt.db() as c:
                r['message_id']=None; rt._save(c,r,'sending')
            rt.policy=policy
            async def dispatch(e): ordinary.append(e)
            adapter=SimpleNamespace(webhook_path='/line',_dispatch_event=dispatch)
            verify=lambda raw,sig:hmac.compare_digest(sig,base64.b64encode(hmac.digest(b'test',raw,'sha256')).decode())
            app=web.Application(middlewares=[web.middleware(payment_middleware(adapter,rt,verify))])
            async def handler(req): raise AssertionError('reserved event leaked')
            app.router.add_post('/line',handler)
            normal={'type':'message','message':{'type':'text','text':'hello'}}
            event={'type':'postback','mode':'active','timestamp':1000000,
                'source':{'type':'user','userId':'owner'},'postback':{'data':PREFIX+'ready:'+r['id']}}
            raw=json.dumps({'destination':'bot','events':[event,normal]}).encode()
            sig=base64.b64encode(hmac.digest(b'test',raw,'sha256')).decode()
            async with TestClient(TestServer(app)) as client:
                result=await client.post('/line',data=raw,headers={'X-Line-Signature':sig})
                self.assertEqual(result.status,503)
                self.assertEqual(launched,[])
                self.assertEqual(ordinary,[normal])
                with rt.db() as c:
                    r['message_id']='123'; rt._save(c,r,'waiting')
                result=await client.post('/line',data=raw,headers={'X-Line-Signature':sig})
                self.assertEqual(result.status,200)
                self.assertEqual(len(launched),1)

    async def test_combined_history_failure_does_not_leak_old_quote(self):
        from fetc_live_runtime import CombinedRuntime
        from test_live_runtime_gateway import POLICY, Live, USER, BOT
        live=Live()
        def unavailable(ids): raise OSError('history offline')
        live.recorded_prompt_ids=unavailable
        rt=CombinedRuntime(live,lambda *a:None,POLICY)
        core=[]
        async def dispatch(e): core.append(e)
        adapter=SimpleNamespace(webhook_path='/line',_dispatch_event=dispatch)
        def verify(raw,sig):return hmac.compare_digest(sig,base64.b64encode(hmac.digest(b'test',raw,'sha256')).decode())
        app=web.Application(middlewares=[web.middleware(payment_middleware(adapter,rt,verify))])
        async def handler(req):core.extend(json.loads(await req.read())['events']);return web.Response()
        app.router.add_post('/line',handler)
        event={'type':'message','source':{'type':'user','userId':USER},'message':{'type':'text','text':'OK','quotedMessageId':'old'}}
        raw=json.dumps({'destination':BOT,'events':[event]}).encode()
        async with TestClient(TestServer(app)) as client:
            result=await client.post('/line',data=raw,headers={'X-Line-Signature':base64.b64encode(hmac.digest(b'test',raw,'sha256')).decode()})
            self.assertEqual(result.status,503)
        self.assertEqual(core,[])

    async def test_idle_waiting_reserved_mixed_batch_never_leaks_to_core(self):
        core=[]; dispatched=[]
        async def dispatch(event): dispatched.append(event)
        policy=SimpleNamespace(user='owner',bot='bot')
        runtime=SimpleNamespace(policy=policy,
            is_armed=lambda:False)
        adapter=SimpleNamespace(webhook_path='/line',_dispatch_event=dispatch)
        def verify(raw,sig):
            return hmac.compare_digest(sig,base64.b64encode(hmac.digest(b'test',raw,'sha256')).decode())
        app=web.Application(middlewares=[web.middleware(payment_middleware(adapter,runtime,verify))])
        async def handler(req): core.extend(json.loads(await req.read())['events']); return web.Response()
        app.router.add_post('/line',handler)
        ordinary={'type':'message','message':{'type':'text','text':'hi'}}
        reserved={'type':'postback','source':{'type':'user','userId':'owner'},'postback':{'data':'fetc:wait:v1:ready:old'}}
        async with TestClient(TestServer(app)) as client:
            raw=json.dumps({'destination':'bot','events':[reserved,ordinary]}).encode()
            response=await client.post('/line',data=raw,headers={'X-Line-Signature':base64.b64encode(hmac.digest(b'test',raw,'sha256')).decode()})
            self.assertEqual(response.status,200)
        self.assertEqual(core,[])
        self.assertEqual(dispatched,[ordinary])
