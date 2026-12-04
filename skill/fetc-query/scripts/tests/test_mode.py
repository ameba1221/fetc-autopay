import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fetc_mode


class ModeFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / 'cfg' / 'settings.json'

    def test_missing_or_broken_settings_mean_query_only(self):
        self.assertEqual(fetc_mode.load_mode(self.path), 'query')
        self.path.parent.mkdir()
        for content in ('not json', '[]', '{}', '{"mode": "pay"}', '{"mode": 1}', '{"mode": "QUERY_AND_PAY"}'):
            with self.subTest(content=content):
                self.path.write_text(content)
                self.assertEqual(fetc_mode.load_mode(self.path), 'query')
                self.assertFalse(fetc_mode.pays(self.path))

    def test_save_merges_and_keeps_file_private(self):
        fetc_mode.save_settings({'mode': 'query_and_pay'}, self.path)
        fetc_mode.save_settings({'schedule_job_id': 'abc123'}, self.path)
        self.assertEqual(fetc_mode.load_settings(self.path), {'mode': 'query_and_pay', 'schedule_job_id': 'abc123'})
        self.assertTrue(fetc_mode.pays(self.path))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_unknown_mode_is_never_written(self):
        with self.assertRaises(ValueError):
            fetc_mode.save_settings({'mode': 'pay'}, self.path)
        self.assertFalse(self.path.exists())

    def test_env_overrides_default_path(self):
        fetc_mode.save_settings({'mode': 'query_and_pay'}, self.path)
        with mock.patch.dict(os.environ, {'FETC_SETTINGS_FILE': str(self.path)}):
            self.assertEqual(fetc_mode.load_mode(), 'query_and_pay')


def fresh(name):
    """Load the real script even if another test left a stub in sys.modules."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('real_' + name, Path(fetc_mode.__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(main, argv, **kw):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(argv, **kw)
    return code, json.loads(out.getvalue())


class QueryOnlyGuardTests(unittest.TestCase):
    def test_waiting_check_is_clear_without_payment_storage(self):
        fetc_waiting = fresh('fetc_waiting')
        self.assertEqual(run(fetc_waiting.main, ['check'], mode='query'),
                         (0, {'state': 'clear', 'payment_allowed': False, 'mode': 'query'}))

    def test_waiting_never_sends_a_payment_card_in_query_mode(self):
        fetc_waiting = fresh('fetc_waiting')
        argv = ['notice', 'ABC-1234', '--bills-json', '["X1"]', '--total', '100']
        self.assertEqual(run(fetc_waiting.main, argv, mode='query'), (2, {'error': 'query_only_mode'}))
        for command in (['resume', 'x'], ['list'], ['recover']):
            self.assertEqual(run(fetc_waiting.main, command, mode='query')[0], 2)

    def test_live_start_refuses_in_query_mode(self):
        fetc_live_start = fresh('fetc_live_start')
        argv = ['ABC-1234', '--bills-json', '["X1"]', '100', '1', '--wait-id', 'w']
        self.assertEqual(run(fetc_live_start.main, argv, mode='query'), (2, {'error': 'query_only_mode'}))

    def test_real_invocation_reads_the_settings_file(self):
        fetc_waiting = fresh('fetc_waiting')
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {'FETC_SETTINGS_FILE': str(Path(d) / 'missing.json')}):
            self.assertEqual(run(fetc_waiting.main, ['check'])[1]['mode'], 'query')


if __name__ == '__main__':
    unittest.main()
