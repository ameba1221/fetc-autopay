"""Offline tests for tools/setup.py. Everything runs in a temporary fake home;
external commands, LINE and HTTP are faked. Nothing touches the real system."""
import json
import os
import plistlib
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'tools'), str(ROOT / 'payment-executor'), str(ROOT / 'skill/fetc-query/scripts')]
import setup as wiz  # noqa: E402

BOT = 'U' + 'b' * 32
USER = 'U' + 'a' * 32
CARD = {'card_id': '11111111-2222-4333-8444-555555555555', 'bank': '台新', 'last4': '1234'}


class FakeConsole:
    def __init__(self, answers=(), secrets=(), confirms=()):
        self.answers, self.secrets, self.confirms = list(answers), list(secrets), list(confirms)
        self.out = []

    def say(self, text=''):
        self.out.append(str(text))

    def ask(self, prompt, default=None):
        value = self.answers.pop(0)
        return value if value != '' else (default if default is not None else '')

    def secret(self, prompt):
        return self.secrets.pop(0)

    def confirm(self, prompt, default=True):
        return self.confirms.pop(0) if self.confirms else default

    @property
    def text(self):
        return '\n'.join(self.out)


class FakeRunner:
    def __init__(self):
        self.calls = []
        self.http_map = {}
        self.cron_out = 'Created job: abc123def456\n'
        self.summary = None

    def run(self, cmd, check=True, interactive=False, timeout=600, env=None):
        cmd = [str(c) for c in cmd]
        self.calls.append(cmd)
        out, rc = '', 0
        if cmd[0].endswith('native-security') and cmd[1] == 'vault-summary':
            out, rc = (json.dumps(self.summary), 0) if self.summary else ('', 1)
        elif cmd[0].endswith('native-security') and cmd[1] == 'vault-create':
            self.summary = dict(CARD)
            Path(cmd[0]).with_name('card.aesgcm').write_bytes(b'x')
        elif cmd[:3] == ['hermes', 'cron', 'create']:
            out = self.cron_out
        elif cmd[0].endswith('build_native.sh'):
            Path(cmd[1]).write_bytes(b'bin')
        elif cmd[1:3] == ['-m', 'venv']:
            (Path(cmd[3]) / 'bin').mkdir(parents=True)
            (Path(cmd[3]) / 'bin/python').write_text('')
        elif cmd[1:2] == ['-c']:
            out = 'True'
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr='')

    def which(self, name):
        return '/usr/bin/' + name

    def http(self, url, headers=None, timeout=10):
        for prefix, value in self.http_map.items():
            if url.startswith(prefix):
                return value
        return None, 'URLError'


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.runner = FakeRunner()
        patcher = mock.patch.object(wiz.time, 'sleep', lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def wizard(self, console, system='Darwin'):
        return wiz.Wizard(home=self.home, console=console, runner=self.runner, system=system)

    def hermes_env(self, **extra):
        values = {'LINE_CHANNEL_SECRET': 's' * 32, 'LINE_CHANNEL_ACCESS_TOKEN': 'tok',
                  'LINE_PUBLIC_URL': 'https://line.example.com', 'LINE_ALLOWED_USERS': USER, **extra}
        path = self.home / '.hermes/.env'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('# hermes\n' + ''.join('%s=%s\n' % kv for kv in values.items()))
        os.chmod(path, 0o600)
        return path

    def mode(self, path):
        return stat.S_IMODE(Path(path).stat().st_mode)

    def paying(self):
        wiz.fetc_mode.save_settings({'mode': 'query_and_pay'}, self.home / '.config/fetc-autopay/settings.json')

    def settings(self):
        return json.loads((self.home / '.config/fetc-autopay/settings.json').read_text())

    # -- status ------------------------------------------------------------
    def test_check_on_fresh_home_reports_nothing_done(self):
        console = FakeConsole()
        done = self.wizard(console).report()
        self.assertFalse(any(done.values()))
        self.assertIn('schedule', console.text)

    # -- prerequisites ---------------------------------------------------------
    def test_not_macos_stops(self):
        with self.assertRaisesRegex(wiz.Abort, 'macOS'):
            self.wizard(FakeConsole(), system='Linux').step_prerequisites()

    def test_missing_line_setup_prints_instructions_for_an_ai(self):
        (self.home / '.hermes').mkdir()
        with mock.patch.object(wiz.Path, 'exists', return_value=True), \
                self.assertRaises(wiz.Abort) as stop:
            self.wizard(FakeConsole()).step_prerequisites()
        self.assertIn('LINE Developers', str(stop.exception))
        self.assertIn('/line/webhook', str(stop.exception))

    def test_prerequisites_ok_turns_off_slow_card_keeping_other_values(self):
        env = self.hermes_env()
        with mock.patch.object(wiz.Path, 'exists', return_value=True):
            self.wizard(FakeConsole(confirms=[True, True])).step_prerequisites()
        values = wiz.read_env(env)
        self.assertEqual(values['LINE_SLOW_RESPONSE_THRESHOLD'], '0')
        self.assertEqual(values['LINE_CHANNEL_ACCESS_TOKEN'], 'tok')
        self.assertTrue(env.read_text().startswith('# hermes\n'))
        self.assertEqual(self.mode(env), 0o600)

    def test_owner_not_ready_stops(self):
        self.hermes_env()
        with mock.patch.object(wiz.Path, 'exists', return_value=True), self.assertRaises(wiz.Abort):
            self.wizard(FakeConsole(confirms=[False])).step_prerequisites()

    # -- install ---------------------------------------------------------------
    def test_install_copies_files_private_and_keeps_vehicles_on_update(self):
        self.paying()
        w = self.wizard(FakeConsole(confirms=[True]))
        w.step_install_files()
        p = w.p
        for name in wiz.APP_FILES:
            self.assertEqual(self.mode(p.app / name), 0o600)
        self.assertEqual(self.mode(p.private), 0o700)
        self.assertTrue((p.skill / 'SKILL.md').is_file())
        self.assertTrue((p.skill / 'scripts/fetc_owner.py').is_file())
        self.assertFalse((p.skill / 'plugin').exists())
        self.assertTrue((p.plugin / 'plugin.yaml').is_file())
        self.assertTrue(p.native.is_file())
        self.assertTrue(any(c[1:3] == ['-m', 'pip'] for c in self.runner.calls))
        wiz.write_json(p.vehicles, {'vehicles': [{'alias': 'x', 'plate': 'ABC-1234'}]})
        (p.skill / 'SKILL.md').write_text('old')
        w.step_install_files()
        self.assertEqual(json.loads(p.vehicles.read_text())['vehicles'][0]['plate'], 'ABC-1234')
        self.assertNotEqual((p.skill / 'SKILL.md').read_text(), 'old')

    def test_install_refuses_to_replace_changed_skill_without_consent(self):
        w = self.wizard(FakeConsole(confirms=[False]))
        w.p.skill.mkdir(parents=True)
        (w.p.skill / 'SKILL.md').write_text('mine')
        with self.assertRaises(wiz.Abort):
            w.step_install_files()
        self.assertEqual((w.p.skill / 'SKILL.md').read_text(), 'mine')

    # -- vehicles ------------------------------------------------------------------
    def test_vehicles_validates_and_writes_in_order(self):
        w = self.wizard(FakeConsole(answers=['', 'abc 123', 'abc-1234', '家用車', 'ABC-1234', 'xyz-5678', '', '']))
        w.step_vehicles()
        data = json.loads(w.p.vehicles.read_text())
        self.assertEqual(data, {'vehicles': [{'alias': '家用車', 'plate': 'ABC-1234'},
                                             {'alias': 'XYZ-5678', 'plate': 'XYZ-5678'}]})
        self.assertNotIn('owner_cin', data)
        self.assertEqual(self.mode(w.p.vehicles), 0o600)

    # -- owner id ---------------------------------------------------------------------
    def test_owner_id_hidden_confirmed_and_never_echoed(self):
        console = FakeConsole(secrets=['bad', 'A123456789', 'A123456780', 'a123456789', 'A123456789'])
        w = self.wizard(console)
        w.step_owner_id()
        self.assertEqual(json.loads(w.p.owner.read_text()), {'owner_cin': 'A123456789'})
        self.assertEqual(self.mode(w.p.owner), 0o600)
        self.assertNotIn('A123456789', console.text)

    def test_owner_id_gives_up_after_three_bad_tries(self):
        w = self.wizard(FakeConsole(secrets=['x', 'y', 'z']))
        with self.assertRaises(wiz.Abort):
            w.step_owner_id()
        self.assertFalse(w.p.owner.exists())

    # -- card ---------------------------------------------------------------------------
    def test_card_runs_vault_create_attached_to_terminal(self):
        w = self.wizard(FakeConsole(confirms=[True]))
        w.p.private.mkdir(parents=True)
        w.step_card()
        self.assertIn([str(w.p.native), 'vault-create'], self.runner.calls)
        self.assertIn('••••1234', '\n'.join(w.io.out))

    def test_existing_card_is_not_replaced(self):
        w = self.wizard(FakeConsole())
        w.p.private.mkdir(parents=True)
        w.p.vault.write_bytes(b'x')
        self.runner.summary = dict(CARD)
        w.step_card()
        self.assertNotIn('vault-create', [c[1] for c in self.runner.calls if len(c) > 1])

    # -- LINE policy -----------------------------------------------------------------------
    def test_policy_uses_bot_info_and_allowed_user_and_is_accepted_by_executor(self):
        self.paying()
        self.hermes_env()
        self.runner.http_map['https://api.line.me/v2/bot/info'] = (200, json.dumps({'userId': BOT}))
        w = self.wizard(FakeConsole(answers=['0', '1500'], confirms=[True]))
        w.p.private.mkdir(parents=True)
        w.step_line_policy()
        policy = json.loads(w.p.policy.read_text())
        self.assertEqual((policy['line_user_id'], policy['line_bot_id'], policy['fetc_live_limit_twd']), (USER, BOT, 1500))
        self.assertEqual(self.mode(w.p.policy), 0o600)
        import executor
        self.assertEqual(executor.Policy(policy).live_limit, 1500)

    def test_bad_line_token_stops(self):
        self.hermes_env()
        self.runner.http_map['https://api.line.me'] = (401, '')
        with self.assertRaisesRegex(wiz.Abort, 'LINE_CHANNEL_ACCESS_TOKEN'):
            self.wizard(FakeConsole()).step_line_policy()

    # -- site config --------------------------------------------------------------------------
    def test_site_config_is_valid_for_the_payment_code(self):
        self.runner.summary = dict(CARD)
        w = self.wizard(FakeConsole(answers=['pay.example.com', 'https://pay.example.com/'], confirms=[True]))
        w.p.private.mkdir(parents=True)
        w.step_site_config()
        import site_config
        cfg = site_config.load(w.p.config)
        self.assertEqual(cfg.cvv_origin, 'https://pay.example.com')
        self.assertEqual(cfg.card['last4'], '1234')
        self.assertEqual(cfg.bank['code'], '812')
        self.assertEqual(json.loads(w.p.access.read_text()), {'mode': 'link_only'})
        self.assertEqual(self.mode(w.p.config), 0o600)

    def test_site_config_stores_bot_basic_id_for_return_to_line(self):
        self.hermes_env()
        self.runner.http_map['https://api.line.me/v2/bot/info'] = (200, json.dumps({'userId': BOT, 'basicId': '@abcd1234'}))
        self.runner.summary = dict(CARD)
        w = self.wizard(FakeConsole(answers=['pay.example.com', 'https://pay.example.com/'], confirms=[True]))
        w.p.private.mkdir(parents=True)
        w.step_site_config()
        self.assertEqual(json.loads(w.p.access.read_text()), {'mode': 'link_only', 'line_basic_id': '@abcd1234'})
        import cvv_web
        self.assertEqual(cvv_web.line_return_url('@abcd1234'), 'https://line.me/R/oaMessage/@abcd1234/')

    def test_site_config_skips_unusable_basic_id(self):
        self.hermes_env()
        self.runner.http_map['https://api.line.me/v2/bot/info'] = (200, json.dumps({'userId': BOT, 'basicId': '@x"><'}))
        self.runner.summary = dict(CARD)
        w = self.wizard(FakeConsole(answers=['pay.example.com', 'https://pay.example.com/'], confirms=[True]))
        w.p.private.mkdir(parents=True)
        w.step_site_config()
        self.assertEqual(json.loads(w.p.access.read_text()), {'mode': 'link_only'})

    def test_site_config_needs_card_first(self):
        with self.assertRaisesRegex(wiz.Abort, '信用卡'):
            self.wizard(FakeConsole()).step_site_config()

    # -- CVV service -----------------------------------------------------------------------------
    def test_cvv_service_writes_agent_and_warns_when_public_url_unreachable(self):
        w = self.wizard(FakeConsole())
        wiz.write_json(w.p.config, {'cvv_origin': 'https://pay.example.com'})
        self.runner.http_map['http://127.0.0.1:8651/'] = (403, '')
        w.step_cvv_service()
        plist = plistlib.loads(w.p.agent_plist.read_bytes())
        self.assertEqual(plist['Label'], wiz.CVV_LABEL)
        self.assertEqual(plist['ProgramArguments'][-1], str(w.p.app / 'cvv_web.py'))
        self.assertTrue(any(c[:2] == ['launchctl', 'bootstrap'] for c in self.runner.calls))
        self.assertIn('Protect with Access', w.io.text if hasattr(w.io, 'text') else '')

    def test_cvv_service_not_starting_stops(self):
        w = self.wizard(FakeConsole())
        with self.assertRaisesRegex(wiz.Abort, '沒有啟動'):
            w.step_cvv_service()

    # -- Hermes ------------------------------------------------------------------------------------
    def test_hermes_enables_locks_restarts_and_checks_health(self):
        self.paying()
        self.hermes_env()
        self.runner.http_map['http://127.0.0.1:8646/line/fetc-payment/health'] = (
            200, json.dumps({'started': True, 'live_available': True}))
        self.wizard(FakeConsole(confirms=[True])).step_hermes()
        self.assertEqual(self.runner.calls[:3], [['hermes', 'plugins', 'enable', 'fetc-payment'],
                                                 ['hermes', 'curator', 'lock', 'fetc-query'],
                                                 ['hermes', 'gateway', 'restart', '--yes']])

    def test_hermes_unhealthy_stops(self):
        self.paying()
        self.hermes_env()
        self.runner.http_map['http://127.0.0.1:8646/'] = (200, json.dumps({'started': True, 'live_available': False,
                                                                           'live_error': 'live_operation_blocked'}))
        with self.assertRaisesRegex(wiz.Abort, 'live_operation_blocked'):
            self.wizard(FakeConsole(confirms=[True])).step_hermes()

    # -- schedule ------------------------------------------------------------------------------------
    def test_schedule_creates_job_and_records_id(self):
        self.paying()
        self.hermes_env()
        w = self.wizard(FakeConsole(answers=['every day', '']))
        wiz.write_json(w.p.config, {'cvv_origin': 'https://pay.example.com'})
        wiz.write_json(w.p.policy, {'line_user_id': USER})
        self.runner.cron_out = '\x1b[32mCreated job: abc123def456\x1b[0m\n'
        w.step_schedule()
        cmd = next(c for c in self.runner.calls if c[:3] == ['hermes', 'cron', 'create'])
        self.assertEqual(cmd[3], wiz.DEFAULT_SCHEDULE)
        self.assertIn('/line/fetc-payment/health', cmd[4])
        self.assertEqual(cmd[cmd.index('--deliver') + 1], 'line:' + USER)
        self.assertEqual(cmd[cmd.index('--skill') + 1], 'fetc-query')
        self.assertEqual(json.loads(w.p.config.read_text())['hermes']['schedule_job_id'], 'abc123def456')

    def test_existing_schedule_is_not_duplicated(self):
        w = self.wizard(FakeConsole())
        wiz.write_json(w.p.config, {'hermes': {'schedule_job_id': 'abc123'}})
        wiz.write_json(w.p.policy, {'line_user_id': USER})
        w.step_schedule()
        self.assertEqual(self.runner.calls, [])

    # -- query-only mode ---------------------------------------------------------------------------------
    def test_mode_step_saves_choice_and_defaults_to_query(self):
        w = self.wizard(FakeConsole(answers=['3', '']))
        w.step_mode()
        self.assertEqual(self.settings()['mode'], 'query')
        self.assertEqual(self.mode(w.p.settings), 0o600)
        self.wizard(FakeConsole(answers=['2'])).step_mode()
        self.assertEqual(self.settings()['mode'], 'query_and_pay')
        console = FakeConsole(answers=['1'])
        self.wizard(console).step_mode()
        self.assertEqual(self.settings()['mode'], 'query')
        self.assertIn('不會刪除', console.text)

    def test_query_mode_check_marks_payment_steps_not_needed(self):
        console = FakeConsole()
        done = self.wizard(console).report()
        for name in wiz.Wizard.PAY_ONLY:
            self.assertIsNone(done[name])
        self.assertIn('只查詢模式不需要', console.text)

    def test_query_mode_prerequisites_skip_xcode_and_python(self):
        self.hermes_env()
        self.runner.which = lambda name: None if name == 'swiftc' else '/usr/bin/' + name
        with mock.patch.object(wiz.Path, 'exists', return_value=True), \
                mock.patch.object(wiz, 'find_python', return_value=None):
            self.wizard(FakeConsole(confirms=[True, False])).step_prerequisites()
        self.assertFalse(any('xcrun' in c for c in self.runner.calls))

    def test_query_mode_installs_only_the_skill(self):
        w = self.wizard(FakeConsole())
        w.step_install_files()
        self.assertTrue((w.p.skill / 'scripts/fetc_mode.py').is_file())
        self.assertFalse(w.p.private.exists())
        self.assertFalse(w.p.plugin.exists())
        self.assertEqual(self.runner.calls, [])

    def test_query_mode_line_step_records_user_without_payment_limit(self):
        self.hermes_env()
        self.runner.http_map['https://api.line.me/v2/bot/info'] = (200, json.dumps({'userId': BOT}))
        w = self.wizard(FakeConsole(answers=[], confirms=[True]))
        w.step_line_policy()
        self.assertEqual(self.settings()['line_user_id'], USER)
        self.assertFalse(w.p.policy.exists())

    def test_query_mode_hermes_locks_restarts_without_payment_plugin(self):
        self.hermes_env()
        self.runner.http_map['http://127.0.0.1:8646/line/webhook/health'] = (200, '{"status": "ok"}')
        self.wizard(FakeConsole(confirms=[True])).step_hermes()
        self.assertEqual(self.runner.calls, [['hermes', 'curator', 'lock', 'fetc-query'],
                                             ['hermes', 'gateway', 'restart', '--yes']])
        self.assertTrue(self.settings()['hermes_ready'])

    def test_query_mode_schedule_uses_settings(self):
        self.hermes_env()
        wiz.fetc_mode.save_settings({'line_user_id': USER}, self.home / '.config/fetc-autopay/settings.json')
        w = self.wizard(FakeConsole(answers=['']))
        w.step_schedule()
        cmd = next(c for c in self.runner.calls if c[:3] == ['hermes', 'cron', 'create'])
        self.assertEqual(cmd[cmd.index('--deliver') + 1], 'line:' + USER)
        self.assertIn('fetc_mode.py', cmd[4])
        self.assertEqual(self.settings()['schedule_job_id'], 'abc123def456')
        self.assertFalse(w.p.config.exists())

    def test_query_mode_refuses_single_payment_step(self):
        with self.assertRaisesRegex(wiz.Abort, '--step mode'):
            self.wizard(FakeConsole()).main(only='card')

    def test_full_query_only_run_never_asks_for_a_card(self):
        self.hermes_env()
        self.runner.http_map['https://api.line.me/v2/bot/info'] = (200, json.dumps({'userId': BOT}))
        self.runner.http_map['http://127.0.0.1:8646/line/webhook/health'] = (200, '{}')
        console = FakeConsole(answers=['1', 'ABC-1234', '', '', ''],
                              secrets=['A123456789', 'A123456789'], confirms=[True, False, True, True])
        real_exists = wiz.Path.exists
        chrome = lambda path: 'Google Chrome' in str(path) or real_exists(path)
        with mock.patch.object(wiz.Path, 'exists', autospec=True, side_effect=chrome):
            self.wizard(console).main()
        text = console.text
        self.assertNotIn('信用卡', text.split('全部完成')[0].split('這套系統有兩種用法')[1].split('== 必備條件')[1])
        self.assertNotIn('vault-create', ' '.join(' '.join(c) for c in self.runner.calls))
        self.assertEqual(self.settings()['schedule_job_id'], 'abc123def456')

    # -- helpers ---------------------------------------------------------------------------------------
    def test_env_value_replaced_once(self):
        env = self.hermes_env(LINE_SLOW_RESPONSE_THRESHOLD='45')
        wiz.set_env_value(env, 'LINE_SLOW_RESPONSE_THRESHOLD', '0')
        self.assertEqual(env.read_text().count('LINE_SLOW_RESPONSE_THRESHOLD'), 1)
        self.assertEqual(wiz.read_env(env)['LINE_SLOW_RESPONSE_THRESHOLD'], '0')


if __name__ == '__main__':
    unittest.main()
