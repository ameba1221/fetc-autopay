#!/usr/bin/env python3
"""Fixed payment-preparation steps (flow B step 4), so no step needs ad-hoc JS.

  fetc_pay_prep.py start TAB --bills-json '["B1","B2"]' --total N
      On the member page: check exactly these bills, verify 選取金額 N and
      繳費管道(count), open 繳費管道 -> 信用卡繳費, select the configured issuing bank on the bank page,
      read 交易車輛／交易金額／刷卡總額 and save the bank page captcha as PNG.
  fetc_pay_prep.py bank TAB CODE
      Fill the bank page captcha, press its 確定 once, wait for the card page.
      Stops there: the card page is filled only by native-security.

Never reads or types card data. Selectors follow the run that worked on the
real site (2026-11-24). Every step is scoped to visible elements.
"""
import argparse
import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fetc_site  # noqa: E402  owner settings (config.json): issuing bank code / option text
_BANK = fetc_site.load().bank
BANK_CODE = _BANK['code']
BANK_OPTION = _BANK['option_pattern']

SELECT_BILLS = r"""(() => {
const want = __BILLS__;
const vis = e => !!e && e.getClientRects().length > 0 && getComputedStyle(e).visibility === 'visible';
if (location.origin !== 'https://www.fetc.net.tw' || location.pathname !== '/Member')
  return JSON.stringify({error: 'not_member_page'});
const rows = [...document.querySelectorAll('[data-billnumber]')].filter(vis);
const seen = [];
for (const r of rows) {
  const bill = r.getAttribute('data-billnumber');
  const cb = r.matches('input[name=billNumberchk]') ? r : r.querySelector('input[name=billNumberchk]');
  if (!cb) return JSON.stringify({error: 'checkbox_missing', bill});
  const should = want.includes(bill);
  if (cb.checked !== should) cb.click();
  seen.push([bill, cb.checked]);
}
const checked = seen.filter(x => x[1]).map(x => x[0]).sort();
const text = document.body.innerText;
const sel = (text.match(/選取金額\s*([0-9,]+)\s*元/) || [])[1];
const btn = (text.match(/繳費管道\s*\(\s*(\d+)\s*\)/) || [])[1];
return JSON.stringify({checked, selected_twd: sel ? Number(sel.replace(/,/g, '')) : null,
  channel_count: btn ? Number(btn) : null, rows: seen.length});
})()"""

OPEN_CHANNEL = r"""(() => {
const vis = e => !!e && e.getClientRects().length > 0 && getComputedStyle(e).visibility === 'visible';
const n = __COUNT__;
const els = [...document.querySelectorAll('a,button,input[type=button]')].filter(e => vis(e) &&
  new RegExp('繳費管道\\s*\\(\\s*' + n + '\\s*\\)').test(e.innerText || e.value || ''));
if (els.length !== 1) return JSON.stringify({error: 'channel_button_count', n: els.length});
els[0].click();
return JSON.stringify({clicked: true});
})()"""

CLICK_CREDIT = r"""(() => {
const vis = e => !!e && e.getClientRects().length > 0 && getComputedStyle(e).visibility === 'visible';
const c = [...document.querySelectorAll('a#_creditcard')].filter(vis);
if (c.length !== 1) return JSON.stringify({waiting: true, n: c.length});
c[0].click();
return JSON.stringify({clicked: true});
})()"""

BANK_PAGE = r"""(() => {
const vis = e => !!e && e.getClientRects().length > 0 && getComputedStyle(e).visibility === 'visible';
const f = [...document.querySelectorAll('form#rechargeform')].filter(vis)[0];
const s = f && [...f.querySelectorAll('select#creditCardBankdroplist')].filter(vis)[0];
if (!s) return JSON.stringify({waiting: true});
const issuer = [...s.options].filter(o => new RegExp(__BANK_OPTION__).test(o.text));
if (issuer.length !== 1 || issuer[0].value !== __BANK__)
  return JSON.stringify({error: 'bank_option', n: issuer.length, value: issuer[0] && issuer[0].value});
if (s.value !== __BANK__) { s.value = __BANK__; s.dispatchEvent(new Event('change', {bubbles: true})); }
const text = f.innerText;
const money = label => { const m = text.match(new RegExp(label + '\\s*([0-9,]+)\\s*元')); return m ? Number(m[1].replace(/,/g, '')) : null; };
const plate = (text.match(/交易車輛\s*([A-Z0-9]{2,4}-[A-Z0-9]{2,4})/) || [])[1] || null;
const img = [...f.querySelectorAll('img')].filter(i => vis(i) && /Vcode/i.test(i.src))[0];
let png = null;
if (img && img.complete && img.naturalWidth) {
  const c = document.createElement('canvas'); c.width = img.naturalWidth; c.height = img.naturalHeight;
  c.getContext('2d').drawImage(img, 0, 0); png = c.toDataURL('image/png');
}
return JSON.stringify({bank: s.value, plate, amount_twd: money('交易金額'), total_twd: money('刷卡總額'), png});
})()"""

BANK_SUBMIT = r"""(() => {
const vis = e => !!e && e.getClientRects().length > 0 && getComputedStyle(e).visibility === 'visible';
const f = [...document.querySelectorAll('form#rechargeform')].filter(vis)[0];
if (!f) return JSON.stringify({error: 'bank_form_missing'});
const s = [...f.querySelectorAll('select#creditCardBankdroplist')].filter(vis)[0];
if (!s || s.value !== __BANK__) return JSON.stringify({error: 'bank_not_selected'});
const v = [...f.querySelectorAll('input#validateCode')].filter(vis);
if (v.length !== 1) return JSON.stringify({error: 'captcha_field_count', n: v.length});
v[0].value = __CODE__;
v[0].dispatchEvent(new Event('input', {bubbles: true})); v[0].dispatchEvent(new Event('change', {bubbles: true}));
const b = [...document.querySelectorAll('a#submitbtn')].filter(vis);
if (b.length !== 1) return JSON.stringify({error: 'submit_count', n: b.length});
b[0].click();
return JSON.stringify({clicked: true});
})()"""

PAGE_AFTER_BANK = r"""(() => {
const vis = e => !!e && e.getClientRects().length > 0 && getComputedStyle(e).visibility === 'visible';
const text = document.body ? document.body.innerText : '';
const msg = (text.match(/(驗證碼[^\n]{0,20}(錯誤|不正確|失效)|請重新[^\n]{0,20}|查無[^\n]{0,20})/) || [''])[0];
return JSON.stringify({card_page: vis(document.querySelector('#checkCode')),
  bank_page: vis(document.querySelector('select#creditCardBankdroplist')), message: msg});
})()"""


def run_js(tab, js, timeout=30):
    try:
        p = subprocess.run([sys.executable, str(HERE / 'fetc_tab_js.py'), tab], input=js.encode(),
                           capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {'error': 'page_blocked_possible_alert'}
    out = p.stdout.decode().strip()
    if out == '__TAB_NOT_FOUND__':
        return {'error': 'tab_not_found'}
    try:
        return json.loads(out)
    except ValueError:
        return {'error': 'bad_result'}


def poll(tab, js, done, wait=20, step=1.5):
    end = time.time() + wait
    last = {}
    while time.time() < end:
        last = run_js(tab, js)
        if last.get('error') or done(last):
            return last
        time.sleep(step)
    return dict(last, error=last.get('error') or 'timeout')


def start(tab, bills, total):
    run = run_js
    bills = sorted(bills)
    sel = run(tab, SELECT_BILLS.replace('__BILLS__', json.dumps(bills)))
    if sel.get('error'):
        return {'state': 'error', 'step': 'select_bills', **sel}
    if sel.get('checked') != bills:
        return {'state': 'error', 'step': 'select_bills', 'error': 'checked_set_mismatch', 'checked': sel.get('checked')}
    if sel.get('selected_twd') != total or sel.get('channel_count') != len(bills):
        return {'state': 'error', 'step': 'select_bills', 'error': 'selected_amount_or_count_mismatch',
                'selected_twd': sel.get('selected_twd'), 'channel_count': sel.get('channel_count')}
    opened = run(tab, OPEN_CHANNEL.replace('__COUNT__', str(len(bills))))
    if not opened.get('clicked'):
        return {'state': 'error', 'step': 'open_channel', **opened}
    credit = poll(tab, CLICK_CREDIT, lambda r: r.get('clicked'), wait=15)
    if not credit.get('clicked'):
        return {'state': 'error', 'step': 'credit_card', **credit}
    page = poll(tab, BANK_PAGE.replace('__BANK__', json.dumps(BANK_CODE)).replace('__BANK_OPTION__', json.dumps(BANK_OPTION)),
                lambda r: not r.get('waiting') and r.get('png'), wait=20)
    if page.get('error') or page.get('waiting'):
        return {'state': 'error', 'step': 'bank_page', 'error': page.get('error') or 'bank_page_not_loaded'}
    png = page.pop('png')
    out = pathlib.Path(os.environ.get('TMPDIR', '/tmp')) / 'fetc' / 'bank-vcode.png'
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(base64.b64decode(png.split(',', 1)[1]))
    return {'state': 'bank_page', 'bank': page.get('bank'), 'plate': page.get('plate'),
            'amount_twd': page.get('amount_twd'), 'total_twd': page.get('total_twd'), 'captcha_png': str(out)}


def bank(tab, code):
    run = run_js
    if not re.fullmatch(r'[0-9]{4}', code):
        return {'state': 'error', 'error': 'captcha_must_be_4_digits'}
    clicked = run(tab, BANK_SUBMIT.replace('__BANK__', json.dumps(BANK_CODE)).replace('__CODE__', json.dumps(code)))
    if not clicked.get('clicked'):
        return {'state': 'error', 'step': 'bank_submit', **clicked}
    after = poll(tab, PAGE_AFTER_BANK, lambda r: r.get('card_page') or r.get('message'), wait=20)
    if after.get('card_page'):
        return {'state': 'card_page'}
    # Not on the card page: do not press again; rerun `start` for a new captcha.
    return {'state': 'not_navigated', 'message': after.get('message') or '', 'error': after.get('error')}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('start'); s.add_argument('tab'); s.add_argument('--bills-json', required=True)
    s.add_argument('--total', type=int, required=True)
    b = sub.add_parser('bank'); b.add_argument('tab'); b.add_argument('code')
    args = parser.parse_args(argv)
    if not args.tab.isdigit():
        sys.exit('tab id must be numeric')
    if args.cmd == 'start':
        bills = json.loads(args.bills_json)
        if not isinstance(bills, list) or not bills or not all(isinstance(x, str) for x in bills):
            sys.exit('--bills-json must be a non-empty list of bill ids')
        result = start(args.tab, bills, args.total)
    else:
        result = bank(args.tab, args.code)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
