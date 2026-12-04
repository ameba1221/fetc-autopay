import json, subprocess, sys, tempfile, unittest, os
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fetc_pay_prep as pp

BILLS = ['0000000004N', '0000000003N']
PNG = 'data:image/png;base64,' + 'iVBORw0KGgo='


class Fake:
    def __init__(self, **over):
        self.calls = []
        self.answers = {'SELECT': {'checked': sorted(BILLS), 'selected_twd': 17, 'channel_count': 2, 'rows': 2},
                        'OPEN': {'clicked': True}, 'CREDIT': [{'waiting': True}, {'clicked': True}],
                        'BANK_PAGE': [{'waiting': True}, {'bank': '812', 'plate': 'ABC-1234', 'amount_twd': 17, 'total_twd': 17, 'png': PNG}],
                        'SUBMIT': {'clicked': True}, 'AFTER': [{'card_page': False}, {'card_page': True}]}
        self.answers.update(over)

    def __call__(self, tab, js):
        for key, marker in (('SELECT', 'const want'), ('OPEN', '繳費管道\\\\s*\\\\(\\\\s*'), ('CREDIT', 'a#_creditcard'),
                            ('BANK_PAGE', "error: 'bank_option'"), ('SUBMIT', 'captcha_field_count'), ('AFTER', 'card_page:')):
            if marker in js:
                self.calls.append(key)
                a = self.answers[key]
                return a.pop(0) if isinstance(a, list) and len(a) > 1 else (a[0] if isinstance(a, list) else a)
        raise AssertionError('unexpected js')


class PayPrepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        p = mock.patch.dict(os.environ, {'TMPDIR': self.tmp.name}); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(pp.time, 'sleep', lambda s: None); p.start(); self.addCleanup(p.stop)

    def tearDown(self): self.tmp.cleanup()

    def start(self, fake):
        with mock.patch.object(pp, 'run_js', fake):
            return pp.start('1', BILLS, 17)

    def test_happy_path_reaches_bank_page_and_saves_captcha(self):
        out = self.start(Fake())
        self.assertEqual(out['state'], 'bank_page')
        self.assertEqual((out['plate'], out['total_twd'], out['bank']), ('ABC-1234', 17, '812'))
        self.assertTrue(Path(out['captcha_png']).exists())

    def test_wrong_checked_set_amount_or_count_stops_before_opening_payment(self):
        for sel in ({'checked': [BILLS[0]], 'selected_twd': 13, 'channel_count': 1},
                    {'checked': sorted(BILLS), 'selected_twd': 18, 'channel_count': 2},
                    {'checked': sorted(BILLS), 'selected_twd': 17, 'channel_count': 3}):
            with self.subTest(sel=sel):
                fake = Fake(SELECT=sel)
                self.assertEqual(self.start(fake)['state'], 'error')
                self.assertEqual(fake.calls, ['SELECT'])

    def test_bank_option_problem_is_reported(self):
        out = self.start(Fake(BANK_PAGE={'error': 'bank_option', 'n': 0}))
        self.assertEqual((out['state'], out['step']), ('error', 'bank_page'))

    def test_bank_submit_waits_for_card_page_and_never_retries(self):
        fake = Fake()
        with mock.patch.object(pp, 'run_js', fake):
            self.assertEqual(pp.bank('1', '1234'), {'state': 'card_page'})
        self.assertEqual(fake.calls.count('SUBMIT'), 1)
        fake = Fake(AFTER={'card_page': False, 'message': '驗證碼錯誤'})
        with mock.patch.object(pp, 'run_js', fake):
            self.assertEqual(pp.bank('1', '1234')['state'], 'not_navigated')
        self.assertEqual(fake.calls.count('SUBMIT'), 1)

    def test_captcha_must_be_four_digits(self):
        self.assertEqual(pp.bank('1', '12a4')['state'], 'error')

    def test_every_script_is_valid_javascript_after_substitution(self):
        scripts = [pp.SELECT_BILLS.replace('__BILLS__', json.dumps(BILLS)), pp.OPEN_CHANNEL.replace('__COUNT__', '2'),
                   pp.CLICK_CREDIT, pp.BANK_PAGE.replace('__BANK__', '"812"').replace('__BANK_OPTION__', '"台新"'),
                   pp.BANK_SUBMIT.replace('__BANK__', '"812"').replace('__CODE__', '"1234"'), pp.PAGE_AFTER_BANK]
        node = '/opt/homebrew/bin/node'
        if not Path(node).exists():
            self.skipTest('node not installed')
        for js in scripts:
            with self.subTest(js=js[:40]):
                r = subprocess.run([node, '-e', 'new Function(process.argv[1])', js], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == '__main__': unittest.main()
