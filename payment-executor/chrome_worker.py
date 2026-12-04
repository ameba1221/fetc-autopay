"""Controlled Chrome worker for the live PaymentExecutor path.

LiveExecutor calls a worker with five operations:

    checkout(payment_id)            -> binding dict, must equal the executor's
                                       own binding exactly or the payment is
                                       refused (checkout_binding_mismatch).
    start_once(binding, cvv)         -> provider_ref: the site's own transaction
                                       id, after exactly one card submit.
    bank_approval(expected)          -> proof with result 'app_approved' and the
                                       bank's own reference, or None while the
                                       bank app has not approved yet.
    resume_existing_challenge(exp.)  -> resume the bank's verification page.
    reconcile_read_only(expected)     -> proof with result 'paid', the receipt
                                       and remaining_twd == 0.

Two inferences are NOT live-proven (see FIX_REVIEW.md, change round):
  * final confirm click is allowed by a RULE (form#confirmform, POST, action
    under /UX0604Repay/, card-page and result paths excluded), not an exact URL;
  * the receipt is derived from observed 欠費已繳紀錄 rows, not a site serial.
provider_ref / bank_ref still must be explicit page values; none is invented.

The card itself is never handled here: the PAN stays inside native-security,
which fills the page only after the executor has claimed the live payment.

Site flow (re-read on every run, never assumed):
    信用卡繳費 2 (card form) --確定--> 交易確認 --確定--> bank challenge
    --bank App 核准--> 交易結果
Every step is verified against the site's visible binding (車牌 / 交易金額 /
刷卡總額 / 卡號遮罩) before the next click. A step that cannot be verified
stops the payment instead of guessing.
"""
import base64
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import stat
import time
from pathlib import Path
from urllib.parse import urlsplit

def _load_scope_helpers():
    # Gateway loads this worker via spec, without app/ on sys.path. Load only
    # the adjacent trusted executor definitions, never construct a live store.
    path=Path(__file__).resolve().with_name('executor.py')
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode & 0o022:
        raise RuntimeError('untrusted_executor_code')
    spec=importlib.util.spec_from_file_location('chrome_scope_executor',path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_scope_helpers=_load_scope_helpers()
canonical_bill_refs=_scope_helpers.canonical_bill_refs
bill_scope=_scope_helpers.bill_scope
scope_refs=_scope_helpers.scope_refs
# Owner settings (config.json, see site_config.py). Unconfigured card -> None,
# and checkout/start_once refuse before touching the page.
SITE=_scope_helpers.SITE

PRIVATE = Path.home() / 'Library/Application Support/PaymentExecutor'
NATIVE = PRIVATE / 'native-security'
FETC_ORIGIN = 'https://www.fetc.net.tw'
CARD_ID = (SITE.card or {}).get('card_id')
LAST4 = (SITE.card or {}).get('last4')
BANK_CODE = SITE.bank['code']
STEP_TIMEOUT = 40
SUBMIT_TIMEOUT = 240  # final submit -> bank App approval -> result page
BANK_ORIGIN = SITE.bank['issuer_origin']
RESULT_PATH = '/UX0604Repay/UX060403RepayResult'
# The result may also be rendered into /Member by the site's AJAX content swap.
RESULT_PATHS = (RESULT_PATH, '/Member')
# Final confirm submit: NO exact endpoint is known. The user-approved rule is an
# INFERENCE from the observed form id (form#confirmform) and the observed
# /UX0604Repay/ namespace; it is not live-proven as the official endpoint.
# The card-page action and the result path are excluded so the confirm form
# cannot be the card form and a result/redirect path is never a submit target.
CARD_ACTION_PATH = '/UX0604Repay/UX060402RepayConfirm'
FINAL_FORM_ID = 'confirmform'
FINAL_ACTION_PREFIX = '/UX0604Repay/'
FINAL_ACTION_EXCLUDED = (CARD_ACTION_PATH, RESULT_PATH)
FINAL_RULE_LABEL = 'inferred_from_form_id_and_namespace_not_live_proven'
STATE_PATH = PRIVATE / 'live-worker-state.json'
REFERENCE_PATTERN = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')


class WorkerError(Exception):
    pass


# Local correlation ids used when the page shows no official reference. They
# only tie later steps to this attempt; they are never reported as a site or
# bank serial. Paid still needs result page + unpaid list + paid history.
LOCAL_REF_PREFIXES = ('attempt:', 'challenge:', 'result:')


def is_local_reference(value):
    return isinstance(value, str) and value.startswith(LOCAL_REF_PREFIXES)


def reference_or_local(shown, kind, payment_id):
    if isinstance(shown, str) and REFERENCE_PATTERN.fullmatch(shown):
        return shown
    local = '%s:%s' % (kind, payment_id)
    if not REFERENCE_PATTERN.fullmatch(local):
        raise WorkerError('invalid_payment_id')
    return local


class FinalSubmitRejected(WorkerError):
    """The page-side rule refused the final click; carries non-secret evidence."""

    def __init__(self, reason, evidence=None):
        super().__init__(reason)
        self.evidence = evidence


def _run_native(payload):
    proc = subprocess.run([str(NATIVE), 'chrome-fill'], input=json.dumps(payload).encode(),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=90)
    if proc.returncode != 0:
        raise WorkerError('native_security_refused')
    return json.loads(proc.stdout.decode('utf-8').strip())


def _chrome_script(javascript, tab_id):
    """Run JavaScript in exactly one Chrome tab.

    tab_id is mandatory: without it the script would be evaluated in every open
    tab, which would read private pages.
    """
    if not tab_id:
        raise WorkerError('tab_id_required')
    encoded = base64.b64encode(javascript.encode('utf-8')).decode('ascii')
    script = (
        'tell application "Google Chrome"\n'
        '  set jsCode to "eval(decodeURIComponent(escape(atob(\'%s\'))))"\n'
        '  set res to ""\n'
        '  repeat with w in windows\n'
        '    repeat with t in tabs of w\n'
        '      if (id of t as text) is "%s" then set res to (execute t javascript jsCode)\n'
        '    end repeat\n'
        '  end repeat\n'
        '  if res is "" then return "{\\"error\\":\\"tab_not_found\\"}"\n'
        '  return res\n'
        'end tell\n' % (encoded, tab_id))
    proc = subprocess.run(['/usr/bin/osascript'], input=script.encode('utf-8'),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
    if proc.returncode != 0:
        raise WorkerError('chrome_script_failed')
    text = proc.stdout.decode('utf-8').strip()
    try:
        return json.loads(text)
    except ValueError:
        raise WorkerError('chrome_script_bad_result')


def list_tabs():
    """id / url / title for every open tab. Read-only, used to find the bank's
    verification tab without touching any other page."""
    script = ('tell application "Google Chrome"\n'
              '  set out to ""\n'
              '  repeat with w in windows\n'
              '    repeat with t in tabs of w\n'
              '      set out to out & (id of t as text) & "|" & (URL of t as text) & "|" & (title of t) & linefeed\n'
              '    end repeat\n'
              '  end repeat\n'
              '  return out\n'
              'end tell\n')
    proc = subprocess.run(['/usr/bin/osascript'], input=script.encode('utf-8'),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    if proc.returncode != 0:
        raise WorkerError('chrome_not_reachable')
    tabs = []
    for line in proc.stdout.decode('utf-8').splitlines():
        parts = line.split('|')
        if len(parts) == 3:
            tabs.append({'id': parts[0].strip(), 'url': parts[1].strip(), 'title': parts[2].strip()})
    return tabs


def find_fetc_tab():
    """Return the id of the one Chrome tab on the FETC member page."""
    tabs = list_tabs()
    hits = [tab for tab in tabs if urlsplit(tab['url']).scheme == 'https'
            and urlsplit(tab['url']).netloc == 'www.fetc.net.tw']
    # The payment flow lives on the member page; a second FETC tab (the login
    # page) must not be mistaken for it, and never be operated on.
    member = [tab for tab in hits if urlsplit(tab['url']).path == '/Member']
    if len(member) != 1:
        raise WorkerError('fetc_tab_not_unique')
    return member[0]['id']


PAGE_PROBE = """
(function () {
    const visible = node => node && node.getClientRects().length > 0 &&
        getComputedStyle(node).visibility === 'visible';
    const text = document.body ? document.body.innerText : '';
    const cardForm = [...document.forms].filter(form => visible(form) &&
        form.method === 'post' &&
        form.action === 'https://www.fetc.net.tw/UX0604Repay/UX060402RepayConfirm').length === 1;
    const ref = (text.match(/(交易序號|授權碼|交易編號|訂單編號)[\\s：:]*([A-Za-z0-9][A-Za-z0-9-]{3,})/) || [null, '', '']);
    const auth = (text.match(/授權碼[\\s：:]*([A-Za-z0-9]{4,})/) || [null, ''])[1];
    const masked = (text.match(/\\d{4}[-\\s]?[0-9*xX]{2}[*xX]{2}[-\\s]?[*xX]{4}[-\\s]?\\d{4}/) || [''])[0];
    let state = 'unknown';
    if (cardForm) state = 'card_form';
    else if (/交易成功|繳費成功|付款成功|繳費完成/.test(text)) state = 'paid';
    else if (/交易失敗|繳費失敗|付款失敗|交易拒絕|授權失敗/.test(text)) state = 'failed';
    else if (/交易確認/.test(text) && /交易金額/.test(text) && /刷卡總額/.test(text)) state = 'confirm';
    else if (/3-D Secure|3D Secure|驗證交易|銀行 ?App|等待|請在.*App|__BANK_NAME__/i.test(text)) state = 'awaiting_bank';
    return JSON.stringify({
        url: location.href,
        origin: location.origin,
        state: state,
        sequence: ref[2] || '',
        authcode: auth || '',
        masked: masked,
        excerpt: text.slice(0, 400)
    });
})()
""".replace('__BANK_NAME__', re.escape(SITE.bank['name']).replace('/', '\\/'))

# The confirmation page: read the site's own visible binding and any
# transaction identifier. Nothing is clicked here.
SUBMIT_SCOPE_PROBE = r"""
(() => {
    const visible = n => n && n.getClientRects().length > 0 && getComputedStyle(n).visibility === 'visible';
    if (window !== top || location.origin !== 'https://www.fetc.net.tw') return {};
    const selected = f => [...f.querySelectorAll('input')].filter(n => !n.disabled &&
        (/^billNumber(?:chk)?$/.test(n.name) || /^billNumber\[[0-9]+\]\.billNo$/.test(n.name)) &&
        (!['checkbox','radio'].includes(n.type) || n.checked));
    const forms = [...document.forms].filter(f => visible(f) && f.method === 'post' &&
        new URL(f.action).origin === 'https://www.fetc.net.tw' && selected(f).length);
    if (forms.length !== 1) return {};
    const f=forms[0], refs=selected(f).map(n=>n.value).sort();
    if (new Set(refs).size !== refs.length || refs.some(v=>!(/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/).test(v))) return {};
    const field=name=>{
        const ns=[...f.querySelectorAll('input')].filter(n=>n.name===name && !n.disabled);
        return ns.length===1 ? ns[0].value : '';
    };
    const shown=label=>{
        const ns=[...document.querySelectorAll('td,th,dt,label,div,span')].filter(n=>visible(n) && n.textContent.trim().replace(/[：:]$/,'')===label);
        if(ns.length>1)return '!ambiguous!';
        return ns.length===1 && visible(ns[0].nextElementSibling) ? ns[0].nextElementSibling.textContent.trim() : '';
    };
    const plate=shown('交易車輛'),total=shown('刷卡總額');
    const money=/^(?:NT\$|新臺幣|新台幣)?\s*([0-9][0-9,]*)\s*元?$/.exec(total);
    if(plate && plate!==field('cln') || total && (!money || Number(money[1].replaceAll(',',''))!==Number(field('totalAmount') || field('amount'))))return {};
    return {form_index:[...document.forms].indexOf(f),bill_refs:refs,form_action:f.action,hidden_plate:field('cln'),hidden_total:Number(field('totalAmount') || field('amount')),
            bank:field('creditCardBank')};
})()
"""

CONFIRM_PROBE = """
(function () {
    const visible = node => node && node.getClientRects().length > 0 &&
        getComputedStyle(node).visibility === 'visible';
    const text = document.body ? document.body.innerText : '';
    const valueFor = label => {
        const labels = [...document.querySelectorAll('td,th,dt,label,div,span')].filter(node =>
            visible(node) && node.textContent.trim().replace(/[：:]$/, '') === label);
        for (const node of labels) {
            const value = node.nextElementSibling ||
                (node.parentElement && node.parentElement.nextElementSibling);
            if (visible(value)) {
                const trimmed = (value.textContent || '').trim();
                if (trimmed) return trimmed;
            }
        }
        return '';
    };
    const number = value => {
        const match = /([0-9][0-9,]*)/.exec(value || '');
        return match ? Number(match[1].replace(/,/g, '')) : 0;
    };
    const vehicle = valueFor('交易車輛') || valueFor('車牌') || valueFor('車號');
    const amount = number(valueFor('交易金額'));
    const total = number(valueFor('刷卡總額')) || number(valueFor('應繳金額'));
    const masked = (text.match(/\\d{4}[-\\s]?[0-9*xX]{2}[*xX]{2}[-\\s]?[*xX]{4}[-\\s]?\\d{4}/) || [''])[0];
    const ref = (text.match(/(交易序號|授權碼|交易編號|訂單編號)[\\s：:]*([A-Za-z0-9][A-Za-z0-9-]{3,})/) || [null, '', '']);
    const confirmButtons = [...document.querySelectorAll('a,button,input[type=submit]')]
        .filter(node => visible(node) && (node.innerText || node.value || '').trim() === '確定')
        .map(node => ({ id: node.id || '', tag: node.tagName }));
    return JSON.stringify({
        url: location.href,
        vehicle: vehicle,
        amount: amount,
        total: total,
        masked: masked,
        sequence: ref[2] || '',
        confirmButtons: confirmButtons,
        ...SCOPE_PROBE,
        excerpt: text.slice(0, 500)
    });
})()
"""

CONFIRM_PROBE = CONFIRM_PROBE.replace('SCOPE_PROBE', SUBMIT_SCOPE_PROBE)

# Click the page's own 確定 button. One click, one page.
CLICK_CONFIRM = """
(function () {
    const visible = node => node && node.getClientRects().length > 0 &&
        getComputedStyle(node).visibility === 'visible';
    const buttons = [...document.querySelectorAll('a,button,input[type=submit]')]
        .filter(node => visible(node) && (node.innerText || node.value || '').trim() === '確定');
    if (buttons.length !== 1) return JSON.stringify({ clicked: false, count: buttons.length });
    buttons[0].click();
    return JSON.stringify({ clicked: true });
})()
"""

# Read a page's text and identifiers. Used for the bank's own page.
TEXT_PROBE = """
(function () {
    const text = document.body ? document.body.innerText : '';
    const ref = (text.match(/(交易序號|授權碼|交易編號|訂單編號)[\\s：:]*([A-Za-z0-9][A-Za-z0-9-]{3,})/) || [null, '', '']);
    const auth = (text.match(/授權碼[\\s：:]*([A-Za-z0-9]{4,})/) || [null, ''])[1];
    const masked = (text.match(/\\d{4}[-\\s]?[0-9*xX]{2}[*xX]{2}[-\\s]?[*xX]{4}[-\\s]?\\d{4}/) || [''])[0];
    return JSON.stringify({
        url: location.href,
        title: document.title,
        text: text.slice(0, 1500),
        sequence: ref[2] || '',
        authcode: auth || '',
        masked: masked
    });
})()
"""



# The bank's (NCCC / Taishin) 3-D Secure page in the same tab. Read-only.
BANK_PROBE = """
(function () {
    const visible = node => node && node.getClientRects().length > 0 &&
        getComputedStyle(node).visibility === 'visible';
    const text = document.body ? document.body.innerText : '';
    const pick = re => ((text.match(re) || [null, ''])[1] || '').trim();
    const label = radio => ((radio.labels && radio.labels[0] && radio.labels[0].innerText) ||
        (radio.parentElement && radio.parentElement.innerText) || '').trim();
    const buttons = [...document.querySelectorAll('a,button,input[type=submit],input[type=button]')]
        .filter(visible).map(node => (node.innerText || node.value || '').trim()).filter(Boolean);
    const ids = {};
    document.querySelectorAll('input[type="hidden"]').forEach(node => {
        const name = node.name || node.id || '';
        const value = (node.value || '').trim();
        if (/trans.?id/i.test(name) &&
            /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/.test(value))
            ids[name] = value.toLowerCase();
    });
    return JSON.stringify({
        url: location.href,
        origin: location.origin,
        merchant: pick(/特約商店[：:]\\s*([^\\n]+)/),
        amount: pick(/交易金額[：:]\\s*([0-9,]+(?:\\.[0-9]+)?)\\s*TWD/),
        card: pick(/信用卡號[：:]\\s*([*0-9]+)/),
        txtime: pick(/交易日期[：:]\\s*([0-9\\/: ]+)/),
        sequence: pick(/(?:交易序號|交易編號|訂單編號)[：:]\\s*([A-Za-z0-9][A-Za-z0-9_.:-]{0,127})/),
        authcode: pick(/授權碼[：:]\\s*([A-Za-z0-9][A-Za-z0-9_.:-]{0,127})/),
        radios: [...document.querySelectorAll('input[type=radio]')].filter(visible).map(label),
        buttons: buttons,
        ids: ids,
        excerpt: text.slice(0, 600)
    });
})()
"""

# Select the bank App push method. Choosing a method only asks the bank to
# send the push; it approves nothing.
SELECT_APP_PUSH = """
(function () {
    const visible = node => node && node.getClientRects().length > 0 &&
        getComputedStyle(node).visibility === 'visible';
    const label = radio => ((radio.labels && radio.labels[0] && radio.labels[0].innerText) ||
        (radio.parentElement && radio.parentElement.innerText) || '');
    const radios = [...document.querySelectorAll('input[type=radio]')].filter(visible)
        .filter(radio => new RegExp(__PUSH_PATTERN__).test(label(radio)));
    if (radios.length !== 1) return JSON.stringify({ clicked: false, reason: 'radio' });
    radios[0].click();
    const ok = [...document.querySelectorAll('a,button,input[type=submit],input[type=button]')]
        .filter(node => visible(node) && (node.innerText || node.value || '').trim() === '確定');
    if (ok.length !== 1) return JSON.stringify({ clicked: false, reason: 'confirm' });
    ok[0].click();
    return JSON.stringify({ clicked: true });
})()
""".replace('__PUSH_PATTERN__', json.dumps(SITE.bank['push_method_pattern']))

# Press the bank page's own 驗證完成 (asks the bank to check the App approval).
CLICK_BANK_DONE = """
(function () {
    const visible = node => node && node.getClientRects().length > 0 &&
        getComputedStyle(node).visibility === 'visible';
    const done = [...document.querySelectorAll('a,button,input[type=submit],input[type=button]')]
        .filter(node => visible(node) && (node.innerText || node.value || '').trim() === '驗證完成');
    if (done.length !== 1) return JSON.stringify({ clicked: false, count: done.length });
    done[0].click();
    return JSON.stringify({ clicked: true });
})()
"""

# The site's result page / member page: visible binding only.
SITE_PROBE = """
(function () {
    const visible = node => node && node.getClientRects().length > 0 &&
        getComputedStyle(node).visibility === 'visible';
    const text = document.body ? document.body.innerText : '';
    const uniqueRef = labels => {
        const hits = [...text.matchAll(new RegExp('(?:' + labels + ')[：:]([^\\n]*)', 'g'))];
        if (hits.length !== 1) return '';
        const raw = hits[0][1].trim();
        return /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(raw) ? raw : '';
    };
    const after = (label, size) => { const i = text.indexOf(label); return i < 0 ? '' : text.slice(i, i + size); };
    const vehicle = (after('交易車輛', 40).match(/交易車輛\\s*([A-Z0-9]{2,4}-[A-Z0-9]{2,4})/) || [null, ''])[1];
    const amount = (after('交易金額', 40).match(/交易金額\\s*([0-9,]+)\\s*元/) || [null, ''])[1];
    const total = (after('刷卡總額', 40).match(/刷卡總額\\s*([0-9,]+)\\s*元/) || [null, ''])[1];
    const masked = (text.match(/\\d{4}[-\\s]?[0-9*xX]{2}[*xX]{2}[-\\s]?[*xX]{4}[-\\s]?\\d{4}/) || [''])[0];
    const due = (after('應繳通行費', 80).match(/([0-9,]+)\\s*元/) || [null, ''])[1];
    const header = (text.slice(0, 200).match(/登出\\s*([A-Z0-9]{2,4}-[A-Z0-9]{2,4})/) || [null, ''])[1];
    const s = new URLSearchParams(location.search).get('s') || '';
    const links = [...document.querySelectorAll('a,li,span')].filter(visible)
        .map(node => node.innerText.trim()).filter(t => t === '回到車輛明細' || t === '欠費已繳紀錄');
    return JSON.stringify({
        url: location.href, origin: location.origin, path: location.pathname,
        success: /交易成功/.test(text), failed: /交易失敗|繳費失敗|付款失敗|交易拒絕|授權失敗/.test(text),
        vehicle: vehicle || '', amount: Number((amount || '0').replace(/,/g, '')),
        total: Number((total || '0').replace(/,/g, '')), masked: masked,
        due: due === null || due === '' ? null : Number(due.replace(/,/g, '')),
        header: header || '', result_token: s, links: [...new Set(links)],
        bill_refs: [...document.querySelectorAll('input')].filter(n => !n.disabled &&
            (/^billNumber(?:chk)?$/.test(n.name) || /^billNumber\\[[0-9]+\\]\\.billNo$/.test(n.name)) &&
            (!['checkbox','radio'].includes(n.type) || n.checked)).map(n=>n.value).sort(),
        sequence: uniqueRef('交易序號|交易編號|訂單編號'),
        authcode: uniqueRef('授權碼')
    });
})()
"""

CLICK_TEXT = """
(function () {
    const visible = node => node && node.getClientRects().length > 0 &&
        getComputedStyle(node).visibility === 'visible';
    const hits = [...document.querySelectorAll('a,li,span')].filter(node =>
        visible(node) && node.innerText.trim() === LABEL);
    if (!hits.length) return JSON.stringify({ clicked: false });
    hits[0].click();
    return JSON.stringify({ clicked: true });
})()
"""

# 欠費已繳紀錄 rows (date / total / bill / method). Read-only.
PAID_ROWS = """
(function () {
    const visible = node => node && node.getClientRects().length > 0 &&
        getComputedStyle(node).visibility === 'visible';
    return JSON.stringify([...document.querySelectorAll('tr')].filter(visible).map(tr =>
        [...tr.querySelectorAll('td')].map(td => td.innerText.trim()))
        .filter(cells => cells.length >= 4 && /^\\d{4}\\/\\d{2}\\/\\d{2}$/.test(cells[0])));
})()
"""


# 欠費未繳 list as shown on the member page: every bill-number input, every
# visible table cell, the visible bill rows' data-billnumber (the stable id the
# query reader fetc_query.py uses) and whether 查無近期通行欠費 is shown. The list
# loads after the member header (2026-12-04: a real paid NT$17 froze because it
# was read too early), so the worker polls until rows or 查無 appear. Like
# fetc_query.py it clicks the 欠費未繳 tab once if neither is there yet; that
# tab only switches the list, it never pays or changes anything.
UNPAID_PROBE = r"""
(function () {
    const visible = node => node && node.getClientRects().length > 0 &&
        getComputedStyle(node).visibility === 'visible';
    const text = document.body ? (document.body.innerText || '') : '';
    const refs = [...document.querySelectorAll('input')].filter(n => !n.disabled &&
        (/^billNumber(?:chk)?$/.test(n.name) || /^billNumber\[[0-9]+\]\.billNo$/.test(n.name))).map(n => n.value);
    const cells = [...document.querySelectorAll('td,th')].filter(visible)
        .map(n => (n.innerText || '').trim()).filter(t => t && t.length <= 128).slice(0, 2000);
    const rows = [...document.querySelectorAll('[data-billnumber]')].filter(visible)
        .map(n => n.getAttribute('data-billnumber') || '');
    const none = /查無近期通行欠費/.test(text);
    if (!rows.length && !none && !globalThis.__fetcUnpaidClicked) {
        const tab = [...document.querySelectorAll('a,li,span,button')]
            .filter(n => visible(n) && (n.textContent || '').trim() === '欠費未繳');
        if (tab.length === 1) { globalThis.__fetcUnpaidClicked = true; tab[0].click(); }
    }
    return JSON.stringify({origin: location.origin, path: location.pathname, refs: refs, cells: cells,
        rows: rows, none: none});
})()
"""
UNPAID_TIMEOUT = 30  # seconds to wait for the 欠費未繳 list to finish loading

HISTORY_RECEIPT_RULE = 'derived_from_observed_paid_history_v1'
_HISTORY_AMOUNT = re.compile(r'([1-9][0-9]{0,2}(?:,[0-9]{3})+|[1-9][0-9]*)元', re.ASCII)
_HISTORY_DELIMITERS = re.compile(r'[\s,，、;；/]+')


def derive_history_receipt(rows, refs, total_twd, today):
    """Receipt evidence derived ONLY from observed 欠費已繳紀錄 rows.

    The site gives no transaction serial, so this is NOT a site reference: it
    is 'history:' + sha256 of the canonical observed rows that prove the exact
    approved bill set was paid today by credit card for the approved total. It
    changes whenever an observed row differs. Never from bill ids alone, time,
    or the result-page token.

    Both site shapes are explicit: one row per bill, or ONE row whose bill cell
    lists exactly the approved bills. Anything else fails closed.
    'receipt_missing' (some approved bill not listed yet) is the only retryable
    outcome; every other error is final.
    """
    if not isinstance(rows, list):
        raise WorkerError('receipt_rows_unreadable')
    scope = set(refs)
    touching = []
    for cells in rows:
        if not isinstance(cells, list) or len(cells) < 4 or not all(isinstance(c, str) for c in cells[:4]):
            continue
        tokens = [t for t in _HISTORY_DELIMITERS.split(cells[2].strip()) if t]
        if scope.intersection(tokens):
            touching.append((cells[:4], tokens))
    if not touching:
        raise WorkerError('receipt_missing')
    for _, tokens in touching:
        if not all(REFERENCE_PATTERN.fullmatch(t) for t in tokens):
            raise WorkerError('receipt_shape_ambiguous')
        if len(set(tokens)) != len(tokens):
            raise WorkerError('receipt_duplicate_rows')
        if not scope.issuperset(tokens):
            raise WorkerError('receipt_membership_mismatch')
    singles = [item for item in touching if len(item[1]) == 1]
    combined = [item for item in touching if len(item[1]) > 1]
    if singles and combined:
        raise WorkerError('receipt_shape_ambiguous')
    if combined:
        if len(combined) > 1:
            raise WorkerError('receipt_duplicate_rows')
        if set(combined[0][1]) != scope:
            raise WorkerError('receipt_membership_mismatch')
        shape = 'combined'
    else:
        listed = [tokens[0] for _, tokens in singles]
        if len(set(listed)) != len(listed):
            raise WorkerError('receipt_duplicate_rows')
        if set(listed) != scope:
            raise WorkerError('receipt_missing')
        shape = 'per_bill'
    amount = 0
    for cells, _ in touching:
        if cells[0] != today:
            raise WorkerError('receipt_date_mismatch')
        if '信用卡' not in cells[3]:
            raise WorkerError('receipt_method_mismatch')
        match = _HISTORY_AMOUNT.fullmatch(cells[1])
        if not match:
            raise WorkerError('receipt_amount_mismatch')
        amount += int(match.group(1).replace(',', ''))
    if amount != int(total_twd):
        raise WorkerError('receipt_amount_mismatch')
    observed = sorted((list(cells) for cells, _ in touching), key=lambda r: (r[2], r[0], r[1], r[3]))
    canonical = json.dumps({'v': 1, 'rows': observed}, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    receipt = 'history:' + hashlib.sha256(canonical.encode('utf-8')).hexdigest()
    return receipt, {'rule': HISTORY_RECEIPT_RULE, 'date': today, 'shape': shape, 'rows': observed,
                     'total_twd': int(total_twd)}


class _State:
    """Small per-payment record shared by the CVV service and the gateway.

    Holds only the pinned tab id and the references read from the site and
    the bank page. Never a card number, CVV, OTP or cookie.
    """

    @staticmethod
    def _locked(update=None):
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(STATE_PATH) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                data = json.loads(STATE_PATH.read_text('utf-8'))
            except (OSError, ValueError):
                data = {}
            if update is not None:
                update(data)
                tmp = STATE_PATH.with_suffix('.tmp')
                with os.fdopen(os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), 'w') as f:
                    json.dump(data, f)
                os.replace(tmp, STATE_PATH)
            return data
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @classmethod
    def get(cls, payment_id):
        return dict(cls._locked().get(payment_id) or {})

    @classmethod
    def put(cls, payment_id, **values):
        def update(data):
            record = data.setdefault(payment_id, {})
            for key, value in values.items():
                if key in record and record[key] != value and key in ('tab', 'provider_ref', 'bank_ref', 'receipt', 'binding', 'result_evidence', 'result_ref', 'final_submit_evidence', 'receipt_evidence'):
                    raise WorkerError('state_conflict')
                record[key] = value
        cls._locked(update)


def _digits(value):
    return re.sub(r'[^0-9]', '', value or '')


def _amount_matches(text, amount):
    try:
        return float((text or '').replace(',', '')) == float(amount)
    except ValueError:
        return False


def _taipei_date():
    return time.strftime('%Y/%m/%d', time.gmtime(time.time() + 8 * 3600))


def _records_error(step):
    """Persist the step and error code of a failed worker call, so a frozen
    payment says WHERE it stopped (no secrets: fixed error codes only)."""
    def wrap(method):
        def inner(self, arg, *rest):
            try:
                return method(self, arg, *rest)
            except Exception as error:
                payment_id = arg.get('payment_id') if isinstance(arg, dict) else None
                if isinstance(payment_id, str):
                    code = str(error) if isinstance(error, WorkerError) else type(error).__name__
                    try:
                        _State.put(payment_id, last_error={'step': step, 'code': code[:80], 'at': int(time.time())})
                    except Exception:
                        pass
                raise
        inner.__name__ = method.__name__
        inner.__doc__ = method.__doc__
        return inner
    return wrap


class ChromeWorker:
    """Worker that drives the user's own Chrome tab on the official site.

    Live flow on the site (observed with a real Taishin card):
      card form --確定--> 交易確認 --確定--> NCCC 3-D Secure page
      (選 App 推播驗證 --確定--> 「請於 App 驗證，完成後按驗證完成」)
      --user approves in the App, presses LINE stage-2 OK--> 驗證完成
      --> FETC 交易結果 「交易成功！」 --> 欠費已繳紀錄 lists the bill.
    A visible site/bank reference is used when present; otherwise a labelled
    local correlation id (attempt:/challenge:/result:) ties the steps together.
    A timestamp, result token or bill ID is never used as a reference. Paid
    is decided by result page + unpaid list + paid history, not by references.
    """

    def __init__(self, tab_id=None):
        self._tab_id = tab_id

    @property
    def tab_id(self):
        return self._tab_id or find_fetc_tab()

    def _pinned(self, payment_id):
        tab = _State.get(payment_id).get('tab')
        if not tab:
            raise WorkerError('tab_not_pinned')
        return tab

    # -- LiveExecutor interface ------------------------------------------------
    def checkout(self, payment_id):
        """Report what the site's card form is actually bound to."""
        if not CARD_ID or not LAST4:
            raise WorkerError('card_not_configured')
        observed = _run_native({'mode': 'inspect', 'tab_id': self.tab_id})
        if not observed.get('ok'):
            raise WorkerError('checkout_not_ready')
        if ('bill' in observed)==('bill_refs' in observed):
            raise WorkerError('checkout_bill_scope_ambiguous')
        refs = canonical_bill_refs(observed.get('bill_refs', observed.get('bill')))
        if observed.get('bank', BANK_CODE) != BANK_CODE or len(refs)>1 and observed.get('bank')!=BANK_CODE:
            raise WorkerError('checkout_bank_mismatch')
        return {
            'payment_id': payment_id,
            'origin': FETC_ORIGIN,
            'merchant': 'fetc',
            'plate': observed['plate'],
            **bill_scope(refs),
            'currency': 'TWD',
            'amount_twd': int(observed['total']),
            'card_id': CARD_ID,
            'last4': LAST4,
        }

    @_records_error('start_once')
    def start_once(self, binding, cvv):
        """Fill the card, submit it once, and return the reference of the
        transaction the submit created (bank challenge or site result).

          1. native-security claims the payment once and fills the card form.
          2. The card form's own 確定 moves the site to the confirmation page.
          3. The confirmation page's visible binding is checked (車牌 /
             交易金額 / 刷卡總額 / 卡號遮罩 ending in LAST4).
          4. The final 確定 is clicked exactly once.
          5. The bank page that follows is checked (amount / card last4 /
             merchant) and the App push method is selected (sends the push,
             approves nothing).
        """
        payment_id = binding['payment_id']
        if not CARD_ID or not LAST4:
            raise WorkerError('card_not_configured')
        tab = self.tab_id
        self._tab_id = tab  # pin: after the submit the tab leaves /Member
        refs = scope_refs(binding)
        _State.put(payment_id, binding=binding, tab=tab)
        filled = _run_native({
            'mode': 'fill',
            'payment_id': payment_id,
            **({'bill': refs[0]} if len(refs) == 1 else {'bill_refs': refs}),
            'plate': binding['plate'],
            'total': int(binding['amount_twd']),
            'cvv': cvv,
            'bank': BANK_CODE,
            'tab_id': tab,
            'submit': False,
        })
        if not filled.get('filled'):
            raise WorkerError('card_fill_failed')
        self._click_confirm(binding, card_form=True)
        confirm = self._wait_for(
            lambda p: p.get('state') in ('confirm', 'awaiting_bank', 'paid', 'failed'))
        if confirm.get('state') != 'confirm':
            raise WorkerError('confirmation_page_not_reached')
        detail = self._confirm_detail()
        self._verify_confirmation(detail, binding)
        _State.put(payment_id, tab=tab)
        # Final submit: this is the moment the card is actually sent.
        try:
            audit = self._click_confirm(binding)
        except FinalSubmitRejected as error:
            if error.evidence:  # what the page actually offered, for post-hoc review
                _State.put(payment_id, final_submit_rejection=dict(error.evidence, reason=str(error)))
            raise
        _State.put(payment_id, submitted_at=int(time.time()), final_submit_evidence=audit)
        reference = ''
        deadline = time.time() + 60
        while time.time() < deadline and not reference:
            time.sleep(1.5)
            try:
                bank = self._bank(tab)
            except WorkerError:
                continue
            if bank.get('origin') == BANK_ORIGIN and bank.get('amount'):
                self._verify_bank_page(bank, binding)
                reference = reference_or_local(bank.get('sequence'), 'attempt', payment_id)
                _State.put(payment_id, provider_ref=reference, bank_time=bank.get('txtime'))
                if bank.get('radios') and '驗證完成' not in bank.get('buttons', []):
                    selected = _chrome_script(SELECT_APP_PUSH, tab)
                    _State.put(payment_id, push_selected=bool(selected.get('clicked')))
                break
            site = self._site(tab)
            if site.get('origin') == FETC_ORIGIN and site.get('path') in RESULT_PATHS:
                if site.get('failed'):
                    raise WorkerError('site_reported_failure')
                if site.get('success'):
                    self._verify_result(site, binding)
                    reference = reference_or_local(site.get('sequence'), 'attempt', payment_id)
                    _State.put(payment_id, provider_ref=reference, result_evidence=site)
        if not reference:
            # Neither the bank page nor the result page appeared: unknown
            # outcome, the executor freezes this payment (never resubmits).
            raise WorkerError('post_submit_page_not_reached')
        return reference

    @_records_error('bank_approval')
    def bank_approval(self, expected):
        """Evidence that the bank's challenge for THIS transaction is waiting
        on the App (or already finished on the site), or None while it is not.

        This is not proof that the person approved: that is the user's own
        signed stage-2 LINE OK, and the site's result page read afterwards.
        Transient Chrome errors return None so a paid transaction is never
        frozen just because a poll failed.
        """
        payment_id = expected['payment_id']
        record = _State.get(payment_id)
        if record.get('provider_ref') != expected.get('provider_ref'):
            raise WorkerError('reference_mismatch')
        self._verify_scope_state(expected, record)
        if record.get('bank_ref'):
            return dict(expected, bank_ref=record['bank_ref'], result='app_approved')
        try:
            tab = self._pinned(payment_id)
            bank = self._bank(tab)
            if bank.get('origin') == BANK_ORIGIN:
                self._verify_bank_page(bank, expected)
                if bank.get('txtime') != record.get('bank_time'):
                    raise WorkerError('bank_challenge_changed')
                if '驗證完成' not in bank.get('buttons', []):
                    if bank.get('radios') and not record.get('push_selected'):
                        selected = _chrome_script(SELECT_APP_PUSH, tab)
                        _State.put(payment_id, push_selected=bool(selected.get('clicked')))
                    return None
                bank_ref = reference_or_local(bank.get('authcode'), 'challenge', payment_id)
            else:
                site = self._site(tab)
                if site.get('path') != RESULT_PATH:
                    return None
                if site.get('failed'):
                    raise WorkerError('site_reported_failure')
                if not site.get('success'):
                    return None
                self._verify_result(site, expected)
                bank_ref = reference_or_local(site.get('authcode'), 'result', payment_id)
                _State.put(payment_id, result_evidence=site)
        except WorkerError as error:
            if str(error) in ('chrome_script_failed', 'chrome_script_bad_result', 'chrome_not_reachable'):
                return None
            raise
        if not REFERENCE_PATTERN.fullmatch(bank_ref):
            raise WorkerError('bank_reference_invalid')
        _State.put(payment_id, bank_ref=bank_ref)
        return dict(expected, bank_ref=bank_ref, result='app_approved')

    @_records_error('resume_existing_challenge')
    def resume_existing_challenge(self, expected):
        """After the user's stage-2 OK: press the bank page's 驗證完成 and wait
        for the site's result. Never re-submits the card. 驗證完成 only asks
        the bank to check the App; it is retried while the bank page stays
        (e.g. the OK came a few seconds before the App approval)."""
        payment_id = expected['payment_id']
        tab = self._pinned(payment_id)
        deadline = time.time() + 120
        self._verify_scope_state(expected, _State.get(payment_id))
        last_click = 0
        while time.time() < deadline:
            site = self._site(tab)
            if site.get('origin') == FETC_ORIGIN and site.get('path') in RESULT_PATHS:
                if site.get('failed'):
                    raise WorkerError('site_reported_failure')
                if site.get('success'):
                    self._verify_result(site, expected)
                    _State.put(payment_id, result_evidence=site)
                    # The result page has no serial; the receipt comes later
                    # from the paid-history rows (reconcile_read_only).
                    return 'result_success_verified'
            elif site.get('origin') == BANK_ORIGIN and time.time() - last_click > 15:
                bank = self._bank(tab)
                if '驗證完成' in bank.get('buttons', []):
                    self._verify_bank_page(bank, expected)
                    _chrome_script(CLICK_BANK_DONE, tab)
                    last_click = time.time()
            time.sleep(2)
        raise WorkerError('bank_result_timeout')

    @_records_error('reconcile_read_only')
    def reconcile_read_only(self, expected):
        """Paid evidence = result page 交易成功 (this plate / amount / card)
        + the member page's own records: the unpaid list no longer holds any
        approved bill, and 欠費已繳紀錄 lists the whole approved set paid today
        by 信用卡 for the approved total.

        The receipt is DERIVED from those observed rows (derive_history_receipt),
        not a site-issued serial. singleton and multi use the same rules.
        """
        payment_id = expected['payment_id']
        record = _State.get(payment_id)
        self._verify_scope_state(expected, record)
        evidence = record.get('result_evidence')
        if not isinstance(evidence, dict):
            raise WorkerError('result_evidence_missing')
        self._verify_result(evidence, expected)
        refs = scope_refs(expected)
        total = int(expected['amount_twd'])
        if record.get('receipt'):
            # A cached receipt is only valid while its stored observed rows
            # still derive exactly the same value for exactly this scope.
            stored = record.get('receipt_evidence')
            if (not isinstance(stored, dict) or stored.get('rule') != HISTORY_RECEIPT_RULE
                    or not isinstance(stored.get('date'), str)):
                raise WorkerError('receipt_evidence_missing')
            receipt, derived = derive_history_receipt(stored.get('rows'), refs, total, stored['date'])
            if receipt != record['receipt'] or derived != stored:
                raise WorkerError('receipt_cache_conflict')
            self._verify_scope_state(expected, record)
            return dict(expected, receipt=receipt, result='paid', remaining_twd=0)
        tab = self._pinned(payment_id)
        site = self._site(tab)
        if site.get('path') == RESULT_PATH or '回到車輛明細' in (site.get('links') or []):
            self._click_text(tab, '回到車輛明細')
        member = self._wait_site(tab, lambda p: p.get('path') == '/Member' and p.get('header'))
        if member.get('header') != expected['plate']:
            raise WorkerError('reconcile_plate_mismatch')
        unpaid, due = self._read_unpaid_when_loaded(tab, expected['plate'])
        self._verify_unpaid_scope_clear(unpaid, refs, due)
        self._click_text(tab, '欠費已繳紀錄')
        today = _taipei_date()
        end = time.time() + 30
        while True:
            time.sleep(2)
            try:
                receipt, derived = derive_history_receipt(_chrome_script(PAID_ROWS, tab), refs, total, today)
                break
            except WorkerError as error:
                if str(error) != 'receipt_missing' or time.time() >= end:
                    raise
        _State.put(payment_id, receipt=receipt, receipt_evidence=derived, due_after=due)
        return dict(expected, receipt=receipt, result='paid', remaining_twd=0)

    @staticmethod
    def _unpaid_loaded(unpaid):
        """The 欠費未繳 list has finished loading: bill rows or 查無近期通行欠費."""
        return (isinstance(unpaid, dict) and unpaid.get('origin') == FETC_ORIGIN
                and unpaid.get('path') == '/Member'
                and (unpaid.get('none') is True or bool(unpaid.get('rows'))))

    def _read_unpaid_when_loaded(self, tab, plate, timeout=UNPAID_TIMEOUT):
        """Poll (bounded) until the list has loaded and the header's 應繳通行費
        reads as a number on the same page, then return (unpaid, due). A
        transient script error is retried. On timeout the last reading is
        returned and _verify_unpaid_scope_clear freezes it as unreadable;
        reading never decides paid by itself."""
        deadline = time.time() + timeout
        while True:
            unpaid = due = None
            try:
                unpaid = _chrome_script(UNPAID_PROBE, tab)
                if self._unpaid_loaded(unpaid):
                    page = self._site(tab)
                    if page.get('path') == '/Member' and page.get('header') == plate:
                        due = page.get('due')
            except WorkerError:
                pass
            if (self._unpaid_loaded(unpaid) and type(due) is int) or time.time() >= deadline:
                return unpaid, due
            time.sleep(2)

    @staticmethod
    def _verify_unpaid_scope_clear(unpaid, refs, due):
        """No approved bill may still be unpaid. remaining_twd == 0 is for the
        approved scope: other unpaid bills of the vehicle do not block, but the
        page's own total due must agree with whether the list is empty."""
        if (not isinstance(unpaid, dict) or unpaid.get('origin') != FETC_ORIGIN or unpaid.get('path') != '/Member'
                or not isinstance(unpaid.get('refs'), list) or not isinstance(unpaid.get('cells'), list)
                or not isinstance(unpaid.get('rows'), list) or type(unpaid.get('none')) is not bool
                or not all(isinstance(v, str) for v in unpaid['refs'] + unpaid['cells'] + unpaid['rows'])
                or type(due) is not int):
            raise WorkerError('unpaid_list_unreadable')
        if set(refs) & (set(unpaid['refs']) | set(unpaid['cells']) | set(unpaid['rows'])):
            raise WorkerError('bill_still_unpaid')
        # Loaded means rows or 查無; both at once, or neither, is not a reading.
        # 查無 with bill inputs left on the page is a contradiction too (the
        # real 查無 page has none, observed 2026-12-04).
        if unpaid['none'] == bool(unpaid['rows']) or (unpaid['none'] and unpaid['refs']):
            raise WorkerError('unpaid_list_unreadable')
        if (due == 0) != unpaid['none']:
            raise WorkerError('unpaid_list_unreadable')

    # -- helpers ---------------------------------------------------------------
    def probe(self):
        return _chrome_script(PAGE_PROBE, self.tab_id)

    def _bank(self, tab):
        return _chrome_script(BANK_PROBE, tab)

    def _site(self, tab):
        return _chrome_script(SITE_PROBE, tab)

    def _click_text(self, tab, label):
        result = _chrome_script(CLICK_TEXT.replace('LABEL', json.dumps(label, ensure_ascii=False)), tab)
        if not result.get('clicked'):
            raise WorkerError('link_not_found')

    def _wait_site(self, tab, predicate, timeout=STEP_TIMEOUT):
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(1.5)
            try:
                page = self._site(tab)
            except WorkerError:
                continue
            if predicate(page):
                return page
        raise WorkerError('page_timeout')

    def _verify_bank_page(self, bank, binding):
        if bank.get('origin') != BANK_ORIGIN:
            raise WorkerError('bank_origin_mismatch')
        # A local attempt id has no bank-side twin; the challenge is then tied
        # by its txtime (bank_approval) plus amount / card / merchant below.
        if (binding.get('provider_ref') is not None and not is_local_reference(binding['provider_ref'])
                and bank.get('sequence') != binding['provider_ref']):
            raise WorkerError('bank_provider_mismatch')
        if not _amount_matches(bank.get('amount'), binding['amount_twd']):
            raise WorkerError('bank_amount_mismatch')
        if _digits(bank.get('card'))[-4:] != LAST4:
            raise WorkerError('bank_card_mismatch')
        if 'Far Eastern Electronic Toll' not in (bank.get('merchant') or ''):
            raise WorkerError('bank_merchant_mismatch')

    def _verify_result(self, site, binding):
        """The result page is checked for what it actually SHOWS: anything shown
        must match, but fields the real page may not carry (bill hidden inputs,
        ?s= token) are not required. Paid is decided by reconcile_read_only:
        unpaid list cleared + today's credit-card row for the exact bill set and
        total in 欠費已繳紀錄 (2026-11-24: a real paid 17元 froze here)."""
        if (site.get('origin') != FETC_ORIGIN or site.get('path') not in RESULT_PATHS
                or not site.get('success') or site.get('failed')):
            raise WorkerError('result_page_invalid')
        # The real result page shows no serial / auth code. When it does show
        # one, it must agree with an official reference we pinned earlier; a
        # local correlation id (LOCAL_REF_PREFIXES) has nothing to compare.
        for observed, pinned in (('sequence', 'provider_ref'), ('authcode', 'bank_ref')):
            shown = site.get(observed)
            if pinned in binding and shown and not is_local_reference(binding[pinned]):
                if self._explicit_reference(shown) != binding[pinned]:
                    raise WorkerError('result_reference_mismatch')
        shown_bills = site.get('bill_refs')
        if shown_bills:
            try:
                if canonical_bill_refs(shown_bills) != scope_refs(binding):
                    raise WorkerError('result_bill_mismatch')
            except Exception:
                raise WorkerError('result_bill_mismatch') from None
        if site.get('vehicle') and site.get('vehicle') != binding['plate']:
            raise WorkerError('result_plate_mismatch')
        for shown in (site.get('amount'), site.get('total')):
            if shown and shown != int(binding['amount_twd']):
                raise WorkerError('result_amount_mismatch')
        if site.get('masked') and _digits(site.get('masked'))[-4:] != LAST4:
            raise WorkerError('result_card_mismatch')

    def _confirm_detail(self):
        return _chrome_script(CONFIRM_PROBE, self.tab_id)

    def _click_confirm(self, binding=None, card_form=False):
        if binding is None:
            raise WorkerError('submit_binding_required')
        expected = {'bill_refs':scope_refs(binding),'hidden_plate':binding['plate'],
                    'hidden_total':binding['amount_twd'],'bank':BANK_CODE}
        if not card_form:
            return self._click_final(expected)
        expected['form_action'] = FETC_ORIGIN+CARD_ACTION_PATH
        script = ('/* bound-confirm */ (function(){const actual=' + SUBMIT_SCOPE_PROBE +
            '; const expected=' + json.dumps(expected) + '; if (!expected.form_action) return JSON.stringify({clicked:false,reason:"final_endpoint_unverified"}); if (!Object.keys(expected).every(k=>'
            'JSON.stringify(actual[k])===JSON.stringify(expected[k]))) return JSON.stringify({clicked:false});'
            + 'if(location.pathname!=="/Member") return JSON.stringify({clicked:false});'
            + '''
            const f=document.forms[actual.form_index];
            const visible=n=>n && n.getClientRects().length>0 && getComputedStyle(n).visibility==='visible';
            const buttons=[...document.querySelectorAll('a,button,input[type=submit]')].filter(n=>
                visible(n) && (n.innerText || n.value || '').trim()==='確定');
            if(!expected.form_action || !f || buttons.length!==1) return JSON.stringify({clicked:false});
            const b=buttons[0];
            // The real site's 確定 is <a id="submitbtn"> OUTSIDE the form, bound by
            // jQuery ($('#submitbtn').click -> validate -> post this page's form).
            // Accept exactly that anchor (no form* overrides); a real submit
            // button must still be associated with f.
            const siteAnchor=b.tagName==='A' && b.id==='submitbtn' &&
                ['formaction','formmethod','formtarget','formenctype'].every(a=>b.getAttribute(a)===null);
            if(b.disabled || (!siteAnchor && (b.form!==f || !['BUTTON','INPUT'].includes(b.tagName) || b.type!=='submit')))
                return JSON.stringify({clicked:false});
            const override=b.getAttribute('formaction'), method=b.getAttribute('formmethod');
            const action=override===null ? f.action : new URL(override,document.baseURI || location.href).href;
            if(action!==expected.form_action || (method===null ? f.method : method).toLowerCase()!=='post')
                return JSON.stringify({clicked:false});
            b.click();
            return JSON.stringify({clicked:true});})()''')
        result = _chrome_script(script, self.tab_id)
        if not result.get('clicked'):
            raise WorkerError('confirm_button_not_unique')
        return None

    def _click_final(self, expected):
        """Final 確定. Everything is re-read and decided in ONE synchronous JS
        evaluation that also performs the click (no TOCTOU gap).

        The accepted form is a RULE, not an exact URL (see FINAL_RULE_LABEL).
        Returns the page-observed, non-secret evidence of what was clicked.
        """
        script = ('/* bound-confirm */ /* final-rule */ (function(){const actual=' + SUBMIT_SCOPE_PROBE +
            ';const expected=' + json.dumps(expected) + ';const ORIGIN=' + json.dumps(FETC_ORIGIN) +
            ';const FORM_ID=' + json.dumps(FINAL_FORM_ID) + ';const PREFIX=' + json.dumps(FINAL_ACTION_PREFIX) +
            ';const EXCLUDED=' + json.dumps([x.lower() for x in FINAL_ACTION_EXCLUDED]) +
            ';const RULE=' + json.dumps(FINAL_RULE_LABEL) + ';const LAST4=' + json.dumps(LAST4) +
            ';const detail=JSON.parse((' + CONFIRM_PROBE + '));' + r'''
            const deny=(reason,evidence)=>JSON.stringify({clicked:false,reason:reason,evidence:evidence||null});
            const visible=n=>n && n.getClientRects().length>0 && getComputedStyle(n).visibility==='visible';
            if(window!==top || location.origin!==ORIGIN || location.pathname!=='/Member') return deny('final_origin_rejected');
            if(!Object.keys(expected).every(k=>JSON.stringify(actual[k])===JSON.stringify(expected[k]))) return deny('final_scope_mismatch');
            if(detail.vehicle!==expected.hidden_plate || detail.amount!==expected.hidden_total ||
               detail.total!==expected.hidden_total || (detail.masked||"").replace(/[^0-9]/g,"").slice(-4)!==LAST4)
                return deny('final_visible_binding_mismatch');
            const named=[...document.forms].filter(f=>f.id===FORM_ID);
            if(named.length!==1 || !visible(named[0]) || document.forms[actual.form_index]!==named[0]) return deny('final_form_not_unique');
            const f=named[0];
            const rawAction=f.getAttribute('action'), rawMethod=f.getAttribute('method');
            const evidence={rule:RULE,form_id:FORM_ID,action_attr:String(rawAction),method:String(rawMethod).toLowerCase(),
                            origin:location.origin,path:location.pathname};
            let url;
            try { url=new URL(rawAction, document.baseURI || location.href); } catch (e) { return deny('final_action_rejected',evidence); }
            evidence.action=url.href;
            const pathOk=typeof rawAction==='string' && /^(?:https:\/\/www\.fetc\.net\.tw)?\/UX0604Repay(?:\/[A-Za-z0-9_-]+)+$/.test(rawAction);
            if(!pathOk || url.origin!==ORIGIN || url.username!=='' || url.password!=='' || url.search!=='' || url.hash!=='' ||
               !url.pathname.startsWith(PREFIX) || url.pathname.length<=PREFIX.length || EXCLUDED.includes(url.pathname.toLowerCase()) ||
               String(rawMethod).toLowerCase()!=='post' || f.method!=='post')
                return deny('final_action_rejected',evidence);
            const controls=[...document.querySelectorAll('a,button,input[type=submit]')].filter(n=>
                visible(n) && ((n.innerText || n.value || '').trim()==='確定' || n.id==='submitbtn'));
            if(controls.length!==1) return deny('final_submit_not_unique',evidence);
            const b=controls[0];
            evidence.button_id=b.id||'';evidence.button_tag=b.tagName;
            if(b.id!=='submitbtn' || (b.innerText || b.value || '').trim()!=='確定' || b.disabled) return deny('final_submit_not_unique',evidence);
            if(['formaction','formmethod','formtarget','formenctype'].some(a=>b.getAttribute(a)!==null)) return deny('final_submit_override',evidence);
            // <a id="submitbtn"> may sit outside the form (site jQuery handler); a
            // real submit button must belong to f.
            if(b.tagName!=='A' && (b.form!==f || b.type!=='submit' || !f.contains(b)))
                return deny('final_submit_not_associated',evidence);
            const others=[...f.querySelectorAll('button,input[type=submit],input[type=image]')].filter(n=>
                n!==b && visible(n) && (n.type||'submit')==='submit');
            if(others.length) return deny('final_submit_not_unique',evidence);
            evidence.button_in_form=f.contains(b);
            b.click();
            return JSON.stringify({clicked:true,evidence:evidence});})()''')
        result = _chrome_script(script, self.tab_id)
        evidence = result.get('evidence') if isinstance(result, dict) else None
        if not result.get('clicked'):
            reason = result.get('reason')
            raise FinalSubmitRejected(reason if isinstance(reason, str) and reason.startswith('final_') else 'confirm_button_not_unique',
                                      evidence if isinstance(evidence, dict) else None)
        return self._final_evidence(evidence)

    @staticmethod
    def _final_evidence(evidence):
        """Python-side re-validation of the page-reported audit value."""
        try:
            keys = ('rule', 'form_id', 'action_attr', 'method', 'origin', 'path', 'action', 'button_id', 'button_tag')
            ok = (isinstance(evidence, dict) and all(isinstance(evidence.get(k), str) and len(evidence[k]) <= 300 for k in keys)
                  and evidence['rule'] == FINAL_RULE_LABEL and evidence['form_id'] == FINAL_FORM_ID
                  and evidence['method'] == 'post' and evidence['origin'] == FETC_ORIGIN and evidence['path'] == '/Member'
                  and evidence['button_id'] == 'submitbtn'
                  and (evidence.get('button_in_form') is True
                       or (evidence['button_tag'] == 'A' and evidence.get('button_in_form') is False)))
            url = urlsplit(evidence['action']) if ok else None
            ok = (ok and url.scheme == 'https' and url.netloc == 'www.fetc.net.tw' and not url.query and not url.fragment
                  and url.path.startswith(FINAL_ACTION_PREFIX) and url.path.lower() not in [x.lower() for x in FINAL_ACTION_EXCLUDED]
                  and re.fullmatch(r'/UX0604Repay(?:/[A-Za-z0-9_-]+)+', url.path))
        except (KeyError, ValueError, TypeError):
            ok = False
        if not ok:
            raise FinalSubmitRejected('final_submit_evidence_invalid', None)
        return {k: evidence[k] for k in keys + ('button_in_form',)}

    def _wait_for(self, predicate, timeout=STEP_TIMEOUT):
        deadline = time.time() + timeout
        last = {}
        while time.time() < deadline:
            last = self.probe()
            if predicate(last):
                return last
            time.sleep(1.5)
        return last

    def _verify_confirmation(self, detail, binding):
        if 'bill_refs' in binding:
            try:
                if canonical_bill_refs(detail.get('bill_refs')) != scope_refs(binding):
                    raise WorkerError('confirmation_bill_mismatch')
            except Exception:
                raise WorkerError('confirmation_bill_mismatch') from None
            if detail.get('bank') != BANK_CODE:
                raise WorkerError('confirmation_bank_mismatch')
            if detail.get('hidden_plate', binding['plate']) != binding['plate'] or detail.get('hidden_total',binding['amount_twd']) != binding['amount_twd']:
                raise WorkerError('confirmation_hidden_conflict')
        vehicle = detail.get('vehicle') or ''
        amount = detail.get('amount') or 0
        total = detail.get('total') or 0
        masked = detail.get('masked') or ''
        if not vehicle or not amount or not total or not masked:
            raise WorkerError('confirmation_binding_unreadable')
        if vehicle != binding['plate']:
            raise WorkerError('confirmation_plate_mismatch')
        if int(amount) != int(binding['amount_twd']):
            raise WorkerError('confirmation_amount_mismatch')
        if int(total) != int(binding['amount_twd']):
            raise WorkerError('confirmation_total_mismatch')
        if _digits(masked)[-4:] != LAST4:
            raise WorkerError('confirmation_card_mismatch')

    @staticmethod
    def _explicit_reference(value):
        if not isinstance(value,str) or not REFERENCE_PATTERN.fullmatch(value):
            raise WorkerError('explicit_reference_missing')
        return value

    @staticmethod
    def _verify_scope_state(expected, record):
        original = record.get('binding')
        if (not original or any(expected.get(k)!=v for k,v in original.items())
                or any(key in expected and expected[key] != record.get(key) for key in ('provider_ref', 'bank_ref'))):
            raise WorkerError('state_binding_mismatch')


if __name__ == '__main__':
    worker = ChromeWorker()
    print(json.dumps({'tab_id': worker.tab_id, 'probe': worker.probe()}, ensure_ascii=False))
