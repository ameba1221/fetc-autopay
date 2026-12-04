import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from fetc_waiting_runtime import WaitingRuntime, PREFIX

class PersistentCardTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.sent=[];self.now=1000
        self.rt=WaitingRuntime(Path(self.tmp.name)/'waiting.sqlite3',SimpleNamespace(bot='bot',user='owner'),
            lambda p,k:self.sent.append((p,k)) or {'message_id':str(2000+len(self.sent))},lambda:False,None,clock=lambda:self.now)

    def test_waiting_actions_are_in_persistent_message_not_quick_reply(self):
        r=self.rt.notice('ABC-123',['B1'],4)
        payload=self.sent[0][0]
        self.assertFalse(any('quickReply' in m for m in payload['messages']))
        cards=[m for m in payload['messages'] if m['type']=='template']
        self.assertEqual(len(cards),1)
        self.assertEqual(cards[0]['template']['type'],'confirm')
        self.assertLessEqual(len(cards[0]['template']['text']),240)
        actions=cards[0]['template']['actions']
        self.assertEqual([a['label'] for a in actions],['現在處理','稍後'])
        self.assertEqual([a['data'] for a in actions],[PREFIX+'ready:'+r['id'],PREFIX+'later:'+r['id']])
        self.assertTrue(all(a['type']=='postback' for a in actions))

    def test_many_bills_collapse_to_count_within_card_limit(self):
        bills=['%011dN'%i for i in range(30)]
        self.rt.notice('ABC-123',bills,300)
        text=self.sent[0][0]['messages'][0]['template']['text']
        self.assertEqual(text,'遠通欠費 ABC-123\n帳單 30 張\n欠費 NT$300')

    def test_show_card_reuses_same_wait_once_without_renewing(self):
        r=self.rt.notice('ABC-123',['B1'],4)
        self.assertTrue(callable(getattr(self.rt,'show_card',None)), 'missing explicit presentation repair')
        old_expiry=r['expires_at'];self.now+=3600
        repaired=self.rt.show_card(r['id']);again=self.rt.show_card(r['id'])
        self.assertEqual(len(self.sent),2)
        self.assertEqual(repaired['id'],r['id'])
        self.assertEqual(again['state'],'waiting')
        self.assertEqual(repaired['expires_at'],old_expiry)
        self.assertEqual(repaired['card_repost_state'],'delivered')
        self.assertNotIn('job_id',repaired)
        message=self.sent[-1][0]['messages'][0]
        self.assertEqual(message['type'],'template')
        self.assertEqual(message['template']['actions'][0]['data'],PREFIX+'ready:'+r['id'])

    def test_show_card_rejects_expired_or_started_and_no_retry_after_ambiguity(self):
        r=self.rt.notice('ABC-123',['B1'],4)
        self.now=r['expires_at']
        with self.assertRaisesRegex(Exception,'card_not_actionable'):self.rt.show_card(r['id'])
        self.now=1001
        with self.rt.db() as c:self.rt._save(c,self.rt._get(c,r['id']),'queued')
        with self.assertRaisesRegex(Exception,'card_not_actionable'):self.rt.show_card(r['id'])
        with self.rt.db() as c:self.rt._save(c,self.rt._get(c,r['id']),'waiting')
        calls=[]
        def fail(p,k):calls.append(k);raise OSError('unknown')
        self.rt.send=fail
        with self.assertRaisesRegex(Exception,'card_redelivery_unknown'):self.rt.show_card(r['id'])
        again=self.rt.show_card(r['id'])
        self.assertEqual(again['card_repost_state'],'delivery_unknown')
        self.assertEqual(len(calls),1)

if __name__=='__main__':unittest.main()
