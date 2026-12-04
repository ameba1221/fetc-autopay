import json
import os
import tempfile
import unittest
from pathlib import Path

import site_config

GOOD = {"version": 1, "cvv_origin": "https://pay.example.com",
        "card": {"card_id": "00000000-0000-4000-8000-000000000001", "vault_bank": "testbank", "last4": "1234"}}


class SiteConfigTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "config.json"

    def write(self, data, mode=0o600):
        self.path.write_text(json.dumps(data))
        os.chmod(self.path, mode)
        return site_config.load(self.path)

    def test_valid_config_with_default_bank(self):
        cfg = self.write(GOOD)
        self.assertEqual(cfg.cvv_origin, "https://pay.example.com")
        self.assertEqual(cfg.require_card()["last4"], "1234")
        self.assertEqual(cfg.bank, site_config.DEFAULT_BANK)

    def test_missing_file_is_unconfigured_and_fails_closed(self):
        cfg = site_config.load(self.path)
        self.assertIsNone(cfg.card)
        self.assertEqual(cfg.origin_or_unconfigured, site_config.UNCONFIGURED_ORIGIN)
        with self.assertRaises(site_config.ConfigError):
            cfg.require_card()

    def test_rejects_writable_by_others(self):
        with self.assertRaises(site_config.ConfigError):
            self.write(GOOD, mode=0o666)

    def test_rejects_symlink(self):
        target = Path(self.dir.name) / "real.json"
        target.write_text(json.dumps(GOOD))
        os.chmod(target, 0o600)
        self.path.symlink_to(target)
        with self.assertRaises(site_config.ConfigError):
            site_config.load(self.path)

    def test_rejects_bad_values(self):
        bad = [
            dict(GOOD, cvv_origin="http://pay.example.com"),
            dict(GOOD, cvv_origin="https://pay.example.com/path"),
            dict(GOOD, card=dict(GOOD["card"], last4="12345")),
            dict(GOOD, card=dict(GOOD["card"], card_id="not-a-uuid")),
            dict(GOOD, bank={"code": "81"}),
            dict(GOOD, bank={"issuer_origin": "https://evil.example/x"}),
            dict(GOOD, bank={"push_method_pattern": "a/b"}),
            dict(GOOD, bank={"push_method_pattern": "("}),
            dict(GOOD, bank={"unknown": "x"}),
            dict(GOOD, hermes={"schedule_job_id": "../../x"}),
            dict(GOOD, version=2),
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(site_config.ConfigError):
                self.write(data)

    def test_bank_override_merges_with_defaults(self):
        cfg = self.write(dict(GOOD, bank={"name": "測試", "code": "999"}))
        self.assertEqual(cfg.bank["code"], "999")
        self.assertEqual(cfg.bank["issuer_origin"], site_config.DEFAULT_BANK["issuer_origin"])

    def test_env_override_path(self):
        self.write(GOOD)
        old = os.environ.get("PAYMENT_EXECUTOR_CONFIG")
        os.environ["PAYMENT_EXECUTOR_CONFIG"] = str(self.path)
        try:
            self.assertEqual(site_config.load().cvv_origin, "https://pay.example.com")
        finally:
            if old is None:
                del os.environ["PAYMENT_EXECUTOR_CONFIG"]
            else:
                os.environ["PAYMENT_EXECUTOR_CONFIG"] = old


if __name__ == "__main__":
    unittest.main()
