import http.client
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
from urllib.parse import urlsplit

try:
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from waitress import create_server
except ModuleNotFoundError as error:
    raise unittest.SkipTest("Install requirements.txt to run the CVV HTTP tests") from error

import cvv_web
import executor
from test_executor import CONFIG, ExecutorFixture

CODE = "0395"


def wait_for_submissions():
    for thread in threading.enumerate():
        if thread.name == "live-cvv-submit":
            thread.join(10)


class LivePageFixture(ExecutorFixture):
    """A live payment waiting for its CVV, served over real HTTP."""
    return_url = None

    def setUp(self):
        self.worker = Mock()
        super().setUp()
        bill = dict(origin="https://www.fetc.net.tw", merchant="fetc", plate="ABC-1234",
                    bill_ref="fixture-1", currency="TWD", amount_twd=1000)
        self.payment = executor.stage_bill(self.directory, self.policy(), bill)["id"]
        binding = dict(bill, payment_id=self.payment, card_id=self.store.card_id, last4="1234")
        self.worker.checkout.return_value = binding
        self.worker.start_once.return_value = "fixture-transaction"
        self.store.activate(self.payment, bill["bill_ref"])
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.server = create_server(cvv_web.application(self.authenticator(), lambda: self.store, self.return_url),
                                    host="127.0.0.1", port=0, asyncore_loop_timeout=0.1)
        worker = threading.Thread(target=self.server.run, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.close)
        self.addCleanup(wait_for_submissions)

    def policy(self):
        return executor.Policy(dict(CONFIG, require_cvv=True, fetc_live_limit_twd=1000))

    def reopen(self):
        return executor.LiveExecutor(self.directory, self.policy(), self.worker, lambda: self.time)

    def issue(self):
        self.deliver(self.event(data=self.send_prompt(self.payment, "1001")))
        return self.store.cvv_link(self.payment)

    def http(self, method, path, token=None, payload=None, origin=executor.CVV_ORIGIN):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.effective_port, timeout=5)
        headers = {"Host": cvv_web.HOST}
        if token:
            headers["Cf-Access-Jwt-Assertion"] = token
        if payload is not None:
            headers.update(Origin=origin)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            conn.request(method, path, payload, headers)
            result = conn.getresponse()
            return result.status, {name.lower(): value for name, value in result.getheaders()}, result.read()
        finally:
            conn.close()


class LinkOnlyTests(LivePageFixture, unittest.TestCase):
    """Default setup: no Cloudflare Access, the single-use link is the credential."""

    def authenticator(self):
        return cvv_web.load_authenticator({"mode": "link_only"})

    def test_link_opens_form_and_accepts_exactly_one_cvv(self):
        link = urlsplit(self.issue()["url"])
        self.assertEqual(link.netloc, cvv_web.HOST)
        self.assertTrue(link.path.startswith("/live/cvv/"))
        self.assertFalse(link.query or link.fragment)
        status, headers, page = self.http("GET", link.path)
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-store, max-age=0")
        self.assertIn(b'type="password"', page)
        self.assertIn("ABC-1234".encode(), page)
        self.assertIn("信用卡背面的 3 碼安全碼".encode(), page)
        self.assertNotIn(self.payment.encode(), page)
        for word in ("模擬", "測試", "第二階段"):
            self.assertNotIn(word.encode(), page)
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = [pool.submit(self.http, "POST", link.path, None, "cvv=" + CODE) for _ in range(2)]
        for status, headers, page in (reply.result() for reply in replies):
            self.assertEqual(status, 200)
            self.assertIn("已收到安全碼".encode(), page)
            self.assertIn("已在 App 核准".encode(), page)
            self.assertNotIn(CODE.encode(), page)
            self.assertNotIn(b"http-equiv", page)
        wait_for_submissions()
        self.worker.start_once.assert_called_once()
        self.assertEqual(self.store.status(self.payment)["state"], "awaiting_bank")

    def test_post_checks_origin_and_format(self):
        path = urlsplit(self.issue()["url"]).path
        self.assertEqual(self.http("POST", path, payload="cvv=" + CODE, origin="https://other.test")[0], 403)
        self.assertEqual(self.http("POST", path, payload="cvv=abc")[0], 400)
        self.assertEqual(self.http("POST", path, payload="cvv=12")[0], 400)
        self.worker.start_once.assert_not_called()
        self.assertEqual(self.store.status(self.payment)["state"], "awaiting_cvv")

    def test_wrong_host_is_refused(self):
        path = urlsplit(self.issue()["url"]).path
        conn = http.client.HTTPConnection("127.0.0.1", self.server.effective_port, timeout=5)
        try:
            conn.request("GET", path, headers={"Host": "evil.example"})
            self.assertEqual(conn.getresponse().status, 403)
        finally:
            conn.close()

    def test_only_live_links_exist(self):
        request_id = urlsplit(self.issue()["url"]).path.rsplit("/", 1)[1]
        for path in ("/cvv/" + request_id, "/live/cvv/" + request_id + "/", "/live/cvv/" + "0" * 32,
                     "/live/cvv/" + request_id + "?utm_source=x"):
            with self.subTest(path=path):
                self.assertIn(self.http("GET", path)[0], (404, 410))
                self.assertIn(self.http("POST", path, payload="cvv=" + CODE)[0], (404, 410))
        self.worker.start_once.assert_not_called()

    def test_homepage_says_where_the_link_is(self):
        status, _, page = self.http("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("LINE".encode(), page)
        self.assertEqual(self.http("POST", "/", payload="cvv=" + CODE)[0], 404)

    def test_expired_link_is_gone(self):
        first = self.issue()
        self.assertEqual(first["expires_at"], self.time + executor.CVV_TTL)
        self.time = first["expires_at"]
        path = urlsplit(first["url"]).path
        self.assertEqual(self.http("GET", path)[0], 410)
        self.assertEqual(self.http("POST", path, payload="cvv=" + CODE)[0], 410)
        self.worker.start_once.assert_not_called()


class ReturnToLineTests(LivePageFixture, unittest.TestCase):
    """After the CVV is sent the page hands back to the bot chat in LINE."""
    return_url = cvv_web.line_return_url("@abcd1234")

    def authenticator(self):
        return cvv_web.load_authenticator({"mode": "link_only"})

    def test_received_page_returns_to_line_without_script(self):
        path = urlsplit(self.issue()["url"]).path
        status, _, form = self.http("GET", path)
        self.assertEqual(status, 200)
        self.assertNotIn(b"http-equiv", form)
        for _ in range(2):  # the submit, then a reload of the same link
            status, headers, page = self.http("POST", path, None, "cvv=" + CODE)
            self.assertEqual(status, 200)
            self.assertIn("已收到安全碼".encode(), page)
            self.assertIn(b'<meta http-equiv="refresh" content="3;url=https://line.me/R/oaMessage/@abcd1234/">', page)
            self.assertIn("回到 LINE".encode(), page)
            self.assertNotIn(b"<script", page)
            self.assertTrue(headers["content-security-policy"].startswith("default-src 'none';"))
        wait_for_submissions()
        self.worker.start_once.assert_called_once()

    def test_basic_id_is_validated(self):
        self.assertIsNone(cvv_web.line_return_url(None))
        for bad in ("abcd1234", "@x", '@a"><script>', "@ABCDEFG", "https://evil.example/"):
            with self.assertRaises(executor.Rejected):
                cvv_web.line_return_url(bad)


class AccessTests(LivePageFixture, unittest.TestCase):
    """Optional Cloudflare Access mode (not recommended for LINE, still supported)."""
    settings = {"issuer": "https://payment-test.cloudflareaccess.com",
                "audience": "e" * 64, "email": "owner@example.test"}

    def authenticator(self):
        access = cvv_web.Access(self.settings)
        public_key = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        public_key.update(kid="fixture", alg="RS256")
        access.keys.fetch_data = lambda: {"keys": [public_key]}
        return access

    def token(self, **overrides):
        now = int(time.time())
        claims = {"aud": [self.settings["audience"]], "iss": self.settings["issuer"], "exp": now + 60,
                  "iat": now, "sub": "fixture-subject", "email": self.settings["email"], "type": "app"}
        return jwt.encode(dict(claims, **overrides), self.key, algorithm="RS256", headers={"kid": "fixture"})

    def test_requires_signed_current_token_for_single_account_and_app(self):
        path = urlsplit(self.issue()["url"]).path
        valid = self.token()
        for invalid in (None, "fake.token.signature", valid[:-20] + "A" * 20,
                        self.token(email="other@example.test"), self.token(aud=["different-app"]),
                        self.token(iss="https://other.cloudflareaccess.com"), self.token(exp=1),
                        self.token(type="org")):
            with self.subTest(has_token=bool(invalid)):
                self.assertEqual(self.http("GET", path, invalid)[0], 403)
                self.assertEqual(self.http("POST", path, invalid, "cvv=" + CODE)[0], 403)
        self.assertEqual(self.http("GET", path, valid)[0], 200)
        self.worker.start_once.assert_not_called()


if __name__ == "__main__":
    unittest.main()
