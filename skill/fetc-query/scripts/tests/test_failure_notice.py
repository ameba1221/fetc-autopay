import json, sqlite3, sys, tempfile, unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

NOW = 1_800_000_000_000


class FakeExecutor:
    def __init__(self, path):
        self.path = path
        c = sqlite3.connect(path)
        c.executescript('''CREATE TABLE payments(id TEXT PRIMARY KEY, state TEXT, amount_twd INTEGER, updated_at INTEGER);
                           CREATE TABLE live_bindings(id TEXT PRIMARY KEY, plate TEXT);''')
        c.executemany('INSERT INTO payments VALUES (?,?,?,?)', [
            ('pre', 'needs_review', 17, NOW - 60_000), ('post', 'needs_review', 21, NOW - 60_000),
            ('old', 'needs_review', 4, NOW - 7 * 3600 * 1000), ('ok', 'awaiting_first', 9, NOW)])
        c.executemany('INSERT INTO live_bindings VALUES (?,?)', [(i, 'ABC-1234') for i in ('pre', 'post', 'old', 'ok')])
        c.commit(); c.close()

    def clock(self): return NOW

    @contextmanager
    def db(self):
        c = sqlite3.connect(self.path); c.row_factory = sqlite3.Row
        try: yield c
        finally: c.close()


class FailureNoticeTests(unittest.TestCase):
    def setUp(self):
        import fetc_live_runtime as live
        self.live = live
        self.dir = tempfile.TemporaryDirectory(); self.p = Path(self.dir.name)
        (self.p / 'live-worker-state.json').write_text(json.dumps({'post': {'submitted_at': 1, 'tab': '1'}, 'pre': {'tab': '2'}}))
        self.sent = []
        rt = live.LiveRuntime.__new__(live.LiveRuntime)
        rt.executor = FakeExecutor(self.p / 'db.sqlite3')
        rt.policy = mock.Mock(user='U' + '0' * 32)
        rt.send = lambda payload, key: self.sent.append((payload, key)) or {'message_id': '1'}
        self.rt = rt
        for name, value in (('PRIVATE', self.p),):
            patcher = mock.patch.object(live, name, value); patcher.start(); self.addCleanup(patcher.stop)
        patcher = mock.patch.object(live.LiveRuntime, 'FAILURE_LEDGER', self.p / 'hermes-bridge/failure-notices.json')
        patcher.start(); self.addCleanup(patcher.stop)

    def tearDown(self): self.dir.cleanup()

    def texts(self): return {k: p['messages'][0]['text'] for p, k in self.sent}

    def test_notifies_recent_failures_once_and_says_whether_card_was_sent(self):
        self.assertEqual(sorted(self.rt.report_failures()), ['post', 'pre'])
        texts = list(self.texts().values())
        pre = next(t for t in texts if 'NT$17' in t); post = next(t for t in texts if 'NT$21' in t)
        self.assertIn('這筆沒有扣款', pre)
        self.assertIn('已送出', post); self.assertNotIn('沒有扣款', post)
        for t in texts:  # owner-facing wording only (2026-12-04)
            self.assertTrue(t.startswith('遠通付款未完成 '))
            self.assertNotIn('交易', t); self.assertNotIn('流程 A', t)
        self.assertFalse(any('NT$4' in t or 'NT$9' in t for t in texts))
        self.assertEqual(self.rt.report_failures(), [])
        self.assertEqual(len(self.sent), 2)

    def test_send_failure_is_not_retried_every_tick(self):
        self.rt.send = mock.Mock(side_effect=RuntimeError('line down'))
        self.assertEqual(self.rt.report_failures(), [])
        self.rt.report_failures()
        self.assertEqual(self.rt.send.call_count, 2)  # once per payment, never again


class ContinueTests(unittest.TestCase):
    def test_paid_notice_triggers_flow_a_for_next_vehicle(self):
        import fetc_live_runtime as live
        rt = live.LiveRuntime.__new__(live.LiveRuntime)
        with mock.patch('subprocess.Popen') as popen:
            self.assertTrue(rt.continue_with_next_vehicle())
        args = popen.call_args[0][0]
        self.assertEqual(args[1:], ['cron', 'run', '0123456789ab'])

    def test_runtime_built_without_init_never_starts_real_job(self):
        import fetc_live_runtime as live
        rt = live.LiveRuntime.__new__(live.LiveRuntime)
        self.assertFalse(getattr(rt, 'continue_after_paid', False))


if __name__ == '__main__': unittest.main()
