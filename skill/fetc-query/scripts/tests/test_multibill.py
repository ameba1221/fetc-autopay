"""Exact multi scope tracer; temp SQLite, injected browser/LINE only."""
import contextlib, io, json, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import executor as e
from fetc_waiting_runtime import WaitingRuntime, PendingProbe
import fetc_live_runtime as live
import fetc_live_start as start

BILLS=['0000000003N','0000000004N']
PLATE='ABC-1234'
class MultiStartTests(unittest.TestCase):
    def test_completed_slice_advertises_capability_version_one(self):
        self.assertEqual(getattr(live.LiveRuntime,'multi_bill_flow_version',0),1)

    def test_inspector_rejects_ambiguous_union_and_missing_or_wrong_required_bank(self):
        rt=live.LiveRuntime.__new__(live.LiveRuntime);rt.worker=SimpleNamespace(tab_id='123')
        native=dict(ok=True,plate=PLATE,bill_refs=BILLS,total=17,bank='812')
        base=dict(plate=PLATE,bill_refs=BILLS,arrears_twd=17)
        for raw,query in [(dict(native,bill=BILLS[0]),base),(native,dict(base,bill=BILLS[0])),
                          ({k:v for k,v in native.items() if k!='bank'},base),(dict(native,bank='000'),base)]:
            module=SimpleNamespace(_run_native=lambda p:raw,_chrome_script=lambda js,t:query)
            with self.subTest(raw=raw,query=query),patch.object(live,'load_worker_module',return_value=module):
                with self.assertRaisesRegex(Exception,'query_base_unavailable'):rt.inspect_preparation()

    def test_old_single_intent_is_never_widened_to_two_bills(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy=SimpleNamespace(bot='fixture-bot',user='fixture-owner')
            wait=WaitingRuntime(Path(tmp)/'wait.sqlite3',policy,lambda p,k:{'message_id':'123'},lambda:False,SimpleNamespace(create=lambda r:{'id':'job'}),clock=lambda:1000)
            old=wait.notice(PLATE,[BILLS[0]],4);wait.resume(old['id'])
            self.assertEqual(wait.finish(old['id'],PLATE,BILLS,17,'session','123',1000)['state'],'changed')
            with self.assertRaises(Exception):wait.consume(old['id'],PLATE,BILLS,17,'123')
            self.assertEqual(wait.inspect(old['id'])['bill_ids'],[BILLS[0]])
            self.assertEqual(wait.inspect(old['id'])['total'],4)

    def test_signed_ready_exact_scope_to_native_prompt_without_payment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); private=root/'executor'; sent=[]
            policy=e.Policy({'line_user_id':'U'+'1'*32,'line_bot_id':'U'+'2'*32,'merchants':{'fetc':100},'require_cvv':True,'fetc_live_limit_twd':100})
            worker=SimpleNamespace(tab_id='123',checkout=lambda pid:dict(payment_id=pid,origin='https://www.fetc.net.tw',merchant='fetc',plate=PLATE,bill_refs=BILLS,currency='TWD',amount_twd=17,card_id=e.LiveExecutor.card_id,last4='1234'))
            rt=live.LiveRuntime.__new__(live.LiveRuntime); rt.worker=worker; rt.module=e; rt.policy=policy
            rt.executor=e.LiveExecutor(private,policy,worker=worker,clock=lambda:1000000)
            rt.prompt_history=live.NativePromptLedger(root/'prompts.sqlite3')
            rt.send=lambda p,k:sent.append(p) or {'message_id':'456'}
            notices=[]
            wait=WaitingRuntime(root/'wait.sqlite3',policy,lambda p,k:notices.append(p) or {'message_id':'123'},PendingProbe(private/'live-bills.sqlite3'),SimpleNamespace(create=lambda r:{'id':'job'}),clock=lambda:1000)
            r=wait.notice(PLATE,list(reversed(BILLS)),17)
            raw=json.dumps({'destination':policy.bot,'events':[{'type':'postback','mode':'active','source':{'type':'user','userId':policy.user},'timestamp':1000000,'postback':{'data':'fetc:wait:v1:ready:'+r['id']}}]}).encode()
            wait.receive(raw,'fixture-signature',lambda b,s:b==raw and s=='fixture-signature')
            self.assertEqual(wait.finish(r['id'],PLATE,BILLS,17,'session','123',1000)['state'],'verified')
            module=SimpleNamespace(_run_native=lambda p:dict(ok=True,plate=PLATE,bill_refs=list(reversed(BILLS)),total=17,bank='812'),_chrome_script=lambda js,t:dict(plate=PLATE,bill_refs=BILLS,arrears_twd=17))
            argv=[PLATE,'--bills-json',json.dumps(list(reversed(BILLS))),'17','123','--wait-id',r['id']]
            with patch.object(live,'PRIVATE',private),patch.object(live,'load_worker_module',return_value=module),contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(start.main(argv,waiting=wait,runtime_factory=lambda t:rt),0)
                self.assertEqual(start.main(argv,waiting=wait,runtime_factory=lambda t:rt),2)
            record=wait.inspect(r['id']); pid=record['payment_id']
            self.assertEqual(rt.executor.status(pid)['state'],'awaiting_first')
            with rt.executor.db() as c: binding=rt.executor.binding(c,rt.executor.find(c,pid))
            self.assertEqual(binding['bill_refs'],BILLS); self.assertNotIn('bill_ref',binding)
            self.assertEqual(len(sent),1)
            for b in BILLS:
                self.assertIn(b,json.dumps(sent));self.assertIn(b,json.dumps(notices))
            self.assertEqual(len(sent[0]['messages']),1)  # one approval card, no separate text
            self.assertIn('NT$17',sent[0]['messages'][0]['template']['text'])
            self.assertEqual(record['claim_provenance'],'signed_line')
