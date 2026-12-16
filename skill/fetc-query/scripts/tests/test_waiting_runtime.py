import concurrent.futures
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

class WaitingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'waiting.sqlite3'
        self.policy=SimpleNamespace(user='owner',bot='bot')
        self.sent=[]; self.jobs=[]; self.now=1000; self.busy=False
    def runtime(self):
        import fetc_waiting_runtime as w
        return w.WaitingRuntime(self.path,self.policy,
            lambda payload,key:self.sent.append((payload,key)) or {'message_id':'1001'},
            lambda: self.busy, None, clock=lambda:self.now)
    def test_same_amount_dedupes_and_amount_change_replaces_card(self):
        rt=self.runtime(); r=rt.notice('ABC-123',['B1'],21)
        self.assertEqual(rt.notice('ABC-123',['B1'],21)['id'],r['id'])
        self.assertEqual(len(self.sent),1)
        new=rt.notice('ABC-123',['B1'],22)
        self.assertNotEqual(new['id'],r['id'])
        self.assertEqual(rt.inspect(r['id'])['state'],'superseded')
        self.assertEqual(new['supersedes'],r['id'])
        self.assertEqual(len(self.sent),2)
        self.assertEqual(rt.notice('ABC-123',['B1'],22)['id'],new['id'])

    def test_finished_generations_never_block_a_new_notice(self):
        for state in ('superseded','payment_handoff','expired','no_arrears','query_failed','changed','held_after_query'):
            with self.subTest(state=state):
                self.sent.clear(); rt=self.runtime(); plate='S-'+str(len(state))+state.replace('_','')[:3].upper()
                r=rt.notice(plate,['B1'],21)
                with rt.db() as c: rt._save(c,rt._get(c,r['id']),state)
                new=rt.notice(plate,['B1'],21)
                self.assertNotEqual(new['id'],r['id'])
                self.assertEqual(new['state'],'waiting')
                self.assertEqual(len(self.sent),2)

    def test_in_progress_notice_is_returned_not_duplicated(self):
        for state in ('dispatching','queued','verified','preparing'):
            with self.subTest(state=state):
                self.sent.clear(); rt=self.runtime(); plate='Q-'+state.replace('_','')[:6].upper()
                r=rt.notice(plate,['B1'],21)
                with rt.db() as c: rt._save(c,rt._get(c,r['id']),state)
                self.assertEqual(rt.notice(plate,['B1'],21)['id'],r['id'])
                self.assertEqual(len(self.sent),1)

    def test_expiry_can_explicitly_supersede_but_ambiguity_cannot(self):
        rt=self.runtime(); r=rt.notice('ABC-123',['B1'],21)
        with rt.db() as c: rt._save(c,r,'delivery_unknown')
        self.assertEqual(rt.notice('ABC-123',['B1'],22)['state'],'delivery_unknown')
        with self.assertRaisesRegex(Exception,'supersession_not_allowed'):
            rt.notice('ABC-123',['B1'],22,supersede=True)
        self.now+=7*86400+1; rt.tick()
        new=rt.notice('ABC-123',['B1'],22)
        self.assertNotEqual(new['id'],r['id'])

    def test_query_amount_is_not_claimed_as_fee_inclusive(self):
        rt=self.runtime(); r=rt.notice('ABC-123',['B1'],21)
        self.assertEqual(r['arrears_twd'],21)
        self.assertIsNone(r['fee_inclusive_total_twd'])
        text=self.sent[0][0]['messages'][0]['template']['text']
        self.assertEqual(text,'遠通欠費 ABC-123\n帳單 B1\n欠費 NT$21')
        known=rt.notice('XYZ-789',['B2'],20,fee_inclusive_total=22)
        self.assertEqual(known['fee_inclusive_total_twd'],22)
        self.assertNotIn('手續費',self.sent[-1][0]['messages'][0]['template']['text'])
        with self.assertRaisesRegex(Exception,'invalid_fee_total'):
            rt.notice('XYZ-780',['B3'],20,fee_inclusive_total=19)

    def test_orphan_query_lease_expires_and_late_job_cannot_verify(self):
        for mode in ('absent','running','finished','lookup_error'):
            with self.subTest(mode=mode):
                rt=self.runtime()
                def find(marker):
                    if mode=='lookup_error': raise OSError('offline')
                    return None if mode=='absent' else {'id':'job','last_status':mode}
                rt.handoff=SimpleNamespace(create=lambda r:{'id':'job'},find=find)
                r=rt.notice('ABC-123',['B'+mode],21); rt.resume(r['id'])
                self.now+=__import__('fetc_waiting_runtime').QUERY_LEASE_SECONDS+1
                other=rt.notice('XYZ-789',['X'+mode],2)
                self.assertEqual(rt.resume(other['id'])['state'],'queued')
                old=rt.inspect(r['id'])
                self.assertEqual(old['state'],'query_expired')
                self.assertIn('job_observation',old)
                late=rt.finish(r['id'],'ABC-123',['B'+mode],21,'s','t',self.now)
                self.assertNotEqual(late['state'],'verified')
                rt.finish(other['id'],failed=True)

    def test_crash_before_create_does_not_lock_forever_or_retry(self):
        rt=self.runtime(); r=rt.notice('ABC-123',['B1'],21)
        calls=[]
        def create(r): calls.append(r['id']); raise OSError('crash')
        rt.handoff=SimpleNamespace(create=create,find=lambda marker:None)
        with self.assertRaisesRegex(Exception,'handoff_delivery_unknown'): rt.resume(r['id'])
        self.now+=__import__('fetc_waiting_runtime').QUERY_LEASE_SECONDS+1; rt.tick(); rt.resume(r['id'])
        self.assertEqual(rt.inspect(r['id'])['state'],'query_expired')
        self.assertEqual(calls,[r['id']])

    def test_verified_finish_replay_rechecks_arguments_expiry_and_blockers(self):
        rt=self.runtime(); rt.handoff=SimpleNamespace(create=lambda r:{'id':'job'})
        r=rt.notice('ABC-123',['B1'],21); rt.resume(r['id'])
        rt.finish(r['id'],'ABC-123',['B1'],21,'s','t',self.now)
        with self.assertRaisesRegex(Exception,'wrong_vehicle'):
            rt.finish(r['id'],'XYZ-789',['B1'],21,'s','t',self.now)
        self.busy=True
        self.assertEqual(rt.finish(r['id'],'ABC-123',['B1'],21,'s','t',self.now)['state'],'held_after_query')
        self.busy=False
        with rt.db() as c: rt._save(c,rt._get(c,r['id']),'verified')
        self.now+=7*86400+1
        self.assertEqual(rt.finish(r['id'],'ABC-123',['B1'],21,'s','t',self.now)['state'],'expired')

    def test_consume_is_one_use_and_exact_fresh_single_bill(self):
        rt=self.runtime(); rt.handoff=SimpleNamespace(create=lambda r:{'id':'job'})
        r=rt.notice('ABC-123',['B1'],21); rt.resume(r['id'])
        rt.finish(r['id'],'ABC-123',['B1'],21,'session','tab',self.now)
        for args in [('XYZ-789',['B1'],21,'tab'),('ABC-123',['other'],21,'tab'),
                     ('ABC-123',['B1'],22,'tab'),('ABC-123',['B1'],21,'other')]:
            with self.assertRaisesRegex(Exception,'waiting_binding_mismatch'): rt.consume(r['id'],*args)
        self.busy=True
        with self.assertRaisesRegex(Exception,'payment_blocked'): rt.consume(r['id'],'ABC-123',['B1'],21,'tab')
        self.busy=False
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            def claim(_):
                try:return rt.consume(r['id'],'ABC-123',['B1'],21,'tab')['state']
                except Exception:return 'blocked'
            states=list(pool.map(claim,range(4)))
        self.assertEqual(states.count('preparing'),1)
        self.assertEqual(states.count('blocked'),3)
        self.assertEqual(rt.inspect(r['id'])['state'],'preparing')
        self.now+=1000; rt.tick()
        self.assertEqual(rt.inspect(r['id'])['state'],'preparing')

    def test_consume_rejects_stale_and_accepts_exact_multibill_prevents_parallel_query(self):
        rt=self.runtime(); rt.handoff=SimpleNamespace(create=lambda r:{'id':'job'})
        r=rt.notice('ABC-123',['B1'],21); rt.resume(r['id'])
        rt.finish(r['id'],'ABC-123',['B1'],21,'session','tab',self.now)
        second=rt.notice('XYZ-789',['B2'],2)
        self.assertEqual(rt.resume(second['id'])['state'],'held')
        self.now+=__import__('fetc_waiting_runtime').FRESH_SECONDS+1
        with self.assertRaisesRegex(Exception,'stale_waiting_proof'): rt.consume(r['id'],'ABC-123',['B1'],21,'tab')
        multi=rt.notice('ABC-123',['B3','B4'],21); rt.resume(multi['id'])
        rt.finish(multi['id'],'ABC-123',['B3','B4'],21,'session2','tab2',self.now)
        with self.assertRaisesRegex(Exception,'waiting_binding_mismatch'): rt.consume(multi['id'],'ABC-123',['B3'],21,'tab2')
        self.assertEqual(rt.consume(multi['id'],'ABC-123',['B4','B3'],21,'tab2')['state'],'preparing')

    def test_cli_truthful_amount_flags_and_explicit_supersede(self):
        import contextlib, io
        import fetc_waiting
        rt=self.runtime(); output=io.StringIO()
        with contextlib.redirect_stdout(output):
            result=fetc_waiting.main(['notice','ABC-123','--bills-json','["B1"]','--amount','21','--fee-inclusive-total','23'],runtime=rt)
        self.assertEqual(result,0)
        first=json.loads(output.getvalue()); self.assertEqual(first['arrears_twd'],21)
        self.assertEqual(first['fee_inclusive_total_twd'],23)
        self.now+=7*86400+1; rt.tick(); output=io.StringIO()
        with contextlib.redirect_stdout(output):
            result=fetc_waiting.main(['notice','ABC-123','--bills-json','["B1"]','--total','22','--supersede'],runtime=rt)
        self.assertEqual(result,0); self.assertNotEqual(json.loads(output.getvalue())['id'],first['id'])

    def test_local_resume_audits_operator_and_query_prompt_uses_base_amount_and_required_gate(self):
        import fetc_waiting_runtime as w
        from cron import jobs
        rt=self.runtime(); rt.handoff=w.CronHandoff(Path(self.temp.name)/'home',self.policy)
        r=rt.notice('ABC-123',['B1'],21); r=rt.resume(r['id'])
        self.assertEqual(r['claim_provenance'],'local_operator')
        with jobs.use_cron_store(rt.handoff.home): prompt=jobs.get_job(r['job_id'])['prompt']
        self.assertIn('--wait-id',prompt)
        self.assertIn('查詢欠費',prompt)
        self.assertNotIn('所有實際穩定帳單號及含手續費總額',prompt)
        self.assertIn(str(__import__('fetc_waiting_runtime').QUERY_LEASE_SECONDS),prompt)

    def test_multibill_handoff_instructs_exact_intended_scope_and_new_cli(self):
        import fetc_waiting_runtime as w
        from cron import jobs
        rt=self.runtime();rt.handoff=w.CronHandoff(Path(self.temp.name)/'home',self.policy)
        r=rt.notice('ABC-123',['B4','B3'],17);r=rt.resume(r['id'])
        with jobs.use_cron_store(rt.handoff.home):prompt=jobs.get_job(r['job_id'])['prompt']
        self.assertIn('B3',prompt);self.assertIn('B4',prompt)
        self.assertIn('--bills-json',prompt);self.assertIn('不混入',prompt)
        self.assertNotIn('目前只支援單一帳單',prompt)

    def test_late_create_receipt_cannot_resurrect_revoked_query_claim(self):
        rt=self.runtime(); r=rt.notice('ABC-123',['B1'],21)
        def create(record):
            self.now+=__import__('fetc_waiting_runtime').QUERY_LEASE_SECONDS+1; rt.tick(); return {'id':'late-job'}
        rt.handoff=SimpleNamespace(create=create,find=lambda marker:None)
        result=rt.resume(r['id'])
        self.assertEqual(result['state'],'query_expired')
        new=rt.notice('ABC-123',['B1'],21,supersede=True)
        self.assertNotEqual(new['id'],r['id'])

    def test_check_reports_uncertain_preparing_even_without_native_payment(self):
        import contextlib,io
        import fetc_waiting
        rt=self.runtime(); rt.handoff=SimpleNamespace(create=lambda r:{'id':'job'})
        r=rt.notice('ABC-123',['B1'],21); rt.resume(r['id'])
        rt.finish(r['id'],'ABC-123',['B1'],21,'session','tab',self.now)
        rt.consume(r['id'],'ABC-123',['B1'],21,'tab')
        output=io.StringIO()
        with contextlib.redirect_stdout(output): fetc_waiting.main(['check'],runtime=rt)
        self.assertFalse(json.loads(output.getvalue())['payment_allowed'])

    def test_ready_authenticated_atomic_creates_one_real_cron_record(self):
        import fetc_waiting_runtime as w
        from cron import jobs
        home=Path(self.temp.name)/'home'
        handoff=w.CronHandoff(home,self.policy)
        with jobs.use_cron_store(home):
            source=jobs.create_job('query','0 11 * * 1,3,5',name='source',
                provider='fixture-provider',model='fixture-model',
                deliver='line:owner')
        # The re-query copies provider/model from the configured flow-A job.
        site=mock.patch.object(w.fetc_site,'load',return_value=SimpleNamespace(schedule_job_id=source['id']))
        site.start(); self.addCleanup(site.stop)
        rt=self.runtime(); rt.handoff=handoff
        r=rt.notice('ABC-123',['B1'],21)
        event={'type':'postback','mode':'active','timestamp':1001000,'webhookEventId':'event',
               'source':{'type':'user','userId':'owner'},
               'postback':{'data':w.PREFIX+'ready:'+r['id']}}
        raw=json.dumps({'destination':'bot','events':[event]}).encode()
        self.now=1001
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results=list(pool.map(lambda _:rt.receive(raw,'sig',lambda b,s:True),range(6)))
        record=rt.inspect(r['id']); self.assertEqual(record['state'],'queued')
        self.assertEqual(record['claim_provenance'],'signed_line')
        with jobs.use_cron_store(home):
            found=[j for j in jobs.load_jobs() if j['name'].startswith('fetc-ready:')]
        self.assertEqual(len(found),1)
        job=found[0]; self.assertEqual(job['id'],record['job_id'])
        self.assertEqual(job['repeat']['times'],1)
        self.assertEqual(job['deliver'],'line:owner')
        self.assertEqual(job['provider'],'fixture-provider')
        self.assertEqual(job['model'],'fixture-model')
        self.assertIn('fetc_car_form.py',job['prompt'])
        self.assertIn('finish',job['prompt'])
        self.assertIn('不得',job['prompt'])

    def test_crash_after_create_recovers_by_marker_without_recreate(self):
        rt=self.runtime(); r=rt.notice('ABC-123',['B1'],21)
        calls=[]
        class Handoff:
            def create(s,record): calls.append(record['handoff_id']); raise OSError('ambiguous')
            def find(s,marker): return {'id':'recovered-job','name':marker}
        rt.handoff=Handoff()
        with self.assertRaisesRegex(Exception,'handoff_delivery_unknown'): rt.resume(r['id'])
        self.assertEqual(rt.inspect(r['id'])['state'],'dispatching')
        rt.tick(); rt.resume(r['id']); rt.tick()
        self.assertEqual(rt.inspect(r['id'])['job_id'],'recovered-job')
        self.assertEqual(len(calls),1)

    def test_expired_live_prompt_tick_never_renews_or_sends(self):
        from fetc_live_runtime import LiveRuntime
        from unittest.mock import Mock
        rt=LiveRuntime.__new__(LiveRuntime)
        rt.executor=Mock(); rt.executor.clock.return_value=2000
        rt.executor.status.return_value={'state':'awaiting_first'}
        rt.pending_ids=lambda:['live-id']
        rt._pending=lambda:[{'id':'live-id','state':'awaiting_first','sent_id':'123','deadline':1000}]
        rt.send_prompt=Mock(); rt.last_error=None; rt.last_error_at=None
        result=rt.tick()
        rt.send_prompt.assert_not_called()
        self.assertEqual(result['state'],'approval_expired_requires_fresh_query')
        self.assertEqual(rt.last_error,'approval_expired_requires_fresh_query')

    def test_finish_requires_fresh_observation_then_matches_binding(self):
        rt=self.runtime(); r=rt.notice('ABC-123',['B1'],21)
        rt.handoff=SimpleNamespace(create=lambda r:{'id':'job'})
        self.now=1001; rt.resume(r['id']); self.now=1002
        with self.assertRaisesRegex(Exception,'stale_observation'):
            rt.finish(r['id'],'ABC-123',['B1'],21,'session','tab',999)
        result=rt.finish(r['id'],'ABC-123',['B1'],21,'session','tab',1002)
        self.assertEqual(result['state'],'verified')
        self.assertEqual(result['fresh']['tab'],'tab')
        self.assertEqual(rt.resume(r['id'])['state'],'verified')
        self.assertEqual(len(self.sent),1)

    def test_finish_zero_stops_changed_requires_new_notice_failed_stays_failed(self):
        for mode,total,bills,state in [('zero',0,[],'no_arrears'),('changed',22,['B1'],'changed'),('failed',None,None,'query_failed')]:
            with self.subTest(mode=mode):
                rt=self.runtime(); r=rt.notice('ABC-123',['B'+mode],21)
                rt.handoff=SimpleNamespace(create=lambda r:{'id':'job'})
                rt.resume(r['id']); self.now+=1
                result=rt.finish(r['id'],'ABC-123',bills,total,'s','t',int(self.now),failed=mode=='failed')
                self.assertEqual(result['state'],state)
                self.assertEqual(rt.resume(r['id'])['state'],state)
                self.assertEqual(rt.finish(r['id'],failed=True)['state'],state)

    def test_pending_probe_is_read_only_blocks_unknown_and_nonfinal(self):
        import sqlite3
        import fetc_waiting_runtime as w
        path=Path(self.temp.name)/'payments.sqlite3'
        with sqlite3.connect(path) as c:
            c.execute('CREATE TABLE payments(id TEXT,state TEXT)')
            c.execute("INSERT INTO payments VALUES('protected','needs_review')")
        before=path.read_bytes()
        probe=w.PendingProbe(path)
        self.assertTrue(probe())
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(probe.inspect(),[{'id':'protected','state':'needs_review'}])
        rt=self.runtime(); rt.blocked=probe
        r=rt.notice('ABC-123',['B1'],21)
        self.assertEqual(rt.resume(r['id'])['state'],'held')
        with sqlite3.connect(path) as c: c.execute("UPDATE payments SET state='paid'")
        self.assertFalse(probe())
        path.write_bytes(b'bad sqlite')
        with self.assertRaisesRegex(Exception,'payment_status_unavailable'): probe()

    def test_fresh_install_without_payment_db_is_not_blocked(self):
        import sqlite3
        import fetc_waiting_runtime as w
        path=Path(self.temp.name)/'live-bills.sqlite3'
        for probe in (w.PendingProbe(path),w.ClearingProbe(path)):
            self.assertEqual(probe.inspect(),[]); self.assertFalse(probe())
        self.assertFalse(path.exists())  # neither probe creates the database
        with sqlite3.connect(path) as c:  # observe ran first: no payments table yet
            c.execute('CREATE TABLE observed_bills(bill_key TEXT PRIMARY KEY)')
        self.assertFalse(w.ClearingProbe(path)())
        path.unlink(); path.symlink_to(Path(self.temp.name)/'elsewhere')
        with self.assertRaisesRegex(Exception,'payment_status_unavailable'): w.PendingProbe(path)()

    def test_cli_notice_list_resume_finish_and_check(self):
        import contextlib, io
        import fetc_waiting
        rt=self.runtime(); rt.handoff=SimpleNamespace(create=lambda r:{'id':'job'})
        output=io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(fetc_waiting.main(['notice','ABC-123','--bills-json','["B1"]','--total','21'],runtime=rt),0)
        r=json.loads(output.getvalue()); output=io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(fetc_waiting.main(['list'],runtime=rt),0)
        self.assertEqual(json.loads(output.getvalue())[0]['id'],r['id'])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(fetc_waiting.main(['resume',r['id']],runtime=rt),0)
            self.assertEqual(fetc_waiting.main(['finish',r['id'],'--failed'],runtime=rt),0)
            self.assertEqual(fetc_waiting.main(['check'],runtime=rt),0)
        self.assertEqual(rt.inspect(r['id'])['state'],'query_failed')

    def test_history_and_inspect_use_read_only_connections(self):
        import sqlite3
        from unittest.mock import patch
        rt=self.runtime(); record=rt.notice('ABC-123',['B1'],21)
        statements=[]; real_connect=sqlite3.connect
        def tracked(*args,**kw):
            c=real_connect(*args,**kw); c.set_trace_callback(statements.append); return c
        with patch('fetc_waiting_runtime.sqlite3.connect',tracked):
            self.assertEqual(rt.recorded_prompt_ids({'1001'}),{'1001'})
            rt.inspect(record['id'])
        self.assertFalse(any('BEGIN IMMEDIATE' in s for s in statements))
        self.assertTrue(any('query_only' in s for s in statements))

    def test_two_hour_wait_accepts_fresh_tap_not_old_event(self):
        import fetc_waiting_runtime as w
        rt=self.runtime(); record=rt.notice('ABC-123',['B1'],21)
        calls=[]; rt.handoff=SimpleNamespace(create=lambda r:calls.append(r['id']) or {'id':'job'})
        event={'type':'postback','mode':'active','timestamp':1000000,
               'source':{'type':'user','userId':'owner'},'postback':{'data':w.PREFIX+'ready:'+record['id']}}
        self.now=8200
        def receive(e):return rt.receive(json.dumps({'destination':'bot','events':[e]}).encode(),'sig',lambda b,s:True)
        receive(event)
        self.assertEqual(calls,[])
        receive(dict(event,timestamp=8200000))
        self.assertEqual(calls,[record['id']])

    def test_stage_two_reset_after_expired_final_never_regenerates_prompt(self):
        from fetc_live_runtime import LiveRuntime, NativePromptLedger
        from unittest.mock import Mock
        ledger=NativePromptLedger(Path(self.temp.name)/'native.sqlite3')
        ledger.record('id',2)
        ledger=NativePromptLedger(Path(self.temp.name)/'native.sqlite3')
        rt=LiveRuntime.__new__(LiveRuntime); rt.prompt_history=ledger
        rt.executor=Mock(); rt.executor.clock.return_value=9999
        rt.executor.status.return_value={'state':'awaiting_final'}
        rt.pending_ids=lambda:['id']
        rt._pending=lambda:[{'id':'id','state':'awaiting_final','sent_id':None,'deadline':None}]
        rt.send_prompt=Mock(); rt.last_error=None; rt.last_error_at=None
        rt.tick(); rt.tick()
        rt.send_prompt.assert_not_called()

    def test_waiting_holds_other_continuation_until_query_completed(self):
        rt=self.runtime(); calls=[]
        rt.handoff=SimpleNamespace(create=lambda r:calls.append(r['id']) or {'id':'job'})
        first=rt.notice('ABC-123',['B1'],21); second=rt.notice('XYZ-789',['B2'],3)
        rt.resume(first['id'])
        result=rt.resume(second['id'])
        self.assertEqual(result['state'],'held')
        self.assertEqual(calls,[first['id']])
        rt.finish(first['id'],failed=True)
        self.assertEqual(rt.resume(second['id'])['state'],'queued')
        self.assertEqual(calls,[first['id'],second['id']])

    def test_delivery_unknown_dedupes_without_resend_after_restart(self):
        rt=self.runtime()
        def fail(payload,key): self.sent.append((payload,key)); raise OSError('ambiguous')
        rt.send=fail
        with self.assertRaises(OSError): rt.notice('ABC-123',['B1'],21)
        again=self.runtime().notice('ABC-123',['B1'],21)
        self.assertEqual(again['state'],'delivery_unknown')
        self.runtime().tick()
        self.assertEqual(len(self.sent),1)
        self.assertEqual(rt.resume(again['id'])['state'],'delivery_unknown')

    def test_expired_wait_never_renotifies_or_launches(self):
        rt=self.runtime(); r=rt.notice('ABC-123',['B1'],21)
        self.now+=7*86400+1
        self.assertEqual(rt.resume(r['id'])['state'],'expired')
        rt.tick(); self.assertEqual(len(self.sent),1)  # tick never re-notifies by itself
        self.assertFalse(rt.is_armed())
        # The expired button stays dead; a NEW query result gets a new card.
        self.assertEqual(rt.resume(r['id'])['state'],'expired')
        again=self.runtime().notice('ABC-123',['B1'],21)
        self.assertNotEqual(again['id'],r['id']); self.assertEqual(len(self.sent),2)

    def test_payment_appearing_after_query_blocks_finish(self):
        rt=self.runtime(); r=rt.notice('ABC-123',['B1'],21)
        rt.handoff=SimpleNamespace(create=lambda r:{'id':'job'})
        rt.resume(r['id']); self.busy=True
        result=rt.finish(r['id'],'ABC-123',['B1'],21,'s','t',int(self.now))
        self.assertEqual(result['state'],'held_after_query')
        self.assertNotIn('fresh',result)

    def test_expired_queued_record_cannot_verify_even_fresh_observation(self):
        rt=self.runtime(); r=rt.notice('ABC-123',['B1'],21)
        rt.handoff=SimpleNamespace(create=lambda r:{'id':'job'}); rt.resume(r['id'])
        self.now+=7*86400+1
        self.assertEqual(rt.finish(r['id'],'ABC-123',['B1'],21,'s','t',int(self.now))['state'],'expired')

    def test_live_cancel_in_mixed_signed_envelope_still_requires_owner_dm(self):
        from fetc_live_runtime import LiveRuntime
        from unittest.mock import Mock
        import sqlite3
        from contextlib import contextmanager
        path=Path(self.temp.name)/'live.sqlite3'
        with sqlite3.connect(path) as c:
            c.execute('CREATE TABLE payments(id TEXT,token TEXT,deadline INT,state TEXT,sent_id TEXT)')
            c.execute("INSERT INTO payments VALUES('id','known-token',9999999,'awaiting_first','100')")
        @contextmanager
        def db():
            with sqlite3.connect(path) as c:
                c.row_factory=sqlite3.Row; yield c
        rt=LiveRuntime.__new__(LiveRuntime); rt.policy=self.policy
        rt.executor=SimpleNamespace(webhook=lambda *a:{'approved':[]},db=db,cancel=Mock(),clock=lambda:1000000)
        event={'type':'postback','mode':'active','source':{'type':'user','userId':'other'},
               'postback':{'data':'fetc:cancel:1:known-token'}}
        rt.receive(json.dumps({'destination':'bot','events':[event]}).encode(),'s',lambda *a:True)
        rt.executor.cancel.assert_not_called()

    def test_notice_durable_dedupe_no_payment_or_browser(self):
        rt=self.runtime()
        record=rt.notice('ABC-123',['B2','B1'],21,'通行費')
        again=self.runtime().notice('ABC-123',['B1','B2'],21,'different summary')
        self.assertEqual(record['id'],again['id']); self.assertEqual(len(self.sent),1)
        self.assertEqual(record['state'],'waiting')
        self.assertEqual(record['expires_at'],1000+7*86400)
        payload,key=self.sent[0]; self.assertEqual(str(uuid.UUID(key)),key)
        self.assertEqual(payload['to'],'owner')
        self.assertEqual(len(payload['messages']),1)
        card=payload['messages'][0]
        buttons=card['template']['actions']
        self.assertEqual([x['label'] for x in buttons],['現在處理','稍後'])
        self.assertEqual(card['altText'],'遠通欠費 ABC-123 NT$21')
        self.assertNotIn(record['id'],card['template']['text'])
        self.assertEqual(rt.inspect(record['id'])['message_id'],'1001')
