import json, sqlite3, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fetc_tabs


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(); self.p = Path(self.dir.name)
        (self.p / 'hermes-bridge').mkdir()
        c = sqlite3.connect(self.p / 'live-bills.sqlite3')
        c.execute('CREATE TABLE payments(id TEXT PRIMARY KEY, state TEXT)')
        c.executemany('INSERT INTO payments VALUES (?,?)', [('live', 'awaiting_bank'), ('done', 'paid')])
        c.commit(); c.close()
        (self.p / 'live-worker-state.json').write_text(json.dumps(
            {'live': {'tab': '11'}, 'done': {'tab': '22'}}))
        w = sqlite3.connect(self.p / 'hermes-bridge/waiting.sqlite3')
        w.execute('CREATE TABLE waits(id TEXT PRIMARY KEY, record TEXT)')
        w.executemany('INSERT INTO waits VALUES (?,?)', [
            ('a', json.dumps({'state': 'verified', 'fresh': {'tab': '33'}})),
            ('b', json.dumps({'state': 'expired', 'fresh': {'tab': '44'}}))])
        w.commit(); w.close()

    def tearDown(self): self.dir.cleanup()

    def run_cleanup(self, keep=()):
        closed = []
        out = fetc_tabs.cleanup(keep, private=self.p, lister=lambda: ['11', '22', '33', '44', '55'],
                                closer=closed.extend)
        self.assertEqual(out, closed)
        return closed

    def test_keeps_active_payment_and_verified_requery(self):
        self.assertEqual(self.run_cleanup(), ['22', '44', '55'])

    def test_submitted_frozen_payment_keeps_tab_as_evidence(self):
        c = sqlite3.connect(self.p / 'live-bills.sqlite3')
        c.executemany('INSERT INTO payments VALUES (?,?)', [('sent', 'needs_review'), ('unsent', 'needs_review')]); c.commit(); c.close()
        state = json.loads((self.p / 'live-worker-state.json').read_text())
        state.update({'sent': {'tab': '55', 'submitted_at': 1}, 'unsent': {'tab': '44'}})
        (self.p / 'live-worker-state.json').write_text(json.dumps(state))
        self.assertEqual(self.run_cleanup(), ['22', '44'])

    def test_explicit_keep(self):
        self.assertEqual(self.run_cleanup(keep=['55']), ['22', '44'])

    def test_no_state_files_closes_all_fetc_tabs(self):
        empty = tempfile.TemporaryDirectory()
        closed = []
        fetc_tabs.cleanup((), private=Path(empty.name), lister=lambda: ['1', '2'], closer=closed.extend)
        self.assertEqual(closed, ['1', '2']); empty.cleanup()

    def test_nothing_to_close_never_calls_chrome(self):
        fetc_tabs.cleanup((), private=self.p, lister=lambda: ['11'], closer=lambda ids: self.fail('closed'))

    def test_scripts_only_match_fetc_host(self):
        self.assertIn('starts with "https://www.fetc.net.tw/"', fetc_tabs.LIST_SCRIPT)
        self.assertIn('starts with "https://www.fetc.net.tw/"', fetc_tabs.CLOSE_SCRIPT)

    def test_quiet_cleanup_never_raises(self):
        orig = fetc_tabs.cleanup
        fetc_tabs.cleanup = lambda keep: (_ for _ in ()).throw(RuntimeError('x'))
        try: self.assertIsNone(fetc_tabs.cleanup_quietly())
        finally: fetc_tabs.cleanup = orig


if __name__ == '__main__': unittest.main()
