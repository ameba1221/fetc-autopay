"""End-to-end LiveExecutor + ChromeWorker flow against a scripted fake Chrome.

State transitions model the historical flow, but success fixtures supply explicit
provider/bank/receipt references NOT available on the observed real site:
card form -> 交易確認 -> NCCC 3-D Secure (method select -> App push wait)
-> 驗證完成 -> FETC 交易結果 (no transaction id) -> 欠費已繳紀錄.
"""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import executor
from test_executor import CONFIG, ExecutorFixture

spec = importlib.util.spec_from_file_location('chrome_worker', Path(__file__).with_name('chrome_worker.py'))
cw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cw)

PLATE, BILL, AMOUNT = 'ABC-1234', '0000000002N', 21
# What the page-side rule reports after a permitted final click (offline fixture).
FINAL_EVIDENCE = {'rule': 'inferred_from_form_id_and_namespace_not_live_proven', 'form_id': 'confirmform',
                  'action_attr': '/UX0604Repay/UX060499RepayFinal', 'method': 'post', 'origin': 'https://www.fetc.net.tw',
                  'path': '/Member', 'action': 'https://www.fetc.net.tw/UX0604Repay/UX060499RepayFinal',
                  'button_id': 'submitbtn', 'button_tag': 'A', 'button_in_form': True}


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def strftime(self, fmt, value):
        import time as real
        return real.strftime(fmt, value)

    def gmtime(self, value):
        import time as real
        return real.gmtime(value)


class FakeChrome:
    def __init__(self):
        self.page = 'card'
        self.app_approved = False
        self.done_clicks = 0
        self.final_submits = 0
        self.fail_next = 0
        self.today = None
        self.final_response = None
        self.unpaid = {'origin': 'https://www.fetc.net.tw', 'path': '/Member', 'refs': [], 'cells': [], 'rows': [], 'none': True}

    def tabs(self):
        url = cw.FETC_ORIGIN + '/Member' if self.page in ('card', 'confirm', 'member', 'paid_tab') else (
            cw.BANK_ORIGIN + '/acsn2' if self.page.startswith('bank') else cw.FETC_ORIGIN + cw.RESULT_PATH)
        return [{'id': '123', 'url': url, 'title': ''}]

    def native(self, payload):
        if payload['mode'] == 'inspect':
            return {'ok': True, 'bill': BILL, 'plate': PLATE, 'total': AMOUNT, 'bank': '812'}
        assert self.page == 'card' and payload['cvv'] == '123'
        return {'filled': True}

    def bank(self):
        base = {'url': cw.BANK_ORIGIN + '/acsn2', 'origin': cw.BANK_ORIGIN,
                'merchant': 'Far Eastern Electronic Toll Collection C', 'amount': '21.00',
                'sequence':'fixture-provider','authcode':'fixture-bank',
                'card': '************1234', 'txtime': '2026/11/21 15:40:43', 'ids': {}}
        if self.page == 'bank_select':
            return dict(base, radios=['使用簡訊OTP驗證', '使用Richart Life APP推播驗證(務必開啟APP通知)'],
                        buttons=['確定', '取消(cancel)'])
        return dict(base, radios=[], buttons=['驗證完成', '取消(cancel)', '重新選擇驗證方式'])

    def site(self):
        if self.page.startswith('bank'):
            return {'origin': cw.BANK_ORIGIN, 'path': '/acsn2'}
        if self.page == 'result':
            return {'origin': cw.FETC_ORIGIN, 'path': cw.RESULT_PATH, 'success': True, 'failed': False,
                    'vehicle': PLATE, 'amount': AMOUNT, 'total': AMOUNT, 'masked': '4111-11**-****-1234',
                    'sequence':'fixture-provider','authcode':'fixture-bank','receipt':'fixture-receipt',
                    'result_token': 'E239C2FD' * 8, 'header': '', 'due': None}
        return {'origin': cw.FETC_ORIGIN, 'path': '/Member', 'success': False, 'failed': False,
                'header': PLATE, 'due': 0, 'result_token': ''}

    def script(self, js, tab):
        assert tab == '123'
        if self.fail_next:
            self.fail_next -= 1
            raise cw.WorkerError('chrome_script_failed')
        if js is cw.PAGE_PROBE:
            return {'state': {'card': 'card_form', 'confirm': 'confirm'}.get(self.page, 'unknown')}
        if js is cw.CONFIRM_PROBE:
            return {'vehicle': PLATE, 'amount': AMOUNT, 'total': AMOUNT, 'masked': '4111-11**-****-1234'}
        if js is cw.CLICK_CONFIRM or js.startswith('/* bound-confirm */'):
            if self.page == 'card':
                self.page = 'confirm'
            elif self.page == 'confirm':
                if self.final_response is not None:
                    return self.final_response
                self.final_submits += 1
                self.page = 'bank_select'
                return {'clicked': True, 'evidence': dict(FINAL_EVIDENCE)}
            else:
                raise AssertionError('unexpected 確定 on ' + self.page)
            return {'clicked': True}
        if js is cw.BANK_PROBE:
            return self.bank() if self.page.startswith('bank') else {'origin': cw.FETC_ORIGIN}
        if js is cw.SELECT_APP_PUSH:
            assert self.page == 'bank_select'
            self.page = 'bank_wait'
            return {'clicked': True}
        if js is cw.CLICK_BANK_DONE:
            assert self.page == 'bank_wait'
            self.done_clicks += 1
            if self.app_approved:
                self.page = 'result'
            return {'clicked': True}
        if js is cw.SITE_PROBE:
            return self.site()
        if js is cw.UNPAID_PROBE:
            assert self.page == 'member'
            return dict(self.unpaid)
        if js is cw.PAID_ROWS:
            if self.page != 'paid_tab':
                return []
            return [[self.today, '21元', BILL, '信用卡', ''], ['2026/11/03', '4元', '0000000001N', '信用卡', '']]
        if 'const hits' in js:
            if '回到車輛明細' in js and self.page == 'result':
                self.page = 'member'
            elif '欠費已繳紀錄' in js and self.page == 'member':
                self.page = 'paid_tab'
            else:
                return {'clicked': False}
            return {'clicked': True}
        raise AssertionError('unknown script')


class WorkerFlowTests(ExecutorFixture, unittest.TestCase):
    def setUp(self):
        self.chrome = FakeChrome()
        self.clock = Clock()
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        for target, value in [('_chrome_script', self.chrome.script), ('_run_native', self.chrome.native),
                              ('list_tabs', self.chrome.tabs), ('time', self.clock),
                              ('STATE_PATH', Path(state_dir.name) / 'state.json')]:
            patcher = mock.patch.object(cw, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.chrome.today = cw._taipei_date()
        self.worker = cw.ChromeWorker()
        super().setUp()
        bill = dict(origin='https://www.fetc.net.tw', merchant='fetc', plate=PLATE,
                    bill_ref=BILL, currency='TWD', amount_twd=AMOUNT)
        self.payment = executor.stage_bill(self.directory, self.policy(), bill)['id']
        self.store.activate(self.payment, BILL)

    def policy(self):
        return executor.Policy(dict(CONFIG, require_cvv=True, fetc_live_limit_twd=1000))

    def reopen(self):
        return executor.LiveExecutor(self.directory, self.policy(), self.worker, lambda: self.time)

    def to_awaiting_final(self):
        self.deliver(self.event(data=self.send_prompt(self.payment, '1001')))
        request = self.store.cvv_link(self.payment)['url'].rsplit('/', 1)[1]
        self.assertEqual(self.store.submit_cvv(request, '123')['state'], 'awaiting_bank')
        self.assertEqual(self.chrome.page, 'bank_wait')
        self.assertEqual(self.chrome.final_submits, 1)
        self.time += 1
        self.assertEqual(self.store.advance(self.payment)['state'], 'awaiting_final')
        self.time += 1
        prompt = self.store.prompt(self.payment)
        self.assertEqual(prompt['stage'], 2)
        self.store.mark_sent(self.payment, prompt['retry_key'], '1002', self.time)
        self.time += 1
        return prompt['push']['messages'][0]['quickReply']['items'][0]['action']['data']

    def test_app_push_then_ok_reaches_paid(self):
        data = self.to_awaiting_final()
        self.assertEqual(self.chrome.done_clicks, 0)  # nothing pressed before the user's OK
        self.chrome.app_approved = True
        self.deliver(self.event(data=data))
        self.assertEqual(self.store.advance(self.payment)['state'], 'paid')
        self.assertEqual(self.chrome.done_clicks, 1)
        self.assertEqual(self.chrome.final_submits, 1)
        with self.store.db() as connection:
            row = connection.execute('SELECT * FROM live_bindings WHERE id=?', (self.payment,)).fetchone()
        self.assertEqual(row['provider_ref'], 'fixture-provider')
        self.assertEqual(row['bank_ref'], 'fixture-bank')
        expected_receipt = cw.derive_history_receipt([[self.chrome.today, '21元', BILL, '信用卡', '']], [BILL], AMOUNT, self.chrome.today)[0]
        self.assertEqual(row['receipt'], expected_receipt)
        self.assertRegex(row['receipt'], r'^history:[0-9a-f]{64}$')
        record = cw._State.get(self.payment)
        self.assertEqual(record['receipt_evidence']['rule'], cw.HISTORY_RECEIPT_RULE)
        self.assertEqual(self.reopen().advance(self.payment)['state'], 'paid')

    def test_ok_slightly_before_app_approval_retries_check(self):
        data = self.to_awaiting_final()
        self.deliver(self.event(data=data))
        original = self.chrome.script

        def approve_after_first_click(js, tab):
            result = original(js, tab)
            if js is cw.CLICK_BANK_DONE:
                self.chrome.app_approved = True
            return result
        with mock.patch.object(cw, '_chrome_script', approve_after_first_click):
            self.assertEqual(self.store.advance(self.payment)['state'], 'paid')
        self.assertEqual(self.chrome.done_clicks, 2)
        self.assertEqual(self.chrome.final_submits, 1)

    def test_never_approved_freezes_without_resubmitting(self):
        data = self.to_awaiting_final()
        self.deliver(self.event(data=data))
        self.assertEqual(self.store.advance(self.payment)['state'], 'needs_review')
        self.assertEqual(self.chrome.final_submits, 1)

    def test_transient_chrome_error_while_waiting_for_bank_keeps_waiting(self):
        self.deliver(self.event(data=self.send_prompt(self.payment, '1001')))
        request = self.store.cvv_link(self.payment)['url'].rsplit('/', 1)[1]
        self.store.submit_cvv(request, '123')
        self.chrome.fail_next = 1
        self.assertEqual(self.store.advance(self.payment)['state'], 'awaiting_bank')
        self.assertEqual(self.store.advance(self.payment)['state'], 'awaiting_final')

    def test_bank_amount_mismatch_freezes(self):
        self.deliver(self.event(data=self.send_prompt(self.payment, '1001')))
        request = self.store.cvv_link(self.payment)['url'].rsplit('/', 1)[1]
        original = self.chrome.bank
        self.chrome.bank = lambda: dict(original(), amount='210.00')
        self.assertEqual(self.store.submit_cvv(request, '123')['state'], 'needs_review')

    def paid_up_to_ok(self):
        data = self.to_awaiting_final()
        self.chrome.app_approved = True
        self.deliver(self.event(data=data))

    def test_singleton_still_unpaid_or_unreadable_unpaid_list_never_marks_paid(self):
        for unpaid in ({'refs': [BILL], 'cells': []}, {'refs': [], 'cells': [BILL]}, {'refs': ['OTHER'], 'cells': []},
                       {'refs': [], 'cells': [], 'path': '/Other'}, {'refs': 'x', 'cells': []}):
            with self.subTest(unpaid=unpaid):
                self.setUp()
                self.chrome.unpaid.update(unpaid)
                self.paid_up_to_ok()
                self.assertEqual(self.store.advance(self.payment)['state'], 'needs_review')
                self.assertNotIn('receipt', cw._State.get(self.payment))

    def test_singleton_history_row_conflicts_never_mark_paid(self):
        for rows in ([], [['2026/11/03', '21元', BILL, '信用卡', '']], [[None, '20元', BILL, '信用卡', '']],
                     [['TODAY', '21元', BILL, '現金', '']], [['TODAY', '20元', BILL, '信用卡', '']],
                     [['TODAY', '21元', BILL, '信用卡', ''], ['TODAY', '21元', BILL, '信用卡', '']]):
            with self.subTest(rows=rows):
                self.setUp()
                fixed = [[self.chrome.today if c == 'TODAY' else c for c in r] for r in rows]
                self.paid_up_to_ok()
                with mock.patch.object(cw, '_chrome_script', lambda js, tab: self.chrome.script(js, tab) if js is not cw.PAID_ROWS else fixed):
                    self.assertEqual(self.store.advance(self.payment)['state'], 'needs_review')
                self.assertNotIn('receipt', cw._State.get(self.payment))

    def test_reconcile_needs_result_success_evidence_plus_history(self):
        self.paid_up_to_ok()
        state = cw._State.get(self.payment)
        with self.store.db() as c:
            expected = dict(self.store.binding(c, self.store.find(c, self.payment)), provider_ref='fixture-provider', bank_ref='fixture-bank')
        cw._State.put(self.payment, bank_ref='fixture-bank')
        with self.assertRaisesRegex(cw.WorkerError, 'result_evidence_missing'):
            self.worker.reconcile_read_only(expected)

    def test_cached_receipt_is_rechecked_against_stored_observed_rows(self):
        self.paid_up_to_ok()
        self.assertEqual(self.store.advance(self.payment)['state'], 'paid')
        record = cw._State.get(self.payment)
        with self.store.db() as c:
            expected = dict(self.store.binding(c, self.store.find(c, self.payment)), provider_ref='fixture-provider', bank_ref='fixture-bank')
        self.assertEqual(self.worker.reconcile_read_only(expected)['receipt'], record['receipt'])
        for tamper in ({'receipt': 'history:' + '0' * 64}, {'receipt_evidence': None}, {'receipt_evidence': {'rows': [], 'date': record['receipt_evidence']['date']}},
                       {'receipt_evidence': dict(record['receipt_evidence'], rows=[[record['receipt_evidence']['date'], '20元', BILL, '信用卡', '']])}):
            with self.subTest(tamper=list(tamper)), mock.patch.object(cw._State, 'get', return_value=dict(record, **tamper)):
                with self.assertRaises(cw.WorkerError):
                    self.worker.reconcile_read_only(expected)

    def real_shaped(self):
        """The observed real site: no serial / auth code on the bank or result page."""
        bank, site = self.chrome.bank, self.chrome.site
        self.chrome.bank = lambda: dict(bank(), sequence='', authcode='')
        def result():
            page = site()
            if page.get('path') == cw.RESULT_PATH:
                page.update(sequence='', authcode='', receipt='')
            return page
        self.chrome.site = result

    def test_hidden_transaction_ids_are_never_used_as_provider_reference(self):
        original = self.chrome.bank
        self.chrome.bank = lambda: dict(original(), sequence='', authcode='', ids={'transId': '12345678-1234-1234-1234-123456789abc'})
        self.assertEqual(self.start_to_submit()['state'], 'awaiting_bank')
        self.assertEqual(cw._State.get(self.payment)['provider_ref'], 'attempt:' + self.payment)

    def test_real_shaped_site_without_any_reference_reaches_paid(self):
        self.real_shaped()
        data = self.to_awaiting_final()
        self.chrome.app_approved = True
        self.deliver(self.event(data=data))
        self.assertEqual(self.store.advance(self.payment)['state'], 'paid')
        self.assertEqual(self.chrome.final_submits, 1)
        with self.store.db() as connection:
            row = connection.execute('SELECT * FROM live_bindings WHERE id=?', (self.payment,)).fetchone()
        self.assertEqual(row['provider_ref'], 'attempt:' + self.payment)
        self.assertEqual(row['bank_ref'], 'challenge:' + self.payment)
        self.assertRegex(row['receipt'], r'^history:[0-9a-f]{64}$')

    def test_real_shaped_paid_still_requires_paid_history(self):
        self.real_shaped()
        data = self.to_awaiting_final()
        self.chrome.app_approved = True
        self.chrome.today = '2001/01/01'  # history has no row paid today
        self.deliver(self.event(data=data))
        self.assertEqual(self.store.advance(self.payment)['state'], 'needs_review')
        self.assertEqual(self.chrome.final_submits, 1)

    def test_real_shaped_paid_still_requires_bill_off_unpaid_list(self):
        self.real_shaped()
        data = self.to_awaiting_final()
        self.chrome.app_approved = True
        self.chrome.unpaid = dict(self.chrome.unpaid, refs=[BILL])
        self.deliver(self.event(data=data))
        self.assertEqual(self.store.advance(self.payment)['state'], 'needs_review')

    # ---- a real paid payment froze because the unpaid list was read too early ----
    def advance_with_unpaid_sequence(self, readings, member_due=None):
        """UNPAID_PROBE returns readings in order (an Exception is raised),
        then keeps returning the last one. member_due optionally overrides the
        header due per SITE_PROBE call on /Member (list, last one repeats)."""
        readings = list(readings)
        dues = list(member_due) if member_due is not None else None
        original_site = self.chrome.site
        def site():
            page = original_site()
            if dues is not None and page.get('path') == '/Member':
                page['due'] = dues.pop(0) if len(dues) > 1 else dues[0]
            return page
        self.chrome.site = site
        def script(js, tab):
            if js is cw.UNPAID_PROBE:
                assert self.chrome.page == 'member'
                value = readings.pop(0) if len(readings) > 1 else readings[0]
                if isinstance(value, Exception):
                    raise value
                return dict(self.chrome.unpaid, **value)
            return self.chrome.script(js, tab)
        with mock.patch.object(cw, '_chrome_script', script):
            return self.store.advance(self.payment)['state']

    LOADING = {'rows': [], 'none': False}

    def test_unpaid_list_that_loads_late_is_waited_for_and_marks_paid(self):
        self.paid_up_to_ok()
        self.assertEqual(self.advance_with_unpaid_sequence([self.LOADING] * 5 + [{}]), 'paid')

    def test_header_due_not_yet_rendered_is_waited_for(self):
        self.paid_up_to_ok()
        self.assertEqual(self.advance_with_unpaid_sequence([{}], member_due=[0, None, None, 0]), 'paid')

    def test_transient_unpaid_probe_error_is_retried(self):
        self.paid_up_to_ok()
        self.assertEqual(self.advance_with_unpaid_sequence([cw.WorkerError('chrome_script_failed'), {}]), 'paid')

    def test_unpaid_list_that_never_loads_freezes_after_bounded_wait(self):
        self.paid_up_to_ok()
        start = self.clock.now
        self.assertEqual(self.advance_with_unpaid_sequence([self.LOADING]), 'needs_review')
        record = cw._State.get(self.payment)
        self.assertNotIn('receipt', record)
        self.assertEqual(record['last_error']['code'], 'unpaid_list_unreadable')
        self.assertLess(self.clock.now - start, cw.UNPAID_TIMEOUT + cw.STEP_TIMEOUT + 60)

    def test_approved_bill_still_listed_by_data_billnumber_never_marks_paid(self):
        self.paid_up_to_ok()
        self.assertEqual(self.advance_with_unpaid_sequence([{'rows': [BILL], 'refs': ['on'], 'none': False}],
                                                          member_due=[21]), 'needs_review')
        self.assertEqual(cw._State.get(self.payment)['last_error']['code'], 'bill_still_unpaid')

    def test_contradictory_unpaid_readings_never_mark_paid(self):
        for reading, due in (({'rows': ['OTHER'], 'none': True}, 0), ({'none': True, 'refs': ['OTHER']}, 0),
                             ({'none': True}, 5), ({'rows': ['OTHER'], 'none': False}, 0),
                             ({'none': 'yes'}, 0), ({'rows': 'OTHER', 'none': False}, 5)):
            with self.subTest(reading=reading, due=due):
                self.setUp()
                self.paid_up_to_ok()
                self.assertEqual(self.advance_with_unpaid_sequence([reading], member_due=[due]), 'needs_review')
                self.assertNotIn('receipt', cw._State.get(self.payment))

    def test_real_shaped_site_failure_is_never_paid(self):
        self.real_shaped()
        data = self.to_awaiting_final()
        self.chrome.app_approved = True
        original = self.chrome.site
        self.chrome.site = lambda: dict(original(), success=False, failed=True) if self.chrome.page == 'result' else original()
        self.deliver(self.event(data=data))
        self.assertEqual(self.store.advance(self.payment)['state'], 'needs_review')

    def test_singleton_never_uses_challenge_time_as_provider(self):
        original=self.chrome.bank
        self.chrome.bank=lambda:dict(original(),sequence='',authcode='')
        self.deliver(self.event(data=self.send_prompt(self.payment,'1001')))
        request=self.store.cvv_link(self.payment)['url'].rsplit('/',1)[1]
        self.assertEqual(self.store.submit_cvv(request,'123')['state'],'awaiting_bank')
        ref=cw._State.get(self.payment)['provider_ref']
        self.assertEqual(ref,'attempt:'+self.payment)
        self.assertNotIn('2026',ref)

    def start_to_submit(self):
        self.deliver(self.event(data=self.send_prompt(self.payment, '1001')))
        request = self.store.cvv_link(self.payment)['url'].rsplit('/', 1)[1]
        return self.store.submit_cvv(request, '123')

    def test_observed_final_action_is_persisted_as_non_secret_audit_evidence(self):
        self.assertEqual(self.start_to_submit()['state'], 'awaiting_bank')
        record = cw._State.get(self.payment)
        self.assertEqual(record['final_submit_evidence'], FINAL_EVIDENCE)
        self.assertEqual(record['final_submit_evidence']['rule'], cw.FINAL_RULE_LABEL)
        self.assertNotIn('cvv', repr(record).lower())  # no secret ever reaches the state file
        self.assertNotIn('123', [v for k, v in record.items() if k != 'tab'])
        with self.assertRaises(cw.WorkerError):  # immutable once recorded
            cw._State.put(self.payment, final_submit_evidence=dict(FINAL_EVIDENCE, action='https://www.fetc.net.tw/UX0604Repay/Other'))

    def test_rejected_final_click_freezes_without_submit_and_records_what_page_offered(self):
        offered = dict(FINAL_EVIDENCE, action='https://www.fetc.net.tw/Other/Path', action_attr='/Other/Path')
        self.chrome.final_response = {'clicked': False, 'reason': 'final_action_rejected', 'evidence': offered}
        self.assertEqual(self.start_to_submit()['state'], 'needs_review')
        self.assertEqual(self.chrome.final_submits, 0)
        rejection = cw._State.get(self.payment)['final_submit_rejection']
        self.assertEqual(rejection['action'], 'https://www.fetc.net.tw/Other/Path')
        self.assertEqual(rejection['reason'], 'final_action_rejected')
        self.assertNotIn('final_submit_evidence', cw._State.get(self.payment))

    def test_clicked_without_valid_audit_evidence_freezes_for_manual_review(self):
        for bad in (None, {}, dict(FINAL_EVIDENCE, action='https://evil.example/UX0604Repay/X'),
                    dict(FINAL_EVIDENCE, action='https://www.fetc.net.tw' + cw.RESULT_PATH),
                    dict(FINAL_EVIDENCE, action='https://www.fetc.net.tw/UX0604Repay/X?next=1'), dict(FINAL_EVIDENCE, method='get')):
            with self.subTest(evidence=bad):
                chrome_result = {'clicked': True} if bad is None else {'clicked': True, 'evidence': bad}
                with self.assertRaisesRegex(cw.WorkerError, 'final_submit_evidence_invalid'):
                    self.worker._final_evidence(chrome_result.get('evidence'))

    def test_singleton_result_references_must_match_actual_transaction(self):
        binding=dict(plate=PLATE,bill_ref=BILL,amount_twd=AMOUNT,provider_ref='fixture-provider',bank_ref='fixture-bank')
        site=dict(self.chrome.site(),origin=cw.FETC_ORIGIN,path=cw.RESULT_PATH,success=True,
                  vehicle=PLATE,amount=AMOUNT,total=AMOUNT,masked='4111-11**-****-1234',result_token='token',
                  sequence='WRONG',authcode='WRONG',receipt='fixture-receipt')
        with self.assertRaises(cw.WorkerError):self.worker._verify_result(site,binding)
        # The real page shows no reference: nothing to contradict the pinned one.
        site.update(sequence='',authcode='')
        self.assertIsNone(self.worker._verify_result(site,binding))
        # A local correlation id is never compared with a page value.
        local=dict(binding,provider_ref='attempt:x',bank_ref='challenge:x')
        site.update(sequence='S1',authcode='A1')
        self.assertIsNone(self.worker._verify_result(site,local))


if __name__ == '__main__':
    unittest.main()
