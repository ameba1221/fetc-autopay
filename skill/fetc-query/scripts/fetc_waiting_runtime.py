"""Durable, seven-day processing intent, NOT a payment authorization.

Only non-secret bill identity/ownership/delivery history lives in this store.
No LiveExecutor, browser or card page is constructed while a human is absent.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid
from fetc_payment_bridge import Blocked, private_dir
import fetc_site

PREFIX = 'fetc:wait:v1:'
VALIDITY = 7 * 86400


# A notice in one of these states still owns its bill set; any other state is
# finished and a fresh query result gets a new notice automatically.
QUERY_LEASE_SECONDS = 600
FRESH_SECONDS = 600

LIVE_NOTICE_STATES = ('sending', 'delivery_unknown', 'waiting', 'deferred', 'held',
                      'dispatching', 'queued', 'verified', 'preparing')


def binding(plate, bills, total):
    if not isinstance(plate,str) or not re.fullmatch(r'[A-Z0-9-]{3,16}',plate):
        raise Blocked('invalid_plate')
    if (not isinstance(bills,list) or not bills or len(bills)>100
            or any(not isinstance(b,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',b) for b in bills)
            or len(set(bills))!=len(bills)):
        raise Blocked('stable_bill_ids_required')
    if type(total) is not int or not 1<=total<=100000:
        raise Blocked('invalid_total')
    return {'plate':plate,'bill_ids':sorted(bills),'total':total}


class WaitingRuntime:
    def __init__(self,path,policy,send,blocked,handoff,clock=time.time):
        self.path=Path(path); self.policy=policy; self.send=send
        self.blocked=blocked; self.handoff=handoff; self.clock=clock
        private_dir(self.path.parent)
        if self.path.is_symlink(): raise Blocked('unsafe_waiting_store')
        with self.db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS waits(id TEXT PRIMARY KEY, bot TEXT NOT NULL, owner TEXT NOT NULL, identity TEXT NOT NULL, record TEXT NOT NULL, UNIQUE(bot,owner,identity))')
        os.chmod(self.path,0o600)

    @contextmanager
    def db(self):
        c=sqlite3.connect(self.path,timeout=30)
        try:
            c.execute('BEGIN IMMEDIATE')
            yield c
            c.commit()
        except BaseException:
            c.rollback(); raise
        finally: c.close()

    def _get(self,c,ident):
        row=c.execute('SELECT record FROM waits WHERE id=? AND bot=? AND owner=?',
                      (ident,self.policy.bot,self.policy.user)).fetchone()
        if row is None: raise Blocked('unknown_wait')
        return json.loads(row[0])

    def _save(self,c,r,state=None):
        if state is not None:
            r['state']=state
            r['history'].append({'at':int(self.clock()),'state':state})
        r['updated_at']=int(self.clock())
        c.execute('UPDATE waits SET record=? WHERE id=?',(json.dumps(r,ensure_ascii=False),r['id']))
        return r

    @contextmanager
    def read_db(self):
        c=sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True,timeout=5)
        try:
            c.execute('PRAGMA query_only=ON')
            yield c
        finally: c.close()

    def inspect(self,ident):
        with self.read_db() as c: return self._get(c,ident)

    def notice(self,plate,bills,total,summary='',*,supersede=False,fee_inclusive_total=None):
        # --total is the query's arrears snapshot, never an invented fee total.
        b=binding(plate,bills,total)
        if fee_inclusive_total is not None and (type(fee_inclusive_total) is not int
                or not total<=fee_inclusive_total<=100000):
            raise Blocked('invalid_fee_total')
        if not isinstance(summary,str) or len(summary)>300 or any(ord(x)<32 for x in summary):
            raise Blocked('invalid_summary')
        # Summary is not persisted: mutable/free-form text cannot create variants
        # or accidentally retain a URL/token. The notification uses fixed text.
        stable={key:b[key] for key in ('plate','bill_ids')}
        with self.db() as c:
            # Read legacy amount-based identities too. Only the latest explicit
            # generation owns this stable bill set; amounts never create variants.
            matches=[json.loads(row[0]) for row in c.execute(
                'SELECT record FROM waits WHERE bot=? AND owner=? ORDER BY rowid DESC',
                (self.policy.bot,self.policy.user))]
            prior=next((r for r in matches if all(r[k]==v for k,v in stable.items())),None)
            if prior:
                if self.clock()>=prior['expires_at'] and prior['state'] in (
                        'sending','delivery_unknown','waiting','deferred','held','changed'):
                    self._save(c,prior,'expired')
                if prior['state'] in LIVE_NOTICE_STATES:
                    # Still open (or its delivery is unknown): never push a
                    # second card for the same bills, unless only the amount
                    # changed on an idle notice -- then the old card is void.
                    if not (prior['total']!=total and prior['state'] in ('waiting','deferred','held')):
                        if supersede: raise Blocked('supersession_not_allowed')
                        return prior
                    prior['changed_query_total']=total
                    self._save(c,prior,'changed')
                # Finished generations (superseded, expired, handed off to a
                # payment that is gone, failed, ...) never block a new notice.
                if prior['state']!='superseded':
                    self._save(c,prior,'superseded')
            now=int(self.clock()); ident=str(uuid.uuid4())
            identity=hashlib.sha256(json.dumps(stable,sort_keys=True).encode()).hexdigest()+':'+ident
            r=dict(b,arrears_twd=total,fee_inclusive_total_twd=fee_inclusive_total,
                   id=ident,state='sending',created_at=now,updated_at=now,
                   expires_at=now+VALIDITY,retry_key=str(uuid.uuid5(uuid.NAMESPACE_URL,'fetc:wait:'+ident)),
                   message_id=None,history=[{'at':now,'state':'sending'}])
            if prior: r['supersedes']=prior['id']
            c.execute('INSERT INTO waits VALUES(?,?,?,?,?)',(ident,self.policy.bot,self.policy.user,identity,json.dumps(r)))
        # Persist sending BEFORE IO. An ambiguous send is never retried by tick,
        # another scheduler run, or another newly worded push.
        try:
            receipt=self.send(self.payload(r),r['retry_key'])
            mid=receipt['message_id']
            if not isinstance(mid,str) or not mid.isdecimal(): raise Blocked('invalid_notice_receipt')
        except Exception:
            with self.db() as c:
                self._save(c,self._get(c,ident),'delivery_unknown')
            raise
        with self.db() as c:
            r=self._get(c,ident); r['message_id']=mid
            return self._save(c,r,'waiting')

    def records(self):
        with self.read_db() as c:
            return [json.loads(row[0]) for row in c.execute(
                'SELECT record FROM waits WHERE bot=? AND owner=? ORDER BY rowid',
                (self.policy.bot,self.policy.user))]

    def is_armed(self):
        return any(r['state'] in ('sending','delivery_unknown','waiting','deferred','held') and self.clock()<r['expires_at'] for r in self.records())

    def recorded_prompt_ids(self,message_ids):
        return {r['message_id'] for r in self.records() if r.get('message_id') in message_ids}

    def tick(self):
        # Query-only lease: scheduler start-up (~80s seen) + a query with several
        # model turns (~60s each seen). 240s proved too short in practice. Revocation is not
        # cancellation: even a still-running cron cannot finish/consume later.
        # Never expire preparing: uncertain payment work needs manual review.
        for record in self.records():
            job=None; observation=None
            if record['state'] in ('dispatching','queued'):
                try:
                    job=self.handoff.find(record['handoff_id'])
                    observation={'exists':bool(job),'id':job.get('id') if job else None,
                        'last_status':job.get('last_status') if job else None,
                        'last_run_at':job.get('last_run_at') if job else None}
                except Exception:
                    observation={'lookup':'unavailable'}
            with self.db() as c:
                r=self._get(c,record['id'])
                if r['state'] in ('dispatching','queued'):
                    r['job_observation']=observation
                    if self.clock()>=r['expires_at']:
                        self._save(c,r,'expired')
                    elif self.clock()>=r.get('query_lease_until',r['claimed_at']+QUERY_LEASE_SECONDS):
                        self._save(c,r,'query_expired')
                    elif job and r['state']=='dispatching':
                        r['job_id']=job['id']; self._save(c,r,'queued')
                    else: self._save(c,r)
                elif r['state'] in ('sending','delivery_unknown','waiting','deferred','held','changed'):
                    if self.clock()>=r['expires_at']: self._save(c,r,'expired')
                elif r['state']=='verified':
                    if self.clock()>=r['expires_at'] or self.clock()-r['fresh']['observed_at']>FRESH_SECONDS:
                        self._save(c,r,'expired')
        return {'state':'waiting_idle'}

    def resume(self,ident,*,provenance='local_operator'):
        """Trusted local operator equivalent of an authenticated ready tap."""
        if provenance not in ('local_operator','signed_line'): raise Blocked('invalid_claim_provenance')
        self.tick()
        with self.db() as c:
            r=self._get(c,ident)
            if r['state'] not in ('waiting','deferred','held'): return r
            if int(self.clock())>=r['expires_at']: return self._save(c,r,'expired')
            others=[json.loads(row[0]) for row in c.execute(
                'SELECT record FROM waits WHERE bot=? AND owner=? AND id!=?',
                (self.policy.bot,self.policy.user,ident))]
            if self.blocked() or any(other['state'] in ('dispatching','queued','verified','preparing') for other in others):
                return self._save(c,r,'held')
            # Claim commits before any cron IO. No automatic retry can create
            # another job after an uncertain create result or process crash.
            r['claimed_at']=int(self.clock())
            r['claim_provenance']=provenance
            r['query_lease_until']=r['claimed_at']+QUERY_LEASE_SECONDS
            r['handoff_id']='fetc-ready:'+r['id']
            self._save(c,r,'dispatching')
        try:
            job=self.handoff.create(r)
        except Exception:
            # Leave dispatching durable. Recovery is lookup-only.
            raise Blocked('handoff_delivery_unknown') from None
        with self.db() as c:
            r=self._get(c,ident)
            if r['state']!='dispatching': return r
            if self.clock()>=r['expires_at']: return self._save(c,r,'expired')
            if self.clock()>=r['query_lease_until']: return self._save(c,r,'query_expired')
            r['job_id']=job['id']
            return self._save(c,r,'queued')

    def finish(self,ident,plate=None,bills=None,total=None,session=None,tab=None,observed_at=None,failed=False):
        """Trusted query agent reports an observation; never authorizes payment.

        session/tab are non-secret identifiers of the NEW dedicated query.
        This is an operator assertion, not browser attestation. Native executor
        still verifies its checkout and obtains a new approval independently.
        """
        with self.db() as c:
            r=self._get(c,ident)
            if r['state'] not in ('queued','verified'): return r
            replay=r['state']=='verified'
            if self.clock()>=r['expires_at']: return self._save(c,r,'expired')
            if not replay and self.clock()>=r.get('query_lease_until',r['claimed_at']+QUERY_LEASE_SECONDS):
                return self._save(c,r,'query_expired')
            if failed: return self._save(c,r,'query_failed')
            if self.blocked(): return self._save(c,r,'held_after_query')
            if (type(observed_at) is not int or observed_at<r['claimed_at']
                    or not 0<=self.clock()-observed_at<=FRESH_SECONDS):
                raise Blocked('stale_observation')
            for value in (session,tab):
                if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',value):
                    raise Blocked('fresh_session_required')
            if plate!=r['plate']: raise Blocked('wrong_vehicle')
            if replay:
                if self.clock()-r['fresh']['observed_at']>FRESH_SECONDS: return self._save(c,r,'expired')
                candidate=dict(binding(plate,bills,total),session=session,tab=tab,observed_at=observed_at)
                if candidate!=r['fresh']: raise Blocked('verified_observation_mismatch')
                return r
            if type(total) is int and total==0:
                if bills!=[]: raise Blocked('inconsistent_zero')
                r['fresh']={'plate':plate,'bill_ids':[],'total':0,'session':session,'tab':tab,'observed_at':observed_at}
                return self._save(c,r,'no_arrears')
            fresh=binding(plate,bills,total)
            r['fresh']=dict(fresh,session=session,tab=tab,observed_at=observed_at)
            if fresh!={key:r[key] for key in ('plate','bill_ids','total')}:
                return self._save(c,r,'changed')
            return self._save(c,r,'verified')

    def consume(self,ident,plate,bills,arrears,tab):
        """One-use query proof, NOT payment approval. No retry after commit.

        Must be called inside live-start immediately before stage/activate.
        The exact intended stable membership and its scoped base total must
        match; unrelated bills and fee-inclusive totals are not query proofs.
        """
        with self.db() as c:
            r=self._get(c,ident)
            if r['state']!='verified': raise Blocked('waiting_proof_not_verified')
            fresh=r['fresh']
            if (self.clock()>=r['expires_at'] or not 0<=self.clock()-fresh['observed_at']<=FRESH_SECONDS
                    or fresh['observed_at']<r['claimed_at']):
                raise Blocked('stale_waiting_proof')

            expected={k:r[k] for k in ('plate','bill_ids','total')}
            candidate=binding(plate,bills,arrears)
            if candidate!=expected or any(fresh[k]!=v for k,v in expected.items()) or tab!=fresh['tab']:
                raise Blocked('waiting_binding_mismatch')
            others=[json.loads(row[0]) for row in c.execute(
                'SELECT record FROM waits WHERE bot=? AND owner=? AND id!=?',
                (self.policy.bot,self.policy.user,ident))]
            if self.blocked() or any(other['state'] in ('dispatching','queued','verified','preparing') for other in others):
                raise Blocked('payment_blocked')
            r['preparing_at']=int(self.clock())
            return self._save(c,r,'preparing')

    def payment_handoff(self,ident,payment_id,fee_total):
        # The native engine now owns the pending transaction. PendingProbe
        # keeps all other work gated until paid/cancelled, including needs_review.
        with self.db() as c:
            r=self._get(c,ident)
            if r['state']!='preparing': raise Blocked('waiting_proof_already_used')
            r['payment_id']=payment_id; r['fee_inclusive_total_twd']=fee_total
            return self._save(c,r,'payment_handoff')

    def receive(self,raw,signature,verify):
        if not verify(raw,signature): raise Blocked('invalid_line_signature')
        body=json.loads(raw)
        if body.get('destination')!=self.policy.bot: raise Blocked('unexpected_line_destination')
        results=[]
        for e in body.get('events',[]):
            if (not isinstance(e,dict) or e.get('type')!='postback' or e.get('mode')!='active'
                    or e.get('source')!={'type':'user','userId':self.policy.user}): continue
            data=e.get('postback',{}).get('data','')
            if not isinstance(data,str) or not data.startswith(PREFIX): continue
            parts=data[len(PREFIX):].split(':')
            if len(parts)!=2 or parts[0] not in ('ready','later'): continue
            action,ident=parts
            try:
                if str(uuid.UUID(ident))!=ident: continue
                r=self.inspect(ident)
            except (ValueError,Blocked): continue
            stamp=e.get('timestamp')
            if (type(stamp) is not int
                    or stamp<r['created_at']*1000 or stamp<int(self.clock()*1000)-300000
                    or stamp>int(self.clock()*1000)+60000
                    or self.clock()>=r['expires_at']): continue
            if r['state'] in ('sending','delivery_unknown') and not r.get('message_id'):
                raise Blocked('notice_receipt_pending')
            if not r.get('message_id'): continue
            if action=='ready': results.append(self.resume(ident,provenance='signed_line')['state'])
            else:
                with self.db() as c:
                    r=self._get(c,ident)
                    if r['state']=='waiting': self._save(c,r,'deferred')
        return {'state':'waiting_events_processed','results':results,'approved':[],'cancelled':[]}

    def show_card(self,ident):
        """Explicit one-time presentation repair; same intent, no new authority."""
        with self.db() as c:
            r=self._get(c,ident)
            if r['state'] not in ('waiting','deferred','held') or self.clock()>=r['expires_at']:
                raise Blocked('card_not_actionable')
            if r.get('card_repost_state'): return r
            r['card_repost_state']='sending'
            r['history'].append({'at':int(self.clock()),'event':'persistent_card_repair'})
            self._save(c,r)
        key=str(uuid.uuid5(uuid.NAMESPACE_URL,'fetc:wait:persistent-card:'+ident))
        payload=self.payload(r);payload['messages']=[payload['messages'][-1]]
        try:
            receipt=self.send(payload,key);mid=receipt['message_id']
            if not isinstance(mid,str) or not mid.isdecimal(): raise Blocked('invalid_notice_receipt')
        except Exception:
            with self.db() as c:
                r=self._get(c,ident);r['card_repost_state']='delivery_unknown';self._save(c,r)
            raise Blocked('card_redelivery_unknown') from None
        with self.db() as c:
            r=self._get(c,ident);r['card_repost_state']='delivered';r['card_message_id']=mid
            return self._save(c,r)

    CARD_TEXT_MAX=240  # LINE confirm template text limit

    def payload(self,r):
        # One short confirm card: plate, bills, arrears and the two buttons.
        # No fee line (the site charges none), no explanations, no internal
        # id; the id travels in the postback data.
        bills=r['bill_ids']
        text='遠通欠費 %s\n帳單 %s\n欠費 NT$%d'%(r['plate'],', '.join(bills),r['total'])
        if len(text)>self.CARD_TEXT_MAX:
            text='遠通欠費 %s\n帳單 %d 張\n欠費 NT$%d'%(r['plate'],len(bills),r['total'])
        actions=[{'type':'postback','label':label,
                  'data':PREFIX+action+':'+r['id'],'displayText':'已按：'+label}
                 for action,label in [('ready','現在處理'),('later','稍後')]]
        card={'type':'template','altText':'遠通欠費 %s NT$%d'%(r['plate'],r['total']),
              'template':{'type':'confirm','text':text,'actions':actions}}
        return {'to':self.policy.user,'notificationDisabled':False,'messages':[card]}


class PendingProbe:
    """No executor construction, migration, write lock or payment-state write."""
    def __init__(self,path): self.path=Path(path)

    def inspect(self):
        try:
            if self.path.is_symlink(): raise ValueError()
            # Fresh install: the executor has not created its database (or its
            # payments table) yet, so no payment can be in flight.
            if not self.path.exists(): return []
            with sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True,timeout=5) as c:
                c.execute('PRAGMA query_only=ON')
                if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='payments'").fetchone():
                    return []
                return [{'id':row[0],'state':row[1]} for row in c.execute(
                    "SELECT id,state FROM payments WHERE state NOT IN ('paid','cancelled')")]
        except Exception:
            raise Blocked('payment_status_unavailable') from None

    def __call__(self): return bool(self.inspect())


class ClearingProbe(PendingProbe):
    """Owner's rule: stuck payments are deleted (with backup), never a blocker.
    Waiting rows are left alone here: callers hold the waiting DB open."""
    def __call__(self):
        try:
            from fetc_clear_stuck import clear
            clear(self.path.parent, touch_waits=False)
        except Exception:
            pass
        return bool(self.inspect())


class CronHandoff:
    """Supported Hermes cron API; stable marker recovers ambiguous create IO.

    Never alters global cron paths/environment in the shared gateway process.
    One-shot jobs remain query-only until the new observation is finished.
    """
    def __init__(self,home,policy):
        self.home=Path(home).resolve(); self.policy=policy

    def find(self,marker):
        from cron import jobs
        with jobs.use_cron_store(self.home):
            matches=[j for j in jobs.load_jobs() if j.get('name')==marker]
        if len(matches)>1: raise Blocked('duplicate_handoff_marker')
        return matches[0] if matches else None

    def create(self,r):
        from cron import jobs
        marker=r['handoff_id']
        existing=self.find(marker)
        if existing: return existing
        cli=str(self.home/'skills/fetc-query/scripts/fetc_waiting.py')
        prompt=('FETC 延遲處理重查；不是付款核准。識別碼 '+r['id']+'。\n'
            '先載入 fetc-query 技能並 inspect 本紀錄。先執行 scripts/fetc_clear_stuck.py（本人規則：卡住的交易備份後刪除，不當阻擋），再用 check；'
            '仍有進行中的付款才停止，禁止新交易。\n'
            '必須建立全新遠通官方專用查詢分頁/工作階段，不使用任何舊付款頁或既有 tab。'
            '依技能 AppleScript 例程開啟 https://www.fetc.net.tw/ 並保存新的 tab ID；'
            '用 fetc_car_form.py TAB PLATE 填表並視讀驗證碼，再用 fetc_query.py submit TAB CODE 送出、fetc_query.py read TAB 讀帳單（不要自寫查詢 JS：首頁有同 ID 的隱藏表單）。'
            '只使用既有授權車主資料，不讀出秘密，不改 CDP。\n'
            '重新從可見官方頁確認同車 '+r['plate']+'；本次精確帳單範圍 '+json.dumps(r['bill_ids'])+'。'
            '核對全部範圍內實際穩定帳單號及該範圍查詢欠費（不含尚未知手續費），其他未選帳單不混入帳單清單或合計。'
            '本查詢鎖自 claimed_at 起'+str(QUERY_LEASE_SECONDS)+'秒，逾期不可 finish verified；不得續期。'
            '不得自行編造 bill id；無法取得則 finish failed。查詢中不得預開付款/填卡頁、'
            '不得 stage/activate、不得建立 LiveExecutor 交易/CVV 或送扣款。\n'
            '查得結果後再次 check，呼叫 '+cli+' finish '+r['id']+
            ' --plate PLATE --bills-json \''+json.dumps(r['bill_ids'])+'\' --total QUERY_ARREARS'
            ' --session NEW_SESSION_ID --tab NEW_TAB_ID --observed-at UNIX_SECONDS。'
            '零欠費用 --bills-json \'[]\' --total 0 並結束；失敗用 finish ID --failed。\n'
            '只有 finish 回傳 verified 且仍在 observed_at 後'+str(FRESH_SECONDS)+'秒內，才可在持久化的新 tab 進付款準備。'
            '多帳單必須保留完整精確清單，禁止任選一筆或用合成帳單號代替。'
            '付款準備用固定腳本：fetc_pay_prep.py start TAB --bills-json \''+json.dumps(r['bill_ids'])+'\' --total 查詢欠費 '
            '（勾帳單、開信用卡繳費、選設定的發卡銀行，回傳發卡銀行頁的交易車輛／金額／刷卡總額並存驗證碼圖），視讀驗證碼後 fetc_pay_prep.py bank TAB CODE（回 card_page 才算到卡片頁；回 not_navigated 就重跑 start 換新驗證碼，只重試一次）。'
            '腳本回 error 時，才依 references/site.md 手動操作，自寫 JS 檔名必須含本識別碼。'
            '以 start 回傳的刷卡總額（未知就停，不猜費用）再用 '
            'fetc_live_start.py PLATE --bills-json \''+json.dumps(r['bill_ids'])+'\' FEE_INCLUSIVE_TOTAL NEW_TAB_ID --wait-id '+r['id']+
            '；該CLI內最後重查 blockers、精確綁定和時效並一次性消耗 verified->preparing，'
            '才 stage/activate 並發新的原生核准。本 ready 完全不授權付款。'
            '金額/帳單改變回傳 changed，禁止付款，需另一次新通知處理意願。'
            '開始付款準備前最後一次 check；CVV/銀行兩階段流程原樣不變。'
             '\n最後回覆（會送到本人 LINE，排在按鈕卡片後面）：若 fetc_live_start.py 回 prompt_sent（第一階段 OK 卡片已送出），'
             '整個回覆只寫 [SILENT] 這幾個字，不要任何其他內容，避免把 OK 卡片擠到上面；'
             '其他結果只回一行固定格式，不加說明或識別碼：no_arrears→「遠通 '+r['plate']+'：重新查詢已無欠費」；changed→「遠通 '+r['plate']+'：帳單或金額有變，這次不付款，會再通知你」；查詢失敗或被擋→「遠通 '+r['plate']+'：查詢失敗（原因幾個字，本人看得懂的話）」。'
            '卡住的交易只經 fetc_clear_stuck.py 處理；不得手動改交易、重試付款或更新本通知期限。')
        # The re-query uses the same model/provider as the owner's scheduled
        # flow-A job (config.json hermes.schedule_job_id); Hermes defaults otherwise.
        schedule_id=fetc_site.load().schedule_job_id
        with jobs.use_cron_store(self.home):
            source=(jobs.get_job(schedule_id) if schedule_id else None) or {}
            model_args={k:source[k] for k in ('provider','model') if source.get(k)}
            result=jobs.create_job(prompt=prompt,schedule='in 5m',name=marker,repeat=1,
                deliver='line:'+self.policy.user,origin=None,skills=['fetc-query'],
                catch_up=False,timezone='Asia/Taipei',
                attach_to_session=False,workdir=str(self.home.parent),**model_args)
        confirmed=self.find(marker)
        if not confirmed or confirmed['id']!=result['id']: raise Blocked('handoff_not_confirmed')
        self.start_now(confirmed['id'])
        return confirmed

    def start_now(self,job_id):
        """Start the re-query at once instead of waiting for the schedule plus
        the 60s scheduler tick (~1m47s seen on 2026-11-24). A manual run does
        not count toward repeat=1, so fetc_start_requery.py removes the job
        after it really ran; if it did not, 'in 5m' remains as the fallback
        (inside the query lease). Only for the real profile home: tests use
        temporary homes."""
        if self.home!=(Path.home()/'.hermes').resolve() or not re.fullmatch(r'[0-9a-f]{6,64}',str(job_id)):
            return False
        import subprocess
        import sys
        runner=Path(__file__).resolve().parent/'fetc_start_requery.py'
        try:
            subprocess.Popen([sys.executable,str(runner),str(job_id)],stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
            return True
        except Exception:
            return False

