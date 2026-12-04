"""Actual profile plugin factory and aiohttp; all IO is temp/offline."""
import base64
import hmac
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import fetc_payment_bridge as bridge
import fetc_payment_io as io
import fetc_live_runtime as live
import fetc_waiting_runtime as waiting


# Use the installed adapter's verifier, not a test authorization shortcut.
import hermes_cli
_adapter_path=Path(hermes_cli.__file__).resolve().parents[1]/'plugins/platforms/line/adapter.py'
_adapter_spec=importlib.util.spec_from_file_location('fetc_wait_native_line_fixture',_adapter_path)
_native_line=importlib.util.module_from_spec(_adapter_spec)
sys.modules[_adapter_spec.name]=_native_line
_adapter_spec.loader.exec_module(_native_line)
verify_line_signature=_native_line.verify_line_signature


class WaitingPluginTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_error_never_exposes_transport_or_secret_text(self):
        spec=importlib.util.spec_from_file_location('waiting_plugin_health',Path(__file__).resolve().parents[2]/'plugin/__init__.py')
        plugin=importlib.util.module_from_spec(spec);spec.loader.exec_module(plugin)
        self.assertEqual(plugin.public_live_error(SimpleNamespace(last_error='sensitive URL')),'live_operation_blocked')
        self.assertEqual(plugin.public_live_error(SimpleNamespace(last_error='approval_expired_requires_fresh_query')),'approval_expired_requires_fresh_query')
        self.assertIsNone(plugin.public_live_error(None))

    async def test_factory_wires_waiting_when_live_unavailable_and_authenticated_ready(self):
        policy=SimpleNamespace(user='owner',bot='bot'); captured=[]; sent=[]; core=[]; dispatched=[]
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp); private=home/'private'; private.mkdir(mode=0o700)
            real_wait=waiting.WaitingRuntime; real_handoff=waiting.CronHandoff
            def make_wait(*a,**kw):
                rt=real_wait(*a,**kw); captured.append(rt); return rt
            fake_e=SimpleNamespace(Policy=lambda data:policy,private_json=lambda p:{})
            spec=importlib.util.spec_from_file_location('waiting_plugin',Path(__file__).resolve().parents[2]/'plugin/__init__.py')
            plugin=importlib.util.module_from_spec(spec);spec.loader.exec_module(plugin)
            factories=[]
            with patch.dict(sys.modules,{'hermes_constants':SimpleNamespace(get_hermes_home=lambda:Path.home()/'.hermes')}):
                plugin.register(SimpleNamespace(register_platform_handler=lambda p,f:factories.append(f)))
            class Adapter:
                _hermes_profile_name='default'; _bot_user_id='bot'; allowed_users={'owner'}
                channel_secret='test'; channel_access_token='fixture'; webhook_path='/line'; is_connected=True
                async def _dispatch_event(s,e): dispatched.append(e)
            adapter=Adapter(); app=web.Application()
            async def handler(req): core.extend(json.loads(await req.read())['events']); return web.Response(text='core')
            app.router.add_post('/line',handler)
            with patch.object(bridge,'PRIVATE',private), patch.object(bridge,'load_executor_module',lambda:fake_e), \
                    patch.object(live,'LiveRuntime',side_effect=RuntimeError('offline unavailable')), \
                    patch.object(io,'LinePush',lambda *a:lambda payload,key:sent.append((payload,key)) or {'message_id':'1001'}), \
                    patch.object(waiting,'WaitingRuntime',make_wait), \
                    patch.object(waiting,'ClearingProbe',lambda p:lambda:False), \
                    patch.object(waiting,'CronHandoff',lambda h,p:real_handoff(home,p)):
                factories[0](app,adapter)
            self.assertEqual(len(captured),1,'factory must wire durable waiting even without live')
            rt=captured[0]; record=rt.notice('ABC-123',['B1'],21)
            ordinary={'type':'message','message':{'type':'text','text':'hello'}}
            event={'type':'postback','mode':'active','timestamp':int(rt.clock()*1000),'source':{'type':'user','userId':'owner'},
                'postback':{'data':waiting.PREFIX+'ready:'+record['id']}}
            async with TestClient(TestServer(app)) as client:
                health=await (await client.get('/line/fetc-payment/health')).json()
                self.assertEqual(health.get('waiting_flow_version'),1)
                self.assertEqual(health.get('multi_bill_flow_version'),0,'no capability advertised without live runtime')
                self.assertFalse(health['live_available'])
                self.assertIn('live_error',health)
                # Disabled/idle ordinary path does not introduce verification.
                response=await client.post('/line',json={'events':[ordinary]},headers={'X-Line-Signature':'invalid'})
                self.assertEqual(await response.text(),'core')
                async def post(events,valid=True,destination='bot'):
                    raw=json.dumps({'destination':destination,'events':events}).encode()
                    sig=base64.b64encode(hmac.digest(b'test',raw,'sha256')).decode() if valid else 'invalid'
                    return await client.post('/line',data=raw,headers={'X-Line-Signature':sig})
                self.assertEqual((await post([event],False)).status,401)
                self.assertEqual((await post([event],destination='other')).status,400)
                for changes in [dict(source={'type':'user','userId':'other'}),dict(source={'type':'group','groupId':'owner'}),dict(mode='standby'),dict(timestamp=1)]:
                    self.assertEqual((await post([dict(event,**changes)])).status,200)
                    self.assertEqual(rt.inspect(record['id'])['state'],'waiting')
                self.assertEqual((await post([event,ordinary])).status,200)
                self.assertEqual(rt.inspect(record['id'])['state'],'queued')
                self.assertEqual((await post([event])).status,200)
                adapter.is_connected=False
                record2=rt.notice('XYZ-789',['B2'],3)
                later=dict(event,postback={'data':waiting.PREFIX+'ready:'+record2['id']})
                self.assertEqual((await post([later,ordinary])).status,503)
                self.assertEqual(rt.inspect(record2['id'])['state'],'waiting')
            from cron import jobs
            with jobs.use_cron_store(home): found=jobs.load_jobs()
            self.assertEqual(len(found),1)
            self.assertEqual(dispatched,[ordinary,ordinary])
            self.assertEqual(core,[ordinary])
