"""Offline waiting -> live-start acceptance, no credentials/site/real DB."""
import contextlib
import io
import json
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from fetc_waiting_runtime import WaitingRuntime

class LiveStartGateTests(unittest.TestCase):
    def test_live_start_consumes_persisted_binding_once_and_uses_actual_fee_total(self):
        import fetc_live_start
        with tempfile.TemporaryDirectory() as tmp:
            wait=WaitingRuntime(Path(tmp)/'waiting.sqlite3',SimpleNamespace(user='owner',bot='bot'),
                lambda *a:{'message_id':'123'},lambda:False,SimpleNamespace(create=lambda r:{'id':'job'}),clock=lambda:1000)
            r=wait.notice('ABC-123',['B1'],21); wait.resume(r['id'])
            wait.finish(r['id'],'ABC-123',['B1'],21,'fresh','123',1000)
            calls=[]
            class Runtime:
                def inspect_preparation(s): return {'plate':'ABC-123','bill_ref':'B1','arrears_twd':21,'amount_twd':23}
                def stage(s,*args):
                    self.assertEqual(wait.inspect(r['id'])['state'],'preparing')
                    calls.append(('stage',args)); return {'id':'payment'}
                def activate(s,*args): calls.append(('activate',args)); return {'id':'payment','state':'awaiting_first'}
                def send_prompt(s,*args): calls.append(('prompt',args)); return {'state':'prompt_sent'}
            def factory(tab): calls.append(('tab',tab)); return Runtime()
            argv=['ABC-123','B1','23','123','--wait-id',r['id']]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(fetc_live_start.main(argv,waiting=wait,runtime_factory=factory),0)
                self.assertEqual(fetc_live_start.main(argv,waiting=wait,runtime_factory=factory),2)
            self.assertEqual([v for k,v in calls if k=='stage'],[('ABC-123','B1',23)])
            self.assertEqual(len([k for k,v in calls if k=='prompt']),1)
            self.assertEqual(wait.inspect(r['id'])['state'],'payment_handoff')

    def test_live_start_rejects_unrelated_binding_inspect_amount_and_new_blocker(self):
        import fetc_live_start
        for mode in ('plate','bill','tab','arrears','fee','blocker','age'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as tmp:
                now=[1000]; blocked=[False]; stages=[]
                wait=WaitingRuntime(Path(tmp)/'waiting.sqlite3',SimpleNamespace(user='owner',bot='bot'),
                    lambda *a:{'message_id':'123'},lambda:blocked[0],SimpleNamespace(create=lambda r:{'id':'job'}),clock=lambda:now[0])
                r=wait.notice('ABC-123',['B1'],21); wait.resume(r['id'])
                wait.finish(r['id'],'ABC-123',['B1'],21,'fresh','123',1000)
                observed={'plate':'ABC-123','bill_ref':'B1','arrears_twd':21,'amount_twd':23}
                def inspect():
                    if mode=='blocker': blocked[0]=True
                    if mode=='age': now[0]+=__import__('fetc_waiting_runtime').FRESH_SECONDS+1
                    return observed
                rt=SimpleNamespace(inspect_preparation=inspect,stage=lambda *a:stages.append(a))
                argv=['XYZ-789' if mode=='plate' else 'ABC-123','other' if mode=='bill' else 'B1',
                    '24' if mode=='fee' else '23','other' if mode=='tab' else '123','--wait-id',r['id']]
                if mode=='arrears': observed['arrears_twd']=22
                with contextlib.redirect_stdout(io.StringIO()):
                    result=fetc_live_start.main(argv,waiting=wait,runtime_factory=lambda tab:rt)
                self.assertEqual(result,2); self.assertEqual(stages,[])

    def test_preparation_inspector_reads_pinned_base_amount_separately_from_native_total(self):
        from fetc_live_runtime import LiveRuntime
        worker=SimpleNamespace(tab_id='123')
        rt=LiveRuntime.__new__(LiveRuntime); rt.worker=worker
        raw={'ok':True,'plate':'ABC-123','bill':'B1','total':23}
        base={'plate':'ABC-123','bill':'B1','arrears_twd':21}
        module=SimpleNamespace(_run_native=lambda p:raw,
            _chrome_script=lambda script,tab:self.assertEqual(tab,'123') or base)
        with patch('fetc_live_runtime.load_worker_module',return_value=module,create=True):
            self.assertEqual(rt.inspect_preparation(),{'plate':'ABC-123','bill_ref':'B1','arrears_twd':21,'amount_twd':23})
            base['bill']='unrelated'
            with self.assertRaisesRegex(Exception,'query_base_unavailable'): rt.inspect_preparation()
            base['bill']='B1'; base['arrears_twd']=None
            with self.assertRaisesRegex(Exception,'query_base_unavailable'): rt.inspect_preparation()

    def test_real_executor_sandbox_waiting_to_native_prompt_not_approval(self):
        # The repository's own executor (payment-executor/ is on sys.path in
        # tools/run_tests.sh), never the copy installed on this machine.
        import fetc_live_start
        import fetc_live_runtime as live
        from fetc_waiting_runtime import PendingProbe
        import executor as e
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); private=root/'executor'; sent=[]
            policy=e.Policy({'line_user_id':'U'+'1'*32,'line_bot_id':'U'+'2'*32,
                'merchants':{'fetc':500},'require_cvv':True,'fetc_live_limit_twd':500})
            class Worker:
                tab_id='123'
                def checkout(s,pid):
                    return {'payment_id':pid,'origin':'https://www.fetc.net.tw','merchant':'fetc',
                        'plate':'ABC-123','bill_ref':'B1','currency':'TWD','amount_twd':23,
                        'card_id':e.LiveExecutor.card_id,'last4':e.LiveExecutor.last4}
            rt=live.LiveRuntime.__new__(live.LiveRuntime)
            rt.worker=Worker(); rt.module=e; rt.policy=policy
            rt.executor=e.LiveExecutor(private,policy,worker=rt.worker,clock=lambda:1000000)
            rt.prompt_history=live.NativePromptLedger(root/'prompts.sqlite3')
            rt.send=lambda payload,key:sent.append(payload) or {'message_id':'456'}
            wait=WaitingRuntime(root/'waiting.sqlite3',policy,lambda *a:{'message_id':'123'},
                PendingProbe(private/'live-bills.sqlite3'),SimpleNamespace(create=lambda r:{'id':'job'}),clock=lambda:1000)
            r=wait.notice('ABC-123',['B1'],21); wait.resume(r['id'])
            wait.finish(r['id'],'ABC-123',['B1'],21,'session','123',1000)
            module=SimpleNamespace(_run_native=lambda p:{'ok':True,'plate':'ABC-123','bill':'B1','total':23},
                _chrome_script=lambda script,tab:{'plate':'ABC-123','bill':'B1','arrears_twd':21})
            argv=['ABC-123','B1','23','123','--wait-id',r['id']]
            with patch.object(live,'PRIVATE',private),patch.object(live,'load_worker_module',return_value=module), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(fetc_live_start.main(argv,waiting=wait,runtime_factory=lambda tab:rt),0)
                self.assertEqual(fetc_live_start.main(argv,waiting=wait,runtime_factory=lambda tab:rt),2)
            row=wait.inspect(r['id']); status=rt.executor.status(row['payment_id'])
            self.assertEqual(status['state'],'awaiting_first')
            self.assertEqual(status['amount_twd'],23)
            self.assertEqual(row['arrears_twd'],21)
            self.assertEqual(len(sent),1)
            self.assertIn('pe:live:v1:',json.dumps(sent))
            self.assertTrue(wait.blocked())
            second=wait.notice('XYZ-789',['B2'],3)
            self.assertEqual(wait.resume(second['id'])['state'],'held')

    def test_live_start_failure_after_claim_is_not_retryable(self):
        import fetc_live_start
        with tempfile.TemporaryDirectory() as tmp:
            wait=WaitingRuntime(Path(tmp)/'waiting.sqlite3',SimpleNamespace(user='owner',bot='bot'),
                lambda *a:{'message_id':'123'},lambda:False,SimpleNamespace(create=lambda r:{'id':'job'}),clock=lambda:1000)
            r=wait.notice('ABC-123',['B1'],21); wait.resume(r['id'])
            wait.finish(r['id'],'ABC-123',['B1'],21,'fresh','123',1000)
            attempts=[]
            def crash(*args): attempts.append(args); raise OSError('ambiguous')
            rt=SimpleNamespace(inspect_preparation=lambda:{'plate':'ABC-123','bill_ref':'B1','arrears_twd':21,'amount_twd':23},stage=crash)
            argv=['ABC-123','B1','23','123','--wait-id',r['id']]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(fetc_live_start.main(argv,waiting=wait,runtime_factory=lambda tab:rt),2)
                self.assertEqual(fetc_live_start.main(argv,waiting=wait,runtime_factory=lambda tab:rt),2)
            self.assertEqual(wait.inspect(r['id'])['state'],'preparing')
            self.assertEqual(len(attempts),1)

    def test_base_amount_javascript_executes_without_reading_card_fields(self):
        import subprocess
        from fetc_live_runtime import QUERY_BASE_JS
        harness=r'''
const spec=JSON.parse(process.argv[1]);
global.window={}; global.top=window;
global.location={origin:spec.origin || 'https://www.fetc.net.tw',pathname:'/Member'};
global.getComputedStyle=n=>({visibility:'visible'});
const visible={getClientRects:()=>[1]};
const fields={cln:'ABC-123',...(spec.fields || {})};
const form={...visible,method:'post',action:'https://www.fetc.net.tw/UX0604Repay/UX060402RepayConfirm',
 querySelectorAll:sel=>{
   if(sel.includes('billNumber')) return [{name:'billNumber[0].billNo',value:'B1',type:'hidden'}];
   const name=/input\[name="([^"]+)"\]/.exec(sel)?.[1];
   if(!['cln','amount','totalAmount'].includes(name)) throw Error('secret field access');
   return name in fields ? [{value:fields[name]}] : [];
 }};
global.document={forms:[form],querySelectorAll:()=>spec.shown ? [{...visible,textContent:'交易金額',
 nextElementSibling:{...visible,textContent:spec.shown}}] : []};
console.log(eval(process.argv[2]));
'''
        for fields,shown,expected in [({'amount':'21','totalAmount':'23'},None,21),
                ({'amount':'23'},None,None),({},'NT$21元',21),
                ({'amount':'22','totalAmount':'23'},'21元',None),
                ({'amount':'2,100','totalAmount':'2,102'},None,2100)]:
            result=subprocess.run(['/opt/homebrew/bin/node','-e',harness,json.dumps({'fields':fields,'shown':shown}),QUERY_BASE_JS],
                check=True,text=True,capture_output=True)
            self.assertEqual(json.loads(result.stdout)['arrears_twd'],expected)

    def test_missing_wait_id_rejected_before_credentials_or_executor(self):
        path=Path(__file__).parents[1]/'fetc_live_start.py'
        with patch('sys.argv',[str(path),'ABC-123','B1','23','123']), \
                patch('pathlib.Path.read_text',side_effect=AssertionError('no credential reads')), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as e: runpy.run_path(str(path),run_name='__main__')
        self.assertEqual(e.exception.code,2)
