"""Offline membership/double-charge persistence; no actual native fill."""
import json, sqlite3, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
import executor as e

class MembershipTests(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name)
        self.policy=e.Policy({'line_user_id':'U'+'1'*32,'line_bot_id':'U'+'2'*32,'merchants':{'fetc':100},'require_cvv':True,'fetc_live_limit_twd':100})
        self.worker=SimpleNamespace(checkout=lambda pid:self.expected[pid])
        self.store=e.LiveExecutor(self.root,self.policy,self.worker);self.expected={}
    def stage(self,refs,amount=17):
        b=dict(origin='https://www.fetc.net.tw',merchant='fetc',plate='ABC-1234',currency='TWD',amount_twd=amount,**e.bill_scope(refs))
        r=e.stage_bill(self.root,self.policy,b);self.expected[r['id']]=dict(b,payment_id=r['id'],card_id=self.store.card_id,last4='1234')
        return r['id']
    def paid(self,pid):
        with self.store.db() as c:self.store.move(c,pid,'paid')
    def test_paid_multi_blocks_partial_overlap_at_stage_and_preactivated_observation(self):
        a=self.stage(['A','B']);stale=self.stage(['B','C']);self.store.activate(a,['B','A']);self.paid(a)
        for refs in (['A'],['B'],['B','C'],['B','C','D']):
            with self.subTest(refs=refs),self.assertRaisesRegex(e.Rejected,'bill_overlap'):
                self.stage(refs)
        with self.assertRaisesRegex(e.Rejected,'bill_overlap'):self.store.activate(stale,['C','B'])
        self.assertEqual(self.stage(['B','A']),a)
    def test_historical_singleton_blocks_multi_after_legacy_schema_migration(self):
        pid=self.stage('A');self.store.activate(pid,'A');self.paid(pid)
        with self.store.db() as c:
            c.execute('ALTER TABLE live_bindings DROP COLUMN bill_refs')
            c.execute('ALTER TABLE observed_bills DROP COLUMN bill_refs')
        self.store=e.LiveExecutor(self.root,self.policy,self.worker)
        with self.assertRaisesRegex(e.Rejected,'bill_overlap'):self.stage(['B','A'])
        self.assertEqual(self.store.status(pid)['state'],'paid')
        with self.store.db() as c:
            self.assertEqual(self.store.binding(c,self.store.find(c,pid))['bill_ref'],'A')
    def test_order_invariant_duplicate_input_rejected_cancelled_overlap_released(self):
        pid=self.stage(['B','A']);self.assertEqual(self.stage(['A','B']),pid)
        for refs in (['A','A'],[],['A',17]):
            with self.assertRaises(e.Rejected):self.stage(refs)
        self.store.activate(pid,['B','A']);self.store.cancel(pid)
        other=self.stage(['B','C']);self.assertEqual(self.store.activate(other,['B','C'])['state'],'awaiting_first')
    def test_concurrent_overlap_activation_only_one_global_payment(self):
        a=self.stage(['A','B']);b=self.stage(['B','C'])
        def run(pair):
            try:return self.store.activate(*pair)['state']
            except e.Rejected:return 'rejected'
        with ThreadPoolExecutor(2) as pool:results=list(pool.map(run,[(a,['A','B']),(b,['B','C'])]))
        self.assertCountEqual(results,['awaiting_first','rejected'])
        with self.store.db() as c:self.assertEqual(c.execute('SELECT count(*) FROM payments').fetchone()[0],1)

    def test_legacy_observation_can_activate_without_restaging(self):
        pid=self.stage('A')
        with self.store.db() as c:c.execute('ALTER TABLE observed_bills DROP COLUMN bill_refs')
        self.store=e.LiveExecutor(self.root,self.policy,self.worker)
        self.assertEqual(self.store.activate(pid,'A')['state'],'awaiting_first')
        with self.store.db() as c:
            self.assertEqual(json.loads(c.execute('SELECT bill_refs FROM observed_bills WHERE id=?',(pid,)).fetchone()[0]),['A'])

    def test_persisted_scalar_cannot_hide_a_member_of_a_paid_scope(self):
        pid=self.stage('A');self.store.activate(pid,'A');self.paid(pid)
        with self.store.db() as c:c.execute("UPDATE live_bindings SET bill_refs='[\"B\",\"C\"]' WHERE id=?",(pid,))
        with self.assertRaisesRegex(e.Rejected,'stored_bill_scope'):self.stage(['A','D'])

    def test_stage_reuse_rejects_every_noncanonical_observed_scope(self):
        pid=self.stage(['A','B'])
        for encoded in ('', 'null', '"A"', '{}', '17', '["B","A"]', '["A","C"]', '["A","A"]', None):
            with self.subTest(encoded=encoded):
                with self.store.db() as c:c.execute('UPDATE observed_bills SET bill_refs=? WHERE id=?',(encoded,pid))
                with self.assertRaises(e.Rejected):self.stage(['A','B'])

    def test_activate_rejects_every_noncanonical_observed_scope(self):
        pid=self.stage(['A','B'])
        for encoded in ('', 'null', '"A"', '{}', '17', '["B","A"]', '["A","C"]', '["A","A"]', None):
            with self.subTest(encoded=encoded):
                with self.store.db() as c:c.execute('UPDATE observed_bills SET bill_refs=? WHERE id=?',(encoded,pid))
                with self.assertRaises(e.Rejected):self.store.activate(pid,['A','B'])

    def test_singleton_null_observation_remains_legacy_compatible_but_scalar_json_is_not(self):
        pid=self.stage('A')
        with self.store.db() as c:c.execute('UPDATE observed_bills SET bill_refs=NULL WHERE id=?',(pid,))
        self.assertEqual(self.stage('A'),pid)
        with self.store.db() as c:c.execute('UPDATE observed_bills SET bill_refs=? WHERE id=?',('"A"',pid))
        with self.assertRaises(e.Rejected):self.stage('A')
        with self.assertRaises(e.Rejected):self.store.activate(pid,'A')
