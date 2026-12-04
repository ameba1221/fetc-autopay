"""Full multi executor/worker offline flow with explicit provider evidence."""
import tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import executor
from test_executor import CONFIG, ExecutorFixture
from test_chrome_worker_flow import Clock, FakeChrome, cw
BILLS=['0000000003N','0000000004N']; PLATE='ABC-1234'
class MultiChrome(FakeChrome):
    def native(self,payload):
        if payload['mode']=='inspect':return dict(ok=True,plate=PLATE,bill_refs=list(reversed(BILLS)),total=17,bank='812')
        assert payload.get('bill_refs')==BILLS and 'bill' not in payload
        self.native_fills+=1;return {'filled':True}
    def bank(self):
        b=super().bank(); b.update(amount='17.00',sequence='fixture-provider',authcode='fixture-bank'); return b
    def site(self):
        s=super().site()
        if self.page=='result':s.update(amount=17,total=17,bill_refs=BILLS,sequence='fixture-provider',authcode='fixture-bank',receipt='fixture-receipt')
        return s
    def script(self,js,tab):
        if js.startswith('/* bound-confirm */'):
            return super().script(cw.CLICK_CONFIRM,tab)
        if js is cw.CONFIRM_PROBE:return dict(url=cw.FETC_ORIGIN+'/UX0604Repay/UX060402RepayConfirm',vehicle=PLATE,amount=17,total=17,masked='4111-11**-****-1234',bill_refs=self.confirm_refs,bank='812')
        if js is cw.PAID_ROWS:
            return [[self.today,'4元',BILLS[0],'信用卡',''],[self.today,'13元',BILLS[1],'信用卡',''],[self.today,'99元','OTHER','信用卡','']]
        return super().script(js,tab)
class MultiWorkerTests(ExecutorFixture,unittest.TestCase):
    def setUp(self):
        self.chrome=MultiChrome();self.chrome.native_fills=0;self.chrome.confirm_refs=BILLS
        self.clock=Clock();t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup)
        for k,v in [('_chrome_script',self.chrome.script),('_run_native',self.chrome.native),('list_tabs',self.chrome.tabs),('time',self.clock),('STATE_PATH',Path(t.name)/'worker.json')]:
            p=patch.object(cw,k,v);p.start();self.addCleanup(p.stop)
        self.chrome.today=cw._taipei_date();self.worker=cw.ChromeWorker();super().setUp()
        self.payment=executor.stage_bill(self.directory,self.policy(),dict(origin=cw.FETC_ORIGIN,merchant='fetc',plate=PLATE,bill_refs=BILLS,currency='TWD',amount_twd=17))['id']
        self.store.activate(self.payment,list(reversed(BILLS)))
    def policy(self):return executor.Policy(dict(CONFIG,require_cvv=True,fetc_live_limit_twd=100))
    def reopen(self):return executor.LiveExecutor(self.directory,self.policy(),self.worker,lambda:self.time)
    def derived_receipt(self,rows=None):
        rows=rows or [[self.chrome.today,'4元',BILLS[0],'信用卡',''],[self.chrome.today,'13元',BILLS[1],'信用卡','']]
        return cw.derive_history_receipt(rows,BILLS,17,self.chrome.today)[0]
    def to_final_ok(self):
        self.assertEqual(self.start()['state'],'awaiting_bank')
        self.assertEqual(self.store.advance(self.payment)['state'],'awaiting_final')
        self.deliver(self.event(data=self.send_prompt(self.payment,'1002')));self.chrome.app_approved=True
    def advance_with(self,**overrides):
        original=self.chrome.script
        def script(js,tab):
            for name,value in overrides.items():
                if js is getattr(cw,name):return value
            return original(js,tab)
        with patch.object(cw,'_chrome_script',script):return self.store.advance(self.payment)['state']
    def start(self):
        self.deliver(self.event(data=self.send_prompt(self.payment,'1001')))
        request=self.store.cvv_link(self.payment)['url'].rsplit('/',1)[1]
        return self.store.submit_cvv(request,'123')
    def test_multi_two_signed_gates_exact_receipt_members_without_second_charge(self):
        self.assertEqual(self.start()['state'],'awaiting_bank')
        self.assertEqual(self.store.advance(self.payment)['state'],'awaiting_final')
        self.deliver(self.event(data=self.send_prompt(self.payment,'1002')));self.chrome.app_approved=True
        self.assertEqual(self.store.advance(self.payment)['state'],'paid')
        self.assertEqual(self.reopen().advance(self.payment)['state'],'paid')
        self.assertEqual(self.chrome.native_fills,1);self.assertEqual(self.chrome.final_submits,1)
        with self.store.db() as c:
            row=c.execute('SELECT * FROM live_bindings WHERE id=?',(self.payment,)).fetchone()
        self.assertEqual(row['provider_ref'],'fixture-provider');self.assertEqual(row['bank_ref'],'fixture-bank');self.assertEqual(row['receipt'],self.derived_receipt());self.assertRegex(row['receipt'],r'^history:[0-9a-f]{64}$')

    def test_waiting_signed_ready_through_real_runtime_worker_two_gates_to_paid(self):
        import contextlib,io,json
        from types import SimpleNamespace
        import fetc_live_start as start
        import fetc_live_runtime as live
        from fetc_waiting_runtime import WaitingRuntime,PendingProbe
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);private=root/'executor';sent=[]
            rt=live.LiveRuntime.__new__(live.LiveRuntime);rt.module=executor;rt.policy=self.policy();rt.worker=self.worker
            self.store=executor.LiveExecutor(private,rt.policy,self.worker,lambda:self.time);rt.executor=self.store
            rt.prompt_history=live.NativePromptLedger(root/'prompts.sqlite3')
            rt.send=lambda p,k:sent.append(p) or {'message_id':'1001'}
            rt.inspect_preparation=lambda:dict(plate=PLATE,bill_refs=BILLS,arrears_twd=17,amount_twd=17)
            wait=WaitingRuntime(root/'wait.sqlite3',rt.policy,lambda p,k:{'message_id':'123'},PendingProbe(private/'live-bills.sqlite3'),SimpleNamespace(create=lambda r:{'id':'job'}),clock=lambda:1000)
            record=wait.notice(PLATE,list(reversed(BILLS)),17)
            ready=dict(type='postback',mode='active',timestamp=1000000,source={'type':'user','userId':rt.policy.user},postback={'data':'fetc:wait:v1:ready:'+record['id']})
            raw=json.dumps({'destination':rt.policy.bot,'events':[ready]}).encode()
            wait.receive(raw,self.signature(raw),lambda b,s:self.signature(b)==s)
            wait.finish(record['id'],PLATE,BILLS,17,'new-session','123',1000)
            with patch.object(live,'PRIVATE',private),contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(start.main([PLATE,'--bills-json',json.dumps(BILLS),'17','123','--wait-id',record['id']],waiting=wait,runtime_factory=lambda tab:rt),0)
            self.payment=wait.inspect(record['id'])['payment_id']
            self.assertEqual(len(sent),1)
            self.assertEqual(self.start()['state'],'awaiting_bank')
            self.assertEqual(self.store.advance(self.payment)['state'],'awaiting_final')
            self.deliver(self.event(data=self.send_prompt(self.payment,'1002')));self.chrome.app_approved=True
            self.assertEqual(self.store.advance(self.payment)['state'],'paid')
            self.assertEqual(self.chrome.final_submits,1);self.assertEqual(self.chrome.native_fills,1)
            self.assertEqual(wait.inspect(record['id'])['bill_ids'],BILLS)
    def test_confirmation_missing_added_duplicate_ids_freeze_before_final_submit(self):
        self.chrome.confirm_refs=[BILLS[0]]
        self.assertEqual(self.start()['state'],'needs_review');self.assertEqual(self.chrome.final_submits,0)
    def test_missing_provider_uses_labelled_attempt_id_not_a_bill(self):
        old=self.chrome.bank
        self.chrome.bank=lambda:dict(old(),sequence='',authcode='')
        self.assertEqual(self.start()['state'],'awaiting_bank')
        ref=cw._State.get(self.payment)['provider_ref']
        self.assertEqual(ref,'attempt:'+self.payment)
        self.assertFalse(any(b in ref for b in BILLS))

    def real_result_page(self, **change):
        """2026-11-24 real shape: no bill hidden inputs, no ?s= token, no serial;
        history shows ONE combined row with the 9折 note."""
        bank, site, script = self.chrome.bank, self.chrome.site, self.chrome.script
        self.chrome.bank = lambda: dict(bank(), sequence='', authcode='')
        def result():
            page = site()
            if page.get('path') == cw.RESULT_PATH:
                page.update(bill_refs=[], result_token='', sequence='', authcode='', receipt='', **change)
            return page
        self.chrome.site = result
        self.history = [[self.chrome.today, '17元', '、'.join(BILLS), '信用卡(9折優惠)', '']]
        def rows(js, tab):
            if js is cw.PAID_ROWS:
                return list(self.history)
            return script(js, tab)
        patcher = patch.object(cw, '_chrome_script', rows); patcher.start(); self.addCleanup(patcher.stop)
    def test_real_shaped_result_page_reaches_paid_from_site_history(self):
        self.real_result_page()
        self.to_final_ok()
        self.assertEqual(self.store.advance(self.payment)['state'], 'paid')
        self.assertEqual(self.chrome.final_submits, 1)
        with self.store.db() as c:
            row = c.execute('SELECT * FROM live_bindings WHERE id=?', (self.payment,)).fetchone()
        self.assertRegex(row['receipt'], r'^history:[0-9a-f]{64}$')
        self.assertEqual(cw._State.get(self.payment)['receipt_evidence']['shape'], 'combined')
    def test_result_page_showing_wrong_amount_still_freezes_and_records_step(self):
        self.real_result_page(total=18)
        self.to_final_ok()
        self.assertEqual(self.store.advance(self.payment)['state'], 'needs_review')
        err = cw._State.get(self.payment).get('last_error')
        self.assertEqual((err['step'], err['code']), ('resume_existing_challenge', 'result_amount_mismatch'))
    def test_result_page_showing_other_bills_still_freezes(self):
        self.real_result_page(bill_refs=[BILLS[0], 'OTHER'])
        self.to_final_ok()
        self.assertEqual(self.store.advance(self.payment)['state'], 'needs_review')
    def test_real_shaped_paid_still_requires_history_row(self):
        self.real_result_page()
        self.history = []
        self.to_final_ok()
        self.assertEqual(self.store.advance(self.payment)['state'], 'needs_review')
    def test_result_membership_cannot_be_missing_added_or_duplicate(self):
        binding=dict(plate=PLATE,bill_refs=BILLS,amount_twd=17)
        site=dict(vehicle=PLATE,amount=17,total=17,masked='4111-11**-****-1234',result_token='fixture')
        for refs in (None,[BILLS[0]],BILLS+['OTHER'],BILLS+[BILLS[0]]):
            with self.subTest(refs=refs),self.assertRaises(cw.WorkerError):
                self.worker._verify_result(dict(site,bill_refs=refs),binding)

    def test_cached_bank_proof_cannot_be_rebound_to_an_overlapping_scope(self):
        self.assertEqual(self.start()['state'],'awaiting_bank')
        with self.store.db() as c:expected=self.store.binding(c,self.store.find(c,self.payment))
        record=cw._State.get(self.payment);expected['provider_ref']=record['provider_ref']
        cw._State.put(self.payment,bank_ref='fixture-bank')
        with self.assertRaises(cw.WorkerError):self.worker.bank_approval(dict(expected,bill_refs=[BILLS[0],'OTHER']))

    def test_paid_notice_lists_whole_scope_without_representative_bill(self):
        import fetc_live_runtime as live
        rt=live.LiveRuntime.__new__(live.LiveRuntime);rt.executor=self.store;rt.policy=self.policy();sent=[]
        rt.send=lambda p,k:sent.append(p) or {'message_id':'1'}
        with self.store.db() as c:
            c.execute("UPDATE live_bindings SET receipt='fixture-receipt' WHERE id=?",(self.payment,))
            self.store.move(c,self.payment,'paid')
        rt.report_paid(self.payment)
        for bill in BILLS:self.assertIn(bill,sent[0]['messages'][0]['text'])

    def test_checkout_scope_change_after_approval_never_reaches_native_fill(self):
        original=self.worker.checkout
        self.worker.checkout=lambda pid:dict(original(pid),bill_refs=[BILLS[0],'OTHER'])
        self.assertEqual(self.start()['state'],'needs_review')
        self.assertEqual(self.chrome.native_fills,0);self.assertEqual(self.chrome.final_submits,0)

    def test_bank_scope_mismatch_never_gets_second_approval(self):
        self.assertEqual(self.start()['state'],'awaiting_bank')
        original=self.worker.bank_approval
        self.worker.bank_approval=lambda exp:dict(original(exp),bill_refs=[BILLS[0],'OTHER'])
        self.assertEqual(self.store.advance(self.payment)['state'],'needs_review')

    def test_missing_bank_reference_uses_labelled_challenge_id(self):
        self.assertEqual(self.start()['state'],'awaiting_bank')
        original=self.chrome.bank;self.chrome.bank=lambda:dict(original(),authcode='')
        self.assertEqual(self.store.advance(self.payment)['state'],'awaiting_final')
        self.assertEqual(cw._State.get(self.payment)['bank_ref'],'challenge:'+self.payment)

    def test_bank_same_time_amount_card_but_different_provider_freezes(self):
        self.assertEqual(self.start()['state'],'awaiting_bank')
        original=self.chrome.bank;self.chrome.bank=lambda:dict(original(),sequence='different-provider')
        self.assertEqual(self.store.advance(self.payment)['state'],'needs_review')

    def test_receipt_membership_partial_never_marks_paid(self):
        self.assertEqual(self.start()['state'],'awaiting_bank')
        self.assertEqual(self.store.advance(self.payment)['state'],'awaiting_final')
        self.deliver(self.event(data=self.send_prompt(self.payment,'1002')));self.chrome.app_approved=True
        original=self.chrome.script
        def script(js,tab):
            if js is cw.PAID_ROWS:return [[self.chrome.today,'17元',BILLS[0],'信用卡','']]
            return original(js,tab)
        with patch.object(cw,'_chrome_script',script):self.assertEqual(self.store.advance(self.payment)['state'],'needs_review')
        self.assertEqual(self.chrome.final_submits,1)

    def test_confirmation_added_duplicate_ids_and_wrong_bank_fail_closed(self):
        binding=dict(plate=PLATE,bill_refs=BILLS,amount_twd=17)
        base=dict(vehicle=PLATE,amount=17,total=17,masked='4111-11**-****-1234',bill_refs=BILLS,bank='812')
        for detail in (dict(base,bill_refs=BILLS+['OTHER']),dict(base,bill_refs=BILLS+[BILLS[0]]),dict(base,bank='000'),dict(base,hidden_total=18),dict(base,hidden_plate='OTHER-CAR')):
            with self.subTest(detail=detail),self.assertRaises(cw.WorkerError):self.worker._verify_confirmation(detail,binding)

    def test_result_references_must_match_pinned_transaction_before_cache(self):
        binding=dict(payment_id=self.payment,plate=PLATE,bill_refs=BILLS,amount_twd=17)
        expected=dict(binding,provider_ref='fixture-provider',bank_ref='fixture-bank')
        site=dict(origin=cw.FETC_ORIGIN,path=cw.RESULT_PATH,success=True,vehicle=PLATE,
                  amount=17,total=17,masked='4111-11**-****-1234',result_token='fixture',
                  bill_refs=BILLS,sequence='fixture-provider',authcode='fixture-bank',receipt='fixture-receipt')
        cw._State.put(self.payment,binding=binding,tab='123',provider_ref='fixture-provider',bank_ref='fixture-bank')
        for field in ('sequence','authcode'):
            for value in (['ambiguous'],):
                with self.subTest(field=field,value=value),patch.object(self.worker,'_site',return_value=dict(site,**{field:value})):
                    with self.assertRaises(cw.WorkerError):self.worker.resume_existing_challenge(expected)
                    self.assertNotIn('result_ref',cw._State.get(self.payment))
        for field in ('sequence','authcode'):
            with self.subTest(field=field),patch.object(self.worker,'_site',return_value=dict(site,**{field:'WRONG'})):
                with self.assertRaises(cw.WorkerError):self.worker.resume_existing_challenge(expected)
                self.assertNotIn('result_ref',cw._State.get(self.payment))
        with patch.object(self.worker,'_site',return_value=site):
            self.assertEqual(self.worker.resume_existing_challenge(expected),'result_success_verified')
        record=cw._State.get(self.payment)
        self.assertEqual(record['result_evidence']['sequence'],'fixture-provider')
        self.assertEqual(record['result_evidence']['authcode'],'fixture-bank')
        self.assertNotIn('result_ref',record)
        with patch.object(cw._State,'get',return_value=dict(record,receipt=self.derived_receipt(),receipt_evidence=cw.derive_history_receipt([[self.chrome.today,'4元',BILLS[0],'信用卡',''],[self.chrome.today,'13元',BILLS[1],'信用卡','']],BILLS,17,self.chrome.today)[1])):
            for change in ({'provider_ref':'WRONG'},{'bank_ref':'WRONG'}):
                with self.assertRaises(cw.WorkerError):self.worker.reconcile_read_only(dict(expected,**change))

    def test_legacy_unbound_receipt_cache_is_not_multi_paid_proof(self):
        binding=dict(payment_id=self.payment,plate=PLATE,bill_refs=BILLS,amount_twd=17)
        cw._State.put(self.payment,binding=binding,tab='123',receipt='WRONG',result_ref='WRONG')
        with self.assertRaises(cw.WorkerError):
            self.worker.reconcile_read_only(dict(binding,provider_ref='fixture-provider',bank_ref='fixture-bank'))

    # ---- approved change 2: receipt derived from observed paid-history rows ----
    def test_multi_receipt_is_derived_from_rows_and_evidence_is_persisted(self):
        self.to_final_ok();self.assertEqual(self.store.advance(self.payment)['state'],'paid')
        record=cw._State.get(self.payment)
        self.assertEqual(record['receipt'],self.derived_receipt())
        self.assertEqual(record['receipt_evidence']['shape'],'per_bill')
        self.assertEqual([r[2] for r in record['receipt_evidence']['rows']],BILLS)  # the unrelated OTHER row is not counted
        self.assertNotIn('result_ref',record)

    def test_multi_combined_history_row_shape_is_accepted_and_hash_differs(self):
        rows=[[self.chrome.today,'17元',BILLS[1]+','+BILLS[0],'信用卡(9折優惠)','']]
        self.to_final_ok();self.assertEqual(self.advance_with(PAID_ROWS=rows),'paid')
        record=cw._State.get(self.payment)
        self.assertEqual(record['receipt'],self.derived_receipt(rows));self.assertEqual(record['receipt_evidence']['shape'],'combined')
        self.assertNotEqual(record['receipt'],self.derived_receipt())

    def test_multi_history_conflicts_never_mark_paid(self):
        t=self.chrome.today
        cases={'missing_one':[[t,'17元',BILLS[0],'信用卡','']],
               'yesterday':[['2026/11/01','4元',BILLS[0],'信用卡',''],[t,'13元',BILLS[1],'信用卡','']],
               'wrong_method':[[t,'4元',BILLS[0],'信用卡',''],[t,'13元',BILLS[1],'現金','']],
               'extra_bill':[[t,'38元',BILLS[0]+','+BILLS[1]+',OTHER','信用卡','']],
               'amount_mismatch':[[t,'4元',BILLS[0],'信用卡',''],[t,'14元',BILLS[1],'信用卡','']],
               'ambiguous':[[t,'4元',BILLS[0],'信用卡',''],[t,'17元',BILLS[0]+','+BILLS[1],'信用卡','']],
               'duplicate':[[t,'4元',BILLS[0],'信用卡',''],[t,'4元',BILLS[0],'信用卡',''],[t,'13元',BILLS[1],'信用卡','']]}
        for name,rows in cases.items():
            with self.subTest(name=name):
                self.setUp();self.to_final_ok()
                self.assertEqual(self.advance_with(PAID_ROWS=rows),'needs_review')
                self.assertNotIn('receipt',cw._State.get(self.payment))
                self.assertEqual(self.chrome.final_submits,1)

    def test_multi_still_unpaid_bill_blocks_paid_even_with_full_history(self):
        for name,unpaid in {'input':{'refs':[BILLS[1]],'cells':[]},'cell':{'refs':[],'cells':[BILLS[0]]},
                            'readability':{'refs':[],'cells':[],'path':'/Other'}}.items():
            with self.subTest(name=name):
                self.setUp();self.to_final_ok()
                self.chrome.unpaid.update(unpaid)
                self.assertEqual(self.store.advance(self.payment)['state'],'needs_review')
                self.assertNotIn('receipt',cw._State.get(self.payment))

    def test_other_unpaid_bills_for_the_same_vehicle_do_not_block_when_scope_is_paid(self):
        self.to_final_ok();self.chrome.unpaid.update(refs=['0000000005N'],cells=['0000000005N'],rows=['0000000005N'],none=False)
        original=self.chrome.site
        def site():
            page=original()
            if page.get('path')=='/Member':page['due']=5
            return page
        self.chrome.site=site
        self.assertEqual(self.store.advance(self.payment)['state'],'paid')

    def test_due_zero_with_listed_unpaid_or_due_positive_with_empty_list_is_contradiction(self):
        for refs,due in (([ 'OTHER'],0),([],5)):
            with self.subTest(refs=refs,due=due):
                self.setUp();self.to_final_ok();self.chrome.unpaid.update(refs=refs)
                original=self.chrome.site
                def site(original=original,due=due):
                    page=original()
                    if page.get('path')=='/Member':page['due']=due
                    return page
                self.chrome.site=site
                self.assertEqual(self.store.advance(self.payment)['state'],'needs_review')

    def test_receipt_changes_when_observed_rows_differ_through_the_worker(self):
        self.to_final_ok();self.assertEqual(self.store.advance(self.payment)['state'],'paid')
        first=cw._State.get(self.payment)['receipt']
        self.setUp();self.to_final_ok()
        rows=[[self.chrome.today,'5元',BILLS[0],'信用卡',''],[self.chrome.today,'12元',BILLS[1],'信用卡','']]
        self.assertEqual(self.advance_with(PAID_ROWS=rows),'paid')
        self.assertNotEqual(first,cw._State.get(self.payment)['receipt'])
