import base64
import hashlib
import hmac
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import executor


USER = "U" + "1" * 32
BOT = "U" + "2" * 32
SECRET = b"test-only"
CONFIG = {"line_user_id": USER, "line_bot_id": BOT, "merchants": {"demo": 500}}


class ExecutorFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.time = 1_700_000_000_000
        self.events = 0
        self.store = self.reopen()

    def reopen(self, simulator=None):
        return executor.Executor(self.directory, self.policy(), lambda: self.time, simulator)

    def policy(self):
        return executor.Policy(CONFIG)

    def propose(self):
        return self.store.propose("demo", "bill-example-1", 125)["id"]

    def send_prompt(self, payment_id, sent_id):
        prompt = self.store.prompt(payment_id)
        self.store.mark_sent(payment_id, prompt["retry_key"], sent_id, self.time)
        self.time += 1
        return prompt["push"]["messages"][0]["quickReply"]["items"][0]["action"]["data"]

    def event(self, data=None, quote=None):
        self.events += 1
        event = {
            "webhookEventId": f"{self.events:026d}", "timestamp": self.time,
            "mode": "active", "source": {"type": "user", "userId": USER},
        }
        if data is not None:
            return dict(event, type="postback", postback={"data": data})
        return dict(event, type="message", message={"type": "text", "text": "OK", "quotedMessageId": quote})

    @staticmethod
    def signature(body):
        return base64.b64encode(hmac.digest(SECRET, body, "sha256")).decode("ascii")

    def deliver(self, *events, destination=BOT, tamper=False):
        body = json.dumps({"destination": destination, "events": events}).encode("utf-8")
        signature = self.signature(body)
        if tamper:
            body += b" "
        return self.store.webhook(body, signature, lambda raw, sig: hmac.compare_digest(self.signature(raw), sig))[
            "approved"
        ]

    def ready_final(self):
        payment_id = self.propose()
        first = self.send_prompt(payment_id, "1001")
        self.deliver(self.event(data=first))
        self.store.advance(payment_id)
        self.store.simulate_bank(payment_id)
        self.send_prompt(payment_id, "1002")
        self.deliver(self.event(quote="1002"))
        return payment_id


class ExecutorTests(ExecutorFixture, unittest.TestCase):
    def test_two_gates_and_restart(self):
        payment_id = self.propose()
        first = self.send_prompt(payment_id, "1001")
        first_event = self.event(data=first)
        self.assertEqual(self.store.advance(payment_id)["state"], "awaiting_first")
        self.assertEqual(self.deliver(first_event)[0]["state"], "approved_first")
        self.store = self.reopen()
        self.assertEqual(self.store.advance(payment_id)["state"], "awaiting_bank")
        with self.assertRaisesRegex(executor.Rejected, "approval_not_pending"):
            self.store.prompt(payment_id)
        self.assertEqual(self.deliver(first_event), [])
        self.assertEqual(self.store.advance(payment_id)["state"], "awaiting_bank")
        self.store.simulate_bank(payment_id)
        self.send_prompt(payment_id, "1002")
        self.assertEqual(self.deliver(self.event(data=first), self.event(quote="1001"), self.event()), [])
        second_event = self.event(quote="1002")
        self.assertEqual(self.deliver(second_event, second_event)[0]["state"], "approved_final")
        self.store = self.reopen()
        self.assertEqual(self.store.advance(payment_id)["state"], "simulated_paid")
        self.assertEqual(self.store.advance(payment_id)["state"], "simulated_paid")
        self.assertEqual(self.deliver(second_event), [])
        self.assertEqual(self.store.propose("demo", "bill-example-1", 125)["id"], payment_id)
        self.assertEqual(self.store.propose("demo", "next-bill", 1)["state"], "awaiting_first")

    def test_rejects_unsigned_wrong_user_wrong_chat_and_wrong_bot(self):
        payment_id = self.propose()
        first = self.send_prompt(payment_id, "1001")
        event = self.event(data=first)
        with self.assertRaisesRegex(executor.Rejected, "invalid_line_signature"):
            self.deliver(event, tamper=True)
        with self.assertRaisesRegex(executor.Rejected, "unexpected_line_destination"):
            self.deliver(event, destination=USER)
        self.assertEqual(self.deliver(dict(event, source={"type": "user", "userId": BOT})), [])
        self.assertEqual(self.deliver(dict(event, source={"type": "group", "userId": USER})), [])
        self.assertEqual(self.deliver(dict(event, timestamp=self.time + 1)), [])
        self.assertEqual(self.deliver(dict(event, timestamp=self.time - 1)), [])
        self.assertEqual(self.deliver(event)[0]["id"], payment_id)

    def test_prompt_rotation_and_duplicate_outgoing_message(self):
        payment_id = self.propose()
        first = self.send_prompt(payment_id, "1001")
        self.time += executor.PROMPT_TTL
        self.assertEqual(self.deliver(self.event(data=first)), [])
        retry = self.store.prompt(payment_id)
        with self.assertRaisesRegex(executor.Rejected, "line_message_already_used"):
            self.store.mark_sent(payment_id, retry["retry_key"], "1001", self.time)
        new_data = self.send_prompt(payment_id, "1002")
        self.assertNotEqual(first, new_data)
        self.assertEqual(self.deliver(self.event(data=first), self.event(quote="1001")), [])
        self.assertEqual(self.deliver(self.event(data=new_data))[0]["state"], "approved_first")
        self.time += executor.PROMPT_TTL
        self.assertEqual(self.store.advance(payment_id)["state"], "awaiting_first")

    def test_whitelist_and_bill_conflicts(self):
        for merchant, amount, error in [
            ("unknown", 1, "merchant_not_allowed"), ("demo", 501, "amount_not_allowed"),
            ("demo", True, "amount_not_allowed"), ("demo", -1, "amount_not_allowed"),
        ]:
            with self.subTest(merchant=merchant, amount=amount):
                with self.assertRaisesRegex(executor.Rejected, error):
                    self.store.propose(merchant, "bill", amount)
        payment_id = self.propose()
        with self.assertRaisesRegex(executor.Rejected, "bill_amount_conflict"):
            self.store.propose("demo", "bill-example-1", 126)
        with self.assertRaisesRegex(executor.Rejected, "active_payment_exists"):
            self.store.propose("demo", "different-bill", 125)
        self.assertEqual(self.store.cancel(payment_id)["state"], "cancelled")
        self.assertEqual(self.store.propose("demo", "bill-example-1", 125)["state"], "cancelled")
        self.assertNotIn(b"bill-example-1", self.store.path.read_bytes())

    def test_policy_checked_again_before_continuation(self):
        payment_id = self.ready_final()
        self.store.policy = executor.Policy(dict(CONFIG, merchants={"demo": 100}))
        with self.assertRaisesRegex(executor.Rejected, "amount_not_allowed"):
            self.store.advance(payment_id)
        self.assertEqual(self.store.status(payment_id)["state"], "approved_final")

    def test_concurrent_advances_simulate_only_one_charge(self):
        payment_id = self.ready_final()
        with ThreadPoolExecutor(max_workers=6) as workers:
            results = list(workers.map(self.store.advance, [payment_id] * 12))
        self.assertTrue({"finishing", "simulated_paid"} >= {result["state"] for result in results})
        self.assertEqual(self.store.status(payment_id)["state"], "simulated_paid")
        with sqlite3.connect(self.store.path) as connection:
            self.assertEqual(connection.execute("SELECT id, paid FROM simulated_gateway").fetchall(), [(payment_id, 1)])

    def test_crash_after_gateway_success_is_never_retried(self):
        class CrashingSimulator(executor.Simulator):
            def finish(self, db, payment_id):
                super().finish(db, payment_id)
                raise SystemExit(50)

        payment_id = self.ready_final()
        self.store = self.reopen(CrashingSimulator())
        with self.assertRaises(SystemExit):
            self.store.advance(payment_id)
        self.store = self.reopen()
        self.assertEqual(self.store.advance(payment_id)["state"], "finishing")
        with self.assertRaisesRegex(executor.Rejected, "cancellation_requires_review"):
            self.store.cancel(payment_id)
        with self.assertRaisesRegex(executor.Rejected, "active_payment_exists"):
            self.store.propose("demo", "another-bill", 125)
        with sqlite3.connect(self.store.path) as connection:
            self.assertEqual(connection.execute("SELECT paid FROM simulated_gateway").fetchone(), (1,))

    def test_missing_bank_record_prevents_final_action(self):
        payment_id = self.ready_final()
        with self.store.db() as connection:
            connection.execute("UPDATE simulated_gateway SET bank_at=NULL WHERE id=?", (payment_id,))
        self.assertEqual(self.store.advance(payment_id)["state"], "needs_review")

    def test_cli_proposal_reads_json_and_local_policy(self):
        policy_file = self.directory / "policy.json"
        policy_file.write_text(json.dumps(CONFIG), encoding="utf-8")
        policy_file.chmod(0o600)
        data = b'{"merchant":"demo","bill_ref":"demo-123","amount_twd":125}'
        standard_input = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
        with patch.multiple(sys, stdin=standard_input, argv=["executor.py", "propose"]):
            with patch.object(executor, "PRIVATE_DIR", self.directory), patch.object(executor.resource, "setrlimit"):
                self.assertEqual(executor.main()["state"], "awaiting_first")


if __name__ == "__main__":
    unittest.main()
