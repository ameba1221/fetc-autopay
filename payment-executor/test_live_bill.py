import io
import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import executor
from test_executor import CONFIG


class LiveBillTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.policy = executor.Policy(dict(CONFIG, fetc_live_limit_twd=50, require_cvv=True))
        self.bill = dict(origin="https://www.fetc.net.tw", merchant="fetc", plate="ABC-1234",
                         bill_ref="fixture-01", currency="TWD", amount_twd=21)

    def stage(self, **changes):
        return executor.stage_bill(self.directory, self.policy, {**self.bill, **changes})

    def test_origin_merchant_amount_and_reference(self):
        for field, values in {
            "origin": ["http://www.fetc.net.tw", "https://www.fetc.net.tw.example",
                       "https://www.fetc.net.tw@other.example", "https://pay.example.com"],
            "merchant": ["demo"], "plate": ["unbound"], "currency": ["USD"],
            "bill_ref": ["", "manual-simulation.old"], "amount_twd": [True, 0, -1, 1.0, 51],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(executor.Rejected):
                    self.stage(**{field: value})
        self.assertFalse(any(self.directory.iterdir()))

    def test_separate_policy_and_cvv_required(self):
        for config in [dict(CONFIG, require_cvv=True), dict(CONFIG, fetc_live_limit_twd=50)]:
            self.policy = executor.Policy(config)
            with self.assertRaises(executor.Rejected):
                self.stage()

    def test_stable_after_concurrent_stage_and_changed_amount(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            observations = list(pool.map(lambda _: self.stage(), range(8)))
        self.assertEqual(len({record["id"] for record in observations}), 1)
        self.assertEqual(self.stage()["state"], "observed_only")
        with self.assertRaisesRegex(executor.Rejected, "bill_amount_conflict"):
            self.stage(amount_twd=22)
        simulation = executor.Executor(self.directory, self.policy)
        for operation in [simulation.prompt, simulation.advance, simulation.cvv_link, simulation.simulate_bank]:
            with self.assertRaisesRegex(executor.Rejected, "payment_not_found"):
                operation(observations[0]["id"])

    def test_installed_cli_shape(self):
        policy_path = self.directory / "policy.json"
        policy_path.write_text(json.dumps(dict(CONFIG, require_cvv=True, fetc_live_limit_twd=50)))
        policy_path.chmod(0o600)
        with patch.object(executor, "PRIVATE_DIR", self.directory), patch.object(executor.resource, "setrlimit"), \
             patch.object(sys, "argv", ["executor.py", "stage-live-bill"]), \
             patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(self.bill).encode()))):
            self.assertEqual(executor.main()["state"], "observed_only")

    def test_multibill_cli_accepts_only_explicit_list_union(self):
        policy_path=self.directory/'policy.json'
        policy_path.write_text(json.dumps(dict(CONFIG,require_cvv=True,fetc_live_limit_twd=50)));policy_path.chmod(0o600)
        bill={k:v for k,v in self.bill.items() if k!='bill_ref'}
        bill['bill_refs']=['fixture-02','fixture-01']
        with patch.object(executor,'PRIVATE_DIR',self.directory),patch.object(executor.resource,'setrlimit'),patch.object(sys,'argv',['executor.py','stage-live-bill']):
            with patch.object(sys,'stdin',io.TextIOWrapper(io.BytesIO(json.dumps(bill).encode()))):
                pid=executor.main()['id']
            with executor.sqlite3.connect(self.directory/'live-bills.sqlite3') as c:
                self.assertEqual(json.loads(c.execute('SELECT bill_refs FROM observed_bills WHERE id=?',(pid,)).fetchone()[0]),['fixture-01','fixture-02'])
            with patch.object(sys,'stdin',io.TextIOWrapper(io.BytesIO(json.dumps(dict(bill,bill_ref='fixture-01')).encode()))):
                with self.assertRaises(executor.Rejected):executor.main()
