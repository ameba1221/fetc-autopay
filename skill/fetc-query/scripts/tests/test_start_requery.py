import sys, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fetc_start_requery as sr


class StartRequeryTests(unittest.TestCase):
    def run_with(self, stdout):
        calls = []
        def run(cmd, **kw):
            calls.append(cmd[1:]); return SimpleNamespace(stdout=stdout if cmd[2] == 'run' else '', returncode=0)
        return sr.main(['abc123def456'], run=run), calls

    def test_removes_job_only_after_it_really_ran(self):
        code, calls = self.run_with('Triggered job\n  Ran now: succeeded.\n')
        self.assertEqual(code, 0)
        self.assertEqual(calls, [['cron', 'run', 'abc123def456'], ['cron', 'remove', 'abc123def456']])

    def test_keeps_job_as_fallback_when_not_executed(self):
        code, calls = self.run_with('  It will run on the next scheduler tick.\n')
        self.assertEqual(code, 1)
        self.assertEqual(calls, [['cron', 'run', 'abc123def456']])

    def test_rejects_bad_job_id(self):
        with self.assertRaises(SystemExit):
            sr.main(['../../x'], run=lambda *a, **k: self.fail('ran'))


class HandoffStartNowTests(unittest.TestCase):
    def test_only_real_profile_home_starts_a_process(self):
        import fetc_waiting_runtime as w
        with mock.patch('subprocess.Popen') as popen:
            self.assertFalse(w.CronHandoff('/tmp/not-hermes-home', None).start_now('abc123def456'))
            popen.assert_not_called()
            self.assertTrue(w.CronHandoff(Path.home() / '.hermes', None).start_now('abc123def456'))
            args = popen.call_args[0][0]
            self.assertTrue(args[1].endswith('fetc_start_requery.py')); self.assertEqual(args[2], 'abc123def456')


if __name__ == '__main__': unittest.main()
