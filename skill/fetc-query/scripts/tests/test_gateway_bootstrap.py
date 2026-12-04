"""Run with Hermes' own Python: real aiohttp lifecycle, no sockets or secrets."""
import asyncio
import base64
import hmac
import importlib.util
import json
from pathlib import Path
import sys
import threading
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from aiohttp import web
from aiohttp.test_utils import make_mocked_request


def verify_line_signature(raw,signature,secret):
    expected=base64.b64encode(hmac.digest(secret.encode(),raw,'sha256')).decode()
    return hmac.compare_digest(expected,signature)


class BootstrapTests(unittest.IsolatedAsyncioTestCase):
    async def setup_app(self, tick, receive=None, dispatched=None, during_shutdown=None,
                        connected=lambda: True, admission_probes=None):
        plugin_path=Path(__file__).resolve().parents[2]/'plugin/__init__.py'
        spec=importlib.util.spec_from_file_location('fetc_bootstrap_fixture',plugin_path)
        plugin=importlib.util.module_from_spec(spec);spec.loader.exec_module(plugin)
        factories=[]
        ctx=SimpleNamespace(register_platform_handler=lambda p,f:factories.append(f))
        home=Path.home()/'.hermes'
        with patch.dict(sys.modules,{'hermes_constants':SimpleNamespace(get_hermes_home=lambda:home)}):
            plugin.register(ctx)
        policy=SimpleNamespace(user='U'+'1'*32,bot='U'+'2'*32)
        class Adapter:
            _hermes_profile_name='default';_bot_user_id=policy.bot
            allowed_users={policy.user};channel_secret='offline-fixture-only'
            channel_access_token='offline-fixture-token';webhook_path='/line/webhook'
            async def _dispatch_event(self,event):dispatched.append(event)
            @property
            def is_connected(self):return connected()
        # Stands in for the live runtime (the plugin's only payment runtime).
        class Runtime:
            def __init__(self,*args):pass
            def tick(self):return tick()
            def approval_target(self):return False,None
            def recorded_prompt_ids(self,ids):return set()
            def is_armed(self):
                if admission_probes is not None:admission_probes.append('is_armed')
                return receive is not None
            def receive(self,*args):return receive(*args)
        class Sender:
            def __init__(self,*args):pass
            def __call__(self,*args):raise AssertionError('must not send')
        class Request:
            path='/line/webhook';method='POST'
            headers={'X-Line-Signature':'invalid'}
            async def read(self):return b'{}'
        # Never construct a real LiveExecutor in an offline plugin test.
        from fetc_live_runtime import CombinedRuntime
        idle_wait=SimpleNamespace(is_armed=lambda:False,tick=lambda:{'state':'idle'},
                                  recorded_prompt_ids=lambda ids:set())
        with tempfile.TemporaryDirectory() as tmp:
            fake_e=SimpleNamespace(Policy=lambda data:policy,private_json=lambda path:{})
            replacements={
                'fetc_payment_bridge':SimpleNamespace(Blocked=RuntimeError,PRIVATE=Path(tmp),load_executor_module=lambda:fake_e),
                'fetc_payment_io':SimpleNamespace(LinePush=Sender),
                'fetc_live_runtime':SimpleNamespace(CombinedRuntime=CombinedRuntime,LiveRuntime=Runtime),
                'fetc_waiting_runtime':SimpleNamespace(WaitingRuntime=lambda *a:idle_wait,
                    PendingProbe=lambda *a:None,ClearingProbe=lambda *a:None,
                    CronHandoff=lambda *a:None)}
            app=web.Application()
            with patch.dict(sys.modules,replacements):factories[0](app,Adapter())
            if during_shutdown is not None:app.on_shutdown.append(during_shutdown)
        runner=web.AppRunner(app)
        await runner.setup()
        return app,runner,Request

    async def test_real_aiohttp_startup_health_crypto_boundary_cleanup(self):
        app,runner,Request=await self.setup_app(lambda:{'state':'idle'})
        try:
            request=make_mocked_request('GET','/line/fetc-payment/health',app=app)
            match=await app.router.resolve(request)
            result=await match.handler(request)
            health=json.loads(result.body)
            self.assertTrue(health['started']);self.assertFalse(health['armed'])
            self.assertEqual(health['last_tick'],'idle')
            # Not armed: the payment middleware must hand ordinary LINE
            # traffic back to the core handler, which does its own HMAC
            # verification. This module must never reject normal chat.
            handed=[]
            async def original(request):handed.append(request);return 'core-handled'
            outcome=await app.middlewares[0](Request(),original)
            self.assertEqual(outcome,'core-handled');self.assertEqual(len(handed),1)
        finally:await runner.cleanup()

    async def test_cleanup_waits_for_inflight_worker_and_prevents_another_tick(self):
        loop=asyncio.get_running_loop()
        started=asyncio.Event()
        release=threading.Event()
        finished=threading.Event()
        cleanup_entered=asyncio.Event()
        calls=[]
        def tick():
            calls.append('tick')
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):raise AssertionError('test did not release worker')
            finished.set()
            return {'state':'idle'}
        app,runner,_=await self.setup_app(tick)
        request=make_mocked_request('GET','/line/fetc-payment/health',app=app)
        health=(await app.router.resolve(request)).handler
        cleanup_callback=app.on_cleanup[-1]
        async def cleanup():
            cleanup_entered.set()
            await cleanup_callback(app)
            self.assertTrue(finished.is_set(),'cleanup returned with a live worker')
        task=None
        try:
            await asyncio.wait_for(started.wait(),5)
            task=asyncio.create_task(cleanup())
            await asyncio.wait_for(cleanup_entered.wait(),5)
            self.assertFalse(json.loads((await health(request)).body)['started'])
            poll = next((t for t in asyncio.all_tasks() if t.get_name()=='fetc-payment-poll'),None)
            self.assertIsNotNone(poll,'poll exited with an in-flight worker')
            self.assertEqual(poll.cancelling(),0,'poll cancellation does not stop the worker')
            self.assertFalse(task.done(),'cleanup returned before worker was released')
        finally:
            release.set()
            if task is not None:await asyncio.wait_for(task,5)
            await runner.cleanup()
        self.assertTrue(finished.is_set())
        self.assertEqual(calls,['tick'])

    async def test_cleanup_drains_cancelled_webhook_worker_and_rejects_new_payment_work(self):
        loop=asyncio.get_running_loop()
        started=asyncio.Event()
        release=threading.Event()
        finished=threading.Event()
        cleanup_entered=asyncio.Event()
        calls=[]
        dispatched=[]
        def receive(raw,signature,verify):
            self.assertTrue(verify(raw,signature))
            calls.append(raw)
            if len(calls)==1:
                loop.call_soon_threadsafe(started.set)
                if not release.wait(5):raise AssertionError('test did not release worker')
                finished.set()
        app,runner,_=await self.setup_app(lambda:{'state':'idle'},receive,dispatched)
        payment={'type':'postback','source':{'type':'user','userId':'U'+'1'*32},
                 'postback':{'data':'pe:live:v1:1:fixture'}}
        ordinary={'type':'message','message':{'type':'text','text':'hello'}}
        handed=[]
        async def original(request):handed.extend(json.loads(await request.read())['events']);return 'core'
        async def deliver(events):
            raw=json.dumps({'destination':'U'+'2'*32,'events':events}).encode()
            signature=base64.b64encode(hmac.digest(b'offline-fixture-only',raw,'sha256')).decode()
            async def read():return raw
            request=SimpleNamespace(path='/line/webhook',method='POST',read=read,
                                    headers={'X-Line-Signature':signature})
            return await app.middlewares[0](request,original)
        async def cleanup():
            cleanup_entered.set()
            await app.on_cleanup[-1](app)
            return finished.is_set()
        first=asyncio.create_task(deliver([payment]))
        shutdown=None
        try:
            await asyncio.wait_for(started.wait(),5)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):await first
            poll = next(t for t in asyncio.all_tasks() if t.get_name()=='fetc-payment-poll')
            shutdown=asyncio.create_task(cleanup())
            await asyncio.wait_for(cleanup_entered.wait(),5)
            # Get past the poll drain with the webhook worker still blocked.
            await asyncio.wait_for(asyncio.shield(poll),5)
            late=await asyncio.wait_for(deliver([payment,ordinary]),5)
            self.assertEqual(await deliver([ordinary]),'core')
            with self.subTest('drain'):
                self.assertFalse(shutdown.done(),'cleanup returned while a cancelled webhook worker was active')
            with self.subTest('stop admission'):
                self.assertEqual(late.status,503)
                self.assertEqual(len(calls),1)
            self.assertEqual(dispatched,[ordinary])
            self.assertEqual(handed,[ordinary])
        finally:
            release.set()
            if not first.done():first.cancel()
            await asyncio.gather(first,return_exceptions=True)
            if shutdown is not None:
                drained=await asyncio.wait_for(shutdown,5)
            await runner.cleanup()
        self.assertTrue(drained,'cleanup failed to drain the worker')


    async def test_runner_shutdown_rejects_payment_before_cleanup(self):
        await self.check_shutdown_admission(False)

    async def test_line_disconnect_rejects_payment_before_shutdown_hook(self):
        await self.check_shutdown_admission(True)

    async def check_shutdown_admission(self, early_disconnect):
        started=asyncio.Event()
        release=asyncio.Event()
        seen=[]
        ordinary={'type':'message','message':{'type':'text','text':'hello'}}
        payment={'type':'postback','source':{'type':'user','userId':'U'+'1'*32},
                 'postback':{'data':'pe:live:v1:1:fixture'}}
        raw=json.dumps({'destination':'U'+'2'*32,'events':[payment,ordinary]}).encode()
        signature=base64.b64encode(hmac.digest(b'offline-fixture-only',raw,'sha256')).decode()
        dispatched=[]
        disconnected=False
        admission_probes=[]
        async def during_shutdown(app):
            release.set()
            result=await asyncio.wait_for(delivery,5)
            self.assertEqual(result.status,503)
            self.assertEqual(seen,[])
            self.assertEqual(admission_probes,[])
            self.assertEqual(dispatched,[ordinary])
        app,runner,_=await self.setup_app(lambda:{'state':'idle'},lambda *args:seen.append(1),
                                         dispatched,during_shutdown,lambda: not disconnected,
                                         admission_probes)
        async def read():
            started.set()
            await release.wait()
            return raw
        async def original(request):self.fail('payment must not go to core')
        request=SimpleNamespace(path='/line/webhook',method='POST',read=read,
                                headers={'X-Line-Signature':signature})
        delivery=asyncio.create_task(app.middlewares[0](request,original))
        try:
            await asyncio.wait_for(started.wait(),5)
            async def disconnect():
                nonlocal disconnected
                if early_disconnect:
                    # Installed LINE adapter marks disconnected before yielding
                    # into runner teardown; resume the request at that yield.
                    disconnected=True
                    release.set()
                await runner.cleanup()
            await asyncio.wait_for(disconnect(),5)
        finally:
            release.set()
            await asyncio.gather(delivery,return_exceptions=True)
            # Drain even if the shutdown assertion failed on the old code.
            await app.on_cleanup[-1](app)


if __name__=='__main__':unittest.main()
