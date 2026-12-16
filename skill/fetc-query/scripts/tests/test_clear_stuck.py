import json, sqlite3, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fetc_clear_stuck as m

NOW = 1_800_000_000_000
H = 3600 * 1000


class ClearStuckTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(); p = self.p = Path(self.d.name)
        (p / 'hermes-bridge').mkdir()
        c = sqlite3.connect(p / 'live-bills.sqlite3')
        c.executescript('''CREATE TABLE payments(id TEXT PRIMARY KEY, state TEXT, updated_at INTEGER, deadline INTEGER);
            CREATE TABLE live_bindings(id TEXT PRIMARY KEY REFERENCES payments(id));
            CREATE TABLE card_form_claims(id TEXT PRIMARY KEY);
            CREATE TABLE observed_bills(bill_key TEXT PRIMARY KEY, id TEXT);''')
        rows = [('paid', 'paid', NOW - 100 * H), ('review', 'needs_review', NOW), ('old', 'awaiting_bank', NOW - 25 * H),
                ('live', 'awaiting_first', NOW - H), ('cxl', 'cancelled', NOW - 100 * H)]
        c.executemany('INSERT INTO payments VALUES (?,?,?,NULL)', rows)
        for pid, *_ in rows:
            c.execute('INSERT INTO live_bindings VALUES (?)', (pid,))
            c.execute('INSERT INTO card_form_claims VALUES (?)', (pid,))
            c.execute('INSERT INTO observed_bills VALUES (?,?)', ('k' + pid, pid))
        c.commit(); c.close()
        w = sqlite3.connect(p / 'hermes-bridge/waiting.sqlite3')
        w.execute('CREATE TABLE waits(id TEXT PRIMARY KEY, record TEXT)')
        w.executemany('INSERT INTO waits VALUES (?,?)', [('w1', json.dumps({'payment_id': 'review'})),
                                                         ('w2', json.dumps({'payment_id': 'live'}))])
        w.commit(); w.close()
        (p / 'live-worker-state.json').write_text(json.dumps({'review': {'tab': '1'}, 'live': {'tab': '2'}}))

    def tearDown(self): self.d.cleanup()

    def ids(self, table, db='live-bills.sqlite3'):
        c = sqlite3.connect(self.p / db); r = sorted(x[0] for x in c.execute('SELECT id FROM ' + table)); c.close(); return r

    def test_missing_db_is_left_missing(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(m.clear(Path(d), NOW), {'deleted': []})
            self.assertEqual(m.clear(Path(d), NOW, dry_run=True), {'stuck': []})
            self.assertFalse((Path(d) / 'live-bills.sqlite3').exists())

    def test_deletes_only_stuck_and_backs_up(self):
        out = m.clear(self.p, NOW)
        self.assertEqual(sorted(out['deleted']), ['old', 'review'])
        for t in ('payments', 'live_bindings', 'card_form_claims', 'observed_bills'):
            self.assertEqual(self.ids(t), ['cxl', 'live', 'paid'])
        self.assertEqual(self.ids('waits', 'hermes-bridge/waiting.sqlite3'), ['w2'])
        self.assertEqual(json.loads((self.p / 'live-worker-state.json').read_text()), {'live': {'tab': '2'}})
        b = sqlite3.connect(Path(out['backup']) / 'live-bills.sqlite3')
        self.assertEqual(b.execute('SELECT count(*) FROM payments').fetchone()[0], 5); b.close()

    def test_dry_run_changes_nothing(self):
        self.assertEqual(sorted(m.clear(self.p, NOW, dry_run=True)['stuck']), ['old', 'review'])
        self.assertEqual(len(self.ids('payments')), 5)
        self.assertFalse((self.p / 'backups').exists())

    def test_nothing_stuck_no_backup(self):
        m.clear(self.p, NOW)
        self.assertEqual(m.clear(self.p, NOW), {'deleted': []})

    def test_clearing_probe_unblocks_and_leaves_waits(self):
        from fetc_waiting_runtime import ClearingProbe
        orig = m.time.time
        m.time.time = lambda: NOW / 1000
        try:
            self.assertTrue(ClearingProbe(self.p / 'live-bills.sqlite3')())  # 'live' still running
        finally:
            m.time.time = orig
        self.assertEqual(self.ids('payments'), ['cxl', 'live', 'paid'])
        self.assertEqual(self.ids('waits', 'hermes-bridge/waiting.sqlite3'), ['w1', 'w2'])

    def test_expired_approval_is_stuck_but_live_or_in_flight_is_not(self):
        c = sqlite3.connect(self.p / 'live-bills.sqlite3')
        c.execute('DELETE FROM payments')
        c.executemany('INSERT INTO payments VALUES (?,?,?,?)', [
            ('ok1_expired', 'awaiting_first', NOW - 20 * 60 * 1000, NOW - 5 * 60 * 1000),
            ('cvv_expired', 'awaiting_cvv', NOW - 10 * 60 * 1000, NOW - 2 * 60 * 1000),
            ('ok2_expired', 'awaiting_final', NOW - 30 * 60 * 1000, NOW - 10 * 60 * 1000),
            ('just_expired', 'awaiting_first', NOW - 15 * 60 * 1000, NOW - 30 * 1000),
            ('ok1_open', 'awaiting_first', NOW - 60 * 1000, NOW + 14 * 60 * 1000),
            ('filling', 'starting', NOW - 60 * 1000, NOW - 5 * 60 * 1000),
            ('bank_wait', 'awaiting_bank', NOW - 60 * 1000, None)])
        c.commit(); c.close()
        self.assertEqual(sorted(m.clear(self.p, NOW, dry_run=True)['stuck']),
                         ['cvv_expired', 'ok1_expired', 'ok2_expired'])


if __name__ == '__main__': unittest.main()
