import io
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
from unittest.mock import Mock

import executor
from test_executor import CONFIG, ExecutorFixture


class LiveTests(ExecutorFixture, unittest.TestCase):
    def setUp(self):
        self.worker = Mock()
        super().setUp()
        bill = dict(origin="https://www.fetc.net.tw", merchant="fetc", plate="ABC-1234",
                    bill_ref="fixture-1", currency="TWD", amount_twd=1000)
        self.payment = executor.stage_bill(self.directory,self.policy(),bill)["id"]
        self.binding = dict(bill,payment_id=self.payment,card_id=self.store.card_id,last4="1234")
        self.worker.checkout.return_value = self.binding
        self.store.activate(self.payment, bill["bill_ref"])
        self.worker.start_once.return_value = "fixture-transaction"
        self.expected = dict(self.binding, provider_ref="fixture-transaction")
        self.worker.bank_approval.return_value = dict(self.expected, bank_ref="fixture-auth", result="app_approved")
        self.worker.reconcile_read_only.return_value = dict(
            self.expected, bank_ref="fixture-auth", receipt="fixture-receipt", remaining_twd=0, result="paid")

    def policy(self):
        return executor.Policy(dict(CONFIG, require_cvv=True, fetc_live_limit_twd=1000))

    def reopen(self):
        return executor.LiveExecutor(self.directory,self.policy(),self.worker,lambda:self.time)

    def first(self):
        token = self.send_prompt(self.payment,"1001")
        with self.assertRaisesRegex(executor.Rejected, "invalid_line_signature"):
            self.deliver(self.event(data=token),tamper=True)
        self.deliver(self.event(data=token))
        return self.store.cvv_link(self.payment)["url"].rsplit("/",1)[1]

    def start(self):
        return self.store.submit_cvv(self.first(),"000")

    def test_stage_two_prompt_text_and_card_limit(self):
        self.assertEqual(self.start()["state"],"awaiting_bank")
        self.store = self.reopen()
        self.assertEqual(self.store.advance(self.payment)["state"],"awaiting_final")
        text = self.store.prompt(self.payment)["push"]["messages"][0]["text"]
        self.assertEqual(text,"請到台新 App 核准 NT$1000\n核准後按下方按鈕")

    def test_many_bills_prompt_collapses_to_count(self):
        with self.store.db() as c:
            row = self.store.find(c, self.payment)
            with mock.patch.object(executor, "scope_refs", return_value=["%011dN" % i for i in range(20)]):
                text = self.store.prompt_text(c, row, 1)
        self.assertEqual(text,"確認付款 ABC-1234\n帳單 20 張\n刷卡 NT$1000（台新 ••••1234）")
        self.assertLessEqual(len(text), self.store.PROMPT_TEXT_MAX)

    def test_complete_two_signed_gates_and_receipt(self):
        detail = self.store.prompt(self.payment)["push"]["messages"][0]["text"]
        self.assertEqual(detail,"確認付款 ABC-1234\n帳單 fixture-1\n刷卡 NT$1000（台新 ••••1234）")
        self.assertNotIn(self.payment,detail)
        with self.assertRaises(executor.Rejected):
            self.store.cvv_link(self.payment)
        self.assertEqual(self.start()["state"],"awaiting_bank")
        with self.assertRaises(executor.Rejected):
            self.store.simulate_bank(self.payment)
        self.store = self.reopen()
        self.assertEqual(self.store.advance(self.payment)["state"],"awaiting_final")
        self.assertEqual(self.store.advance(self.payment)["state"],"awaiting_final")
        self.worker.reconcile_read_only.assert_not_called()
        self.worker.resume_existing_challenge.assert_not_called()
        token = self.send_prompt(self.payment,"1002")
        self.assertEqual(self.deliver(self.event(quote="1001")),[])
        self.assertEqual(self.deliver(self.event(quote="1002")),[])  # typed OK never approves live
        self.deliver(self.event(data=token))
        self.assertEqual(self.store.advance(self.payment)["state"],"paid")
        self.assertEqual(self.reopen().advance(self.payment)["state"],"paid")
        self.worker.start_once.assert_called_once()
        self.worker.reconcile_read_only.assert_called_once()
        self.worker.resume_existing_challenge.assert_called_once_with(dict(self.expected,bank_ref="fixture-auth"))

    def test_concurrent_cvv_replay(self):
        request = self.first()
        def submit(_):
            try:
                return self.store.submit_cvv(request,"000")["state"]
            except executor.Rejected:
                return "replay_denied"
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(submit,range(2)),["awaiting_bank","replay_denied"])
        self.worker.start_once.assert_called_once()

    def test_checkout_changes_after_first_gate(self):
        request = self.first()
        self.worker.checkout.return_value = dict(self.binding,amount_twd=1001)
        self.assertEqual(self.store.submit_cvv(request,"000")["state"],"needs_review")
        self.worker.start_once.assert_not_called()

    def test_bank_evidence_wrong_transaction(self):
        self.start()
        self.worker.bank_approval.return_value["provider_ref"] = "another"
        self.assertEqual(self.store.advance(self.payment)["state"],"needs_review")
        with self.assertRaises(executor.Rejected):
            self.store.prompt(self.payment)

    def test_post_submit_crash_never_resends(self):
        self.worker.start_once.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.start()
        self.assertEqual(self.reopen().advance(self.payment)["state"],"starting")
        self.worker.start_once.assert_called_once()

    def test_no_receipt_never_marks_paid(self):
        self.start()
        self.store.advance(self.payment)
        self.deliver(self.event(data=self.send_prompt(self.payment,"1002")))
        self.worker.reconcile_read_only.return_value = {"remaining_twd": 0}
        self.assertEqual(self.store.advance(self.payment)["state"],"needs_review")

    def test_bank_approval_lost_before_resume(self):
        self.start()
        self.store.advance(self.payment)
        self.deliver(self.event(data=self.send_prompt(self.payment,"1002")))
        self.worker.bank_approval.return_value = None
        self.assertEqual(self.store.advance(self.payment)["state"],"needs_review")
        self.worker.resume_existing_challenge.assert_not_called()

    def test_disconnect_after_resume_never_resumes_twice(self):
        self.start()
        self.store.advance(self.payment)
        self.deliver(self.event(data=self.send_prompt(self.payment,"1002")))
        self.worker.resume_existing_challenge.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.store.advance(self.payment)
        self.assertEqual(self.reopen().advance(self.payment)["state"],"finishing")
        self.worker.resume_existing_challenge.assert_called_once()

    def test_typed_ok_never_approves_either_stage(self):
        token = self.send_prompt(self.payment,"1001")
        self.assertEqual(self.deliver(self.event(quote="1001")),[])
        self.assertEqual(self.store.status(self.payment)["state"],"awaiting_first")
        self.deliver(self.event(data=token))
        self.assertEqual(self.store.status(self.payment)["state"],"approved_first")

    def test_policy_rechecked(self):
        request = self.first()
        self.store.policy.live_limit = 999
        with self.assertRaises(executor.Rejected):
            self.store.submit_cvv(request,"000")
        self.worker.start_once.assert_not_called()

    def test_access_page_dispatch_and_replay(self):
        import cvv_web
        path = "/live/cvv/" + self.first()
        app = cvv_web.application(lambda assertion: assertion == "test-only", lambda: self.store)
        def request(method, token, origin):
            statuses = []
            result = app({"REQUEST_METHOD": method, "HTTP_HOST": cvv_web.HOST,
                          "HTTP_CF_ACCESS_JWT_ASSERTION": token, "PATH_INFO": path, "QUERY_STRING": "",
                          "HTTP_ORIGIN": origin, "CONTENT_TYPE": "application/x-www-form-urlencoded",
                          "CONTENT_LENGTH": "7", "wsgi.input": io.BytesIO(b"cvv=000")},
                         lambda status, headers: statuses.append(status))
            return statuses[0], b"".join(result)
        self.assertEqual(request("GET", "", executor.CVV_ORIGIN)[0], "403 Forbidden")
        status, html = request("GET", "test-only", executor.CVV_ORIGIN)
        self.assertEqual(status, "200 OK")
        self.assertIn(b"ABC-1234", html)
        self.assertEqual(request("POST", "test-only", "https://other.test")[0], "403 Forbidden")
        self.worker.start_once.assert_not_called()
        status, html = request("POST", "test-only", executor.CVV_ORIGIN)
        self.assertEqual(status, "200 OK")
        self.assertIn("已收到安全碼".encode(), html)  # answered at once, work runs in background
        status, html = request("POST", "test-only", executor.CVV_ORIGIN)
        self.assertEqual(status, "200 OK")              # a second tap is told it was received
        self.assertIn("已收到安全碼".encode(), html)
        self.assertIn("已收到安全碼".encode(), request("GET", "test-only", executor.CVV_ORIGIN)[1])
        import threading
        for thread in threading.enumerate():
            if thread.name == "live-cvv-submit":
                thread.join(10)
        self.worker.start_once.assert_called_once()     # the card is still submitted only once
        self.assertEqual(self.store.status(self.payment)["state"], "awaiting_bank")
