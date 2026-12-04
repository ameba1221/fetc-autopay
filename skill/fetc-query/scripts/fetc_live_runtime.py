"""Live (real money) orchestration for FETC, on top of the installed
PaymentExecutor LiveExecutor.

The executor stays the payment authority. This module only:
  * stages a bill that was observed on the official site,
  * activates it (the executor checks the controlled browser's checkout),
  * sends the executor's own approval prompt over LINE and registers it,
  * advances the payment and delivers the CVV page through LINE.

Nothing here decrypts the card, sends a card number, or presses the site's
final confirmation: the card is filled by native-security inside the
controlled browser, and the bank's approval evidence is read from the bank.
"""
import json
import os
import sqlite3
from contextlib import closing
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fetc_payment_bridge import Blocked, PRIVATE, load_executor_module  # noqa: E402
from fetc_live_worker import ChromeWorker, load_worker_module  # noqa: E402
from fetc_tabs import DONE as TAB_DONE_STATES, cleanup_quietly as close_unused_fetc_tabs  # noqa: E402
import fetc_site  # noqa: E402

# Owner settings (config.json): bank name / App / code, card last4, schedule id.
SITE = fetc_site.load()
CARD_TEXT = '%s ••••%s' % (SITE.bank['name'], (SITE.card or {}).get('last4', '????'))

# Only non-secret bill fields. No card/CVV/HTML reads. A missing separately
# identified base amount fails closed; native inspect alone exposes only total.
QUERY_BASE_JS = r"""
(() => {
  if (window !== top || location.origin !== 'https://www.fetc.net.tw' || location.pathname !== '/Member')
    return JSON.stringify({});
  const visible = n => n && n.getClientRects().length > 0 && getComputedStyle(n).visibility !== 'hidden';
  const forms = [...document.forms].filter(f => visible(f) && f.method === 'post' &&
    f.action === 'https://www.fetc.net.tw/UX0604Repay/UX060402RepayConfirm');
  if (forms.length !== 1) return JSON.stringify({});
  const f = forms[0];
  const hidden = name => {
    const ns = [...f.querySelectorAll('input[name="' + name + '"]')].filter(n => !n.disabled);
    return ns.length === 1 ? ns[0].value.trim() : '';
  };
  const money = s => /^(?:NT\$|新臺幣|新台幣)?\s*([1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+)\s*元?$/.test(s)
    ? Number(s.replace(/^(?:NT\$|新臺幣|新台幣)?\s*/, '').replace(/\s*元?$/, '').replaceAll(',', '')) : null;
  const labels = [...document.querySelectorAll('td,th,dt,label')].filter(n => visible(n) &&
    n.textContent.trim().replace(/[：:]$/, '') === '交易金額');
  const next = labels.length === 1 ? labels[0].nextElementSibling : null;
  const shown = visible(next) ? money(next.textContent.trim()) : null;
  // amount is base only when a distinct totalAmount exists. Never infer fees
  // or use a lone amount field (native uses that as fee-inclusive fallback).
  const field = hidden('totalAmount') ? money(hidden('amount')) : null;
  const refs = [...f.querySelectorAll('input[name="billNumber"],input[name="billNumberchk"],input[name^="billNumber["]')]
    .filter(n => !n.disabled && (/^billNumber(?:chk)?$/.test(n.name) || /^billNumber\[[0-9]+\]\.billNo$/.test(n.name)) &&
      (!['checkbox','radio'].includes(n.type) || n.checked));
  const bills = refs.map(n => n.value).sort();
  if (!bills.length || new Set(bills).size !== bills.length) return JSON.stringify({});
  return JSON.stringify({plate:hidden('cln'),...(bills.length === 1 ? {bill:bills[0]} : {bill_refs:bills}),
    arrears_twd:shown !== null && field !== null && shown !== field ? null : shown ?? field});
})()
"""


class NativePromptLedger:
    """Non-secret integration history survives executor clearing expired tokens."""
    def __init__(self,path):
        from fetc_payment_bridge import private_dir
        self.path=Path(path); private_dir(self.path.parent)
        if self.path.is_symlink(): raise Blocked('unsafe_prompt_history')
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute('CREATE TABLE IF NOT EXISTS prompts(payment_id TEXT,stage INTEGER,PRIMARY KEY(payment_id,stage))')
        os.chmod(self.path,0o600)

    def record(self,payment_id,stage):
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute('INSERT OR IGNORE INTO prompts VALUES(?,?)',(payment_id,stage))

    def seen(self,payment_id,stage):
        with closing(sqlite3.connect(self.path.as_uri()+'?mode=ro',uri=True)) as c:
            return c.execute('SELECT 1 FROM prompts WHERE payment_id=? AND stage=?',(payment_id,stage)).fetchone() is not None


class LiveRuntime:
    multi_bill_flow_version = 1

    def __init__(self, send, tab_id=None):
        self.send = send
        # Only the real runtime (gateway / CLI construction) may start the next
        # flow A run; objects built in tests via __new__ never do.
        self.continue_after_paid = True
        self.worker = ChromeWorker(tab_id=tab_id)
        self.last_error = None
        self.last_error_at = None
        module = load_executor_module()
        self.module = module
        self.policy = module.Policy(module.private_json(PRIVATE / 'policy.json'))
        self.executor = module.LiveExecutor(PRIVATE, self.policy, worker=self.worker)
        self.prompt_history = NativePromptLedger(PRIVATE / 'hermes-bridge/live-native-prompts.sqlite3')

    # -- staging ---------------------------------------------------------------
    def inspect_preparation(self):
        """Read base arrears + actual fee total from the persisted dedicated tab."""
        import re
        tab=self.worker.tab_id
        if not isinstance(tab,str) or not re.fullmatch(r'[0-9]{1,20}',tab):
            raise Blocked('fresh_tab_required')
        module=load_worker_module()
        native=module._run_native({'mode':'inspect','tab_id':tab})
        base=module._chrome_script(QUERY_BASE_JS,tab)
        if any(('bill' in value)==('bill_refs' in value) for value in (native,base)):
            raise Blocked('query_base_unavailable')
        from fetc_waiting_runtime import binding
        try:
            refs=binding(native.get('plate'),native.get('bill_refs',[native.get('bill')]),1)['bill_ids']
            base_refs=binding(base.get('plate'),base.get('bill_refs',[base.get('bill')]),1)['bill_ids']
        except Blocked:
            raise Blocked('query_base_unavailable') from None
        if (not native.get('ok') or base.get('plate')!=native.get('plate')
                or len(refs)>1 and native.get('bank')!=SITE.bank['code']
                or base_refs!=refs or type(base.get('arrears_twd')) is not int
                or type(native.get('total')) is not int
                or not 1<=base['arrears_twd']<=native['total']<=100000):
            raise Blocked('query_base_unavailable')
        return {'plate':native['plate'],**({'bill_ref':refs[0]} if len(refs)==1 else {'bill_refs':refs}),
            'arrears_twd':base['arrears_twd'],'amount_twd':native['total']}

    def stage(self, plate, bill_ref, amount_twd):
        """Record a bill that was observed on the site. Creates no transaction."""
        staged = self.module.stage_bill(PRIVATE, self.policy, {
            'origin': 'https://www.fetc.net.tw',
            'merchant': 'fetc',
            'plate': plate,
            **self.module.bill_scope(bill_ref),
            'currency': 'TWD',
            'amount_twd': amount_twd,
        })
        return staged

    def activate(self, payment_id, bill_ref):
        """Create the live payment and verify the controlled browser's checkout."""
        return self.executor.activate(payment_id, bill_ref)

    def checkout(self, payment_id):
        """What the controlled browser currently has on screen."""
        return self.worker.checkout(payment_id)

    # -- approval --------------------------------------------------------------
    def send_prompt(self, payment_id):
        """Send the executor's own stage prompt and register the message id."""
        prompt = self.executor.prompt(payment_id)
        if getattr(self, 'prompt_history', None) is not None:
            self.prompt_history.record(payment_id, prompt['stage'])
        if prompt.get('sent'):
            return {'state': 'prompt_already_sent', 'stage': prompt['stage']}
        payload = prompt['push']
        payload['notificationDisabled'] = False
        # LINE quick replies vanish when any later message arrives (the cron
        # result does exactly that). Carry the executor's own postback data
        # unchanged in ONE persistent buttons card whose text is the
        # executor's prompt text (a text message plus a separate OK card was
        # noisy; quote-reply OK is therefore no longer offered).
        first = payload['messages'][0]
        quick = first.pop('quickReply', None)
        if quick:
            items = quick['items']
            if len(items) != 1 or items[0]['action'].get('type') != 'postback':
                raise Blocked('unexpected_prompt_actions')
            action = items[0]['action']
            text = first.get('text')
            if not isinstance(text, str) or not text or len(text) > 160:
                raise Blocked('prompt_text_unusable')
            label = '已在 App 核准' if prompt['stage'] == 2 else '確認付款'
            payload['messages'] = [{'type': 'template', 'altText': text.split('\n')[0],
                'template': {'type': 'buttons', 'text': text,
                    'actions': [{'type': 'postback', 'label': label, 'data': action['data'],
                                 # Shown in chat as the user's own message the
                                 # moment the button is tapped (not a webhook
                                 # message event), so the tap is visible.
                                 'displayText': '已按：' + label}]}}]
        receipt = self.send(payload, prompt['retry_key'])
        self.executor.mark_sent(payment_id, prompt['retry_key'],
                                 receipt['message_id'], self.executor.clock())
        return {'state': 'prompt_sent', 'stage': prompt['stage'],
                'message_id': receipt['message_id'], 'expires_at': prompt['expires_at']}

    def report_paid(self, payment_id):
        """LINE result notice after the executor recorded the site's receipt.
        Sent once: the retry key is fixed per payment and LINE de-duplicates."""
        with self.executor.db() as connection:
            row = connection.execute(
                "SELECT p.*, b.plate, b.bill_ref, b.receipt FROM payments p "
                "JOIN live_bindings b ON b.id=p.id WHERE p.id=?", (payment_id,)).fetchone()
            bound=self.executor.binding(connection,row) if row is not None else None
        if row is None or row['state'] != 'paid' or not row['receipt']:
            return None
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, 'fetc:live-paid:' + payment_id))
        bills = bound.get('bill_refs', [bound.get('bill_ref')])
        bill_line = '帳單 ' + ', '.join(bills)
        if len(bill_line) > 120:
            bill_line = '帳單 %d 張' % len(bills)
        text = ('遠通付款完成 %s\n%s\nNT$%d（%s）'
                % (row['plate'], bill_line, row['amount_twd'], CARD_TEXT))
        receipt = self.send({'to': self.policy.user, 'notificationDisabled': False,
                             'messages': [{'type': 'text', 'text': text}]}, key)
        if getattr(self, 'continue_after_paid', False):
            self.continue_with_next_vehicle()
        return receipt

    SCHEDULE_JOB_ID = SITE.schedule_job_id

    def continue_with_next_vehicle(self):
        """After a car is paid, run flow A again right away instead of waiting for
        the next scheduled day: the paid car now queries 0 and flow A moves on
        to the next vehicle. Best effort; never affects the paid result."""
        import shutil
        import subprocess
        if not self.SCHEDULE_JOB_ID:
            return False
        launcher = shutil.which('hermes') or str(Path.home() / '.local/bin/hermes')
        try:
            subprocess.Popen([str(launcher), 'cron', 'run', self.SCHEDULE_JOB_ID],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            return True
        except Exception:
            return False

    FAILURE_LEDGER = PRIVATE / 'hermes-bridge/failure-notices.json'
    FAILURE_WINDOW_MS = 6 * 3600 * 1000

    def report_failures(self):
        """Tell the owner on LINE, once, that a payment stopped (needs_review),
        instead of leaving the phone silent. Marked before sending so a failing
        push never turns into a message every tick."""
        now = self.executor.clock()
        with self.executor.db() as connection:
            rows = connection.execute(
                "SELECT p.id, p.amount_twd, b.plate FROM payments p JOIN live_bindings b ON b.id=p.id "
                "WHERE p.state='needs_review' AND p.updated_at>=?", (now - self.FAILURE_WINDOW_MS,)).fetchall()
        if not rows:
            return []
        ledger = self.FAILURE_LEDGER
        try:
            done = set(json.loads(ledger.read_text()))
        except (OSError, ValueError):
            done = set()
        new = [row for row in rows if row['id'] not in done]
        if not new:
            return []
        ledger.parent.mkdir(parents=True, exist_ok=True)
        tmp = ledger.with_suffix('.tmp')
        tmp.write_text(json.dumps(sorted(done | {row['id'] for row in new})))
        os.replace(tmp, ledger)
        try:
            state = json.loads((PRIVATE / 'live-worker-state.json').read_text())
        except (OSError, ValueError):
            state = {}
        sent = []
        for row in new:
            record = state.get(row['id']) if isinstance(state, dict) else None
            record = record if isinstance(record, dict) else {}
            submitted = any(k in record for k in ('submitted_at', 'final_submit_evidence', 'provider_ref'))
            detail = ('已送出刷卡，但沒拿到結果，請到' + SITE.bank['name'] + ' App 確認是否扣款。'
                      if submitted else '這筆沒有扣款。')
            text = ('遠通付款未完成 %s NT$%d\n%s\n下次查詢會再通知你。'
                    % (row['plate'], row['amount_twd'], detail))
            key = str(uuid.uuid5(uuid.NAMESPACE_URL, 'fetc:live-failed:' + row['id']))
            try:
                self.send({'to': self.policy.user, 'notificationDisabled': False,
                           'messages': [{'type': 'text', 'text': text}]}, key)
                sent.append(row['id'])
            except Exception:
                pass
        return sent

    def status(self, payment_id):
        status = self.executor.status(payment_id)
        return {'mode': status.get('mode'), 'state': status.get('state'),
                'amount_twd': status.get('amount_twd'), 'id': status.get('id')}

    def advance(self, payment_id, send_cvv=True):
        """Advance the payment and, when the CVV step is reached, send the
        secure input page to LINE. The CVV never passes through the model."""
        status = self.executor.advance(payment_id)
        if status.get('state') == 'approved_first' and self.policy.require_cvv and send_cvv:
            # The retry key is derived from the payment id, not from the CVV
            # request, so it can be validated BEFORE the request is created.
            # Creating the request moves the payment to awaiting_cvv and the
            # request id is stored only as a hash, so a delivery failure after
            # that point cannot be recovered.
            key = str(uuid.uuid5(uuid.NAMESPACE_URL, 'fetc:live-cvv:' + payment_id))
            try:
                uuid.UUID(key)
            except ValueError:
                self.executor.freeze(payment_id)
                raise Blocked('invalid_retry_key')
            link = self.executor.cvv_link(payment_id)
            payload = {'to': self.policy.user, 'notificationDisabled': False,
                       'messages': [{'type': 'text',
                                     'text': '請在 5 分鐘內點擊下方連結，輸入信用卡背面的 3 碼安全碼（CVV）\n'
                                             + link['url']}]}
            try:
                self.send(payload, key)
            except Exception:
                # A delivery failure must not leave the payment silently
                # waiting for a link that never arrived.
                self.executor.freeze(payment_id)
                raise
            finally:
                del link, payload
        return self.executor.status(payment_id)

    # -- gateway interface (used through CombinedRuntime) ----------------------
    def pending_ids(self):
        with self.executor.db() as connection:
            return [row['id'] for row in connection.execute(
                "SELECT id FROM payments WHERE state NOT IN ('paid','cancelled','needs_review')")]

    def tick(self):
        """Advance the live payment as far as the current evidence allows."""
        try:
            self.report_failures()
        except Exception:
            pass
        result = {'state': 'idle'}
        finished = False
        for payment_id in self.pending_ids():
            try:
                status = self.executor.status(payment_id)
            except Exception:
                continue
            state = status.get('state')
            try:
                if state in ('awaiting_first', 'awaiting_final'):
                    row = next((r for r in self._pending() if r['id'] == payment_id), None)
                    deadline = row['deadline'] if row else None
                    if deadline is not None and self.executor.clock() > deadline:
                        self.last_error = 'approval_expired_requires_fresh_query'
                        self.last_error_at = self.executor.clock()
                        result = {'state': self.last_error, 'id': payment_id}
                    elif state == 'awaiting_final' and row and deadline is None and not row['sent_id']:
                        history = getattr(self, 'prompt_history', None)
                        if history is not None and history.seen(payment_id, 2):
                            self.last_error = 'approval_expired_requires_fresh_query'
                            self.last_error_at = self.executor.clock()
                            result = {'state': self.last_error, 'id': payment_id}
                        else:
                            # A genuinely NEW bank stage receives its native
                            # prompt once, never after a cleared expired token.
                            result = self.send_prompt(payment_id)
                    else:
                        # Stage 1 is sent explicitly by the fresh-query caller.
                        # In particular CVV expiry must not restart stage 1.
                        result = {'state': 'awaiting_human_or_fresh_query', 'id': payment_id}
                elif state == 'approved_first':
                    result = self.advance(payment_id, send_cvv=True)
                elif state == 'awaiting_cvv':
                    # The CVV window expired without a completed CVV, or the
                    # link was never delivered. The executor moves the payment
                    # back to awaiting_first so a new approval can be asked.
                    result = self.executor.advance(payment_id)
                elif state in ('awaiting_bank', 'approved_final'):
                    if state == 'approved_final' and getattr(self, 'prompt_history', None) is not None:
                        self.prompt_history.record(payment_id, 2)
                    result = self.executor.advance(payment_id)
                    if result.get('state') == 'paid':
                        self.report_paid(payment_id)
                if isinstance(result, dict) and result.get('state') in TAB_DONE_STATES:
                    finished = True
            except Exception as error:
                # Never swallow this silently: a failed delivery used to look
                # like a payment that was simply waiting.
                self.last_error = '%s: %s' % (type(error).__name__, str(error))[:120]
                self.last_error_at = self.executor.clock()
                continue
        if finished:
            close_unused_fetc_tabs()
        return result

    def _pending(self):
        with self.executor.db() as connection:
            return connection.execute(
                "SELECT id, state, sent_id, deadline FROM payments "
                "WHERE state IN ('awaiting_first','awaiting_final')").fetchall()

    def is_armed(self):
        """True while a live payment is waiting for a LINE approval."""
        return any(row['sent_id'] for row in self._pending())

    def approval_target(self):
        """(pending, recorded prompt message id) for the live payment."""
        for row in self._pending():
            if row['sent_id']:
                return True, row['sent_id']
        return False, None

    def recorded_prompt_ids(self, message_ids):
        with self.executor.db() as connection:
            known = set()
            for message_id in message_ids:
                if connection.execute('SELECT 1 FROM line_prompts WHERE message_id=?',
                                      (message_id,)).fetchone():
                    known.add(message_id)
            return known

    def receive(self, raw, signature, verify):
        """Handle a verified LINE envelope for a live payment.

        Approval comes from the executor's own matcher (stage token inside the
        button's postback data). Cancellation is handled here because the
        executor has no cancel-postback path; it is verified with the same
        scoped verifier and only for the current pending payment.
        """
        if not verify(raw, signature):
            raise Blocked('invalid_line_signature')
        result = self.executor.webhook(raw, signature, verify)
        cancelled = []
        envelope = json.loads(raw.decode('utf-8'))
        if envelope.get('destination') != self.policy.bot:
            raise Blocked('unexpected_line_destination')
        for event in envelope.get('events', []):
            if (not isinstance(event, dict) or event.get('type') != 'postback'
                    or event.get('mode') != 'active'
                    or event.get('source') != {'type': 'user', 'userId': self.policy.user}):
                continue
            postback = event.get('postback')
            if not isinstance(postback, dict):
                continue
            data = postback.get('data') or ''
            if not data.startswith('fetc:cancel:1:'):
                continue
            token = data.split('fetc:cancel:1:', 1)[1]
            with self.executor.db() as connection:
                row = connection.execute(
                    "SELECT id, token, deadline FROM payments "
                    "WHERE state='awaiting_first' AND sent_id IS NOT NULL").fetchone()
            if row is None or row['token'] != token:
                continue
            self.executor.cancel(row['id'])
            cancelled.append(row['id'])
        if cancelled:
            close_unused_fetc_tabs()
        return {'approved': result['approved'], 'cancelled': cancelled}


class CombinedRuntime:
    """One interface over the live payment runtime and the waiting flow
    (［現在處理］ notices), for the gateway middleware. A LINE postback is
    routed to the runtime that owns it, decided by the raw envelope's prefix.
    """

    def __init__(self, live, send, policy, waiting=None):
        self.live = live
        self.waiting = waiting
        self.policy = policy  # the gateway middleware reads runtime.policy
        self._send = send

    def is_armed(self):
        if self.waiting is not None and self.waiting.is_armed():
            return True
        try:
            return self.live is not None and bool(self.live.is_armed())
        except Exception:
            return False

    def approval_target(self):
        if self.live is None:
            return False, None
        try:
            return self.live.approval_target()
        except Exception:
            return False, None

    def recorded_prompt_ids(self, message_ids):
        known = set()
        if self.waiting is not None:
            known |= self.waiting.recorded_prompt_ids(message_ids)
        # A failed history lookup is NOT evidence of an ordinary quote. Let
        # middleware reserve the unclassified candidate and request redelivery.
        if self.live is not None:
            known |= set(self.live.recorded_prompt_ids(message_ids))
        return known

    def receive(self, raw, signature, verify):
        if not verify(raw, signature):
            raise Blocked('invalid_line_signature')
        envelope = json.loads(raw)
        prefixes = []
        for event in envelope.get('events', []):
            if isinstance(event, dict) and event.get('type') == 'postback':
                data = event.get('postback', {}).get('data')
                if isinstance(data, str): prefixes.append(data)
        results = []
        # Give each owner the ORIGINAL signed bytes, never a rewritten batch.
        if self.waiting is not None and any(p.startswith('fetc:wait:v1:') for p in prefixes):
            results.append(self.waiting.receive(raw, signature, verify))
        if self.live is not None and (any(p.startswith(('pe:live:v1:', 'fetc:cancel:')) for p in prefixes)
                or not prefixes):
            results.append(self.live.receive(raw, signature, verify))
        return {'state': 'events_processed', 'results': results}

    def tick(self):
        """Waiting recovery never sends or starts work; live requires evidence."""
        if self.waiting is not None:
            self.waiting.tick()
        if self.live is None:
            return {'state': 'live_unavailable'}
        try:
            result = self.live.tick()
        except Exception:
            return {'state': 'blocked'}
        return result if isinstance(result, dict) and 'state' in result else {'state': 'ok'}

    def send(self, payload, retry_key):
        return self._send(payload, retry_key)


if __name__ == '__main__':
    print(json.dumps({'error': 'use the CLI entry points, not direct import'},
                     ensure_ascii=False))
