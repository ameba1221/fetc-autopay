#!/usr/bin/env python3
"""Fixed steps for the FETC car query, so no step depends on ad-hoc JS.

  fetc_query.py submit TAB CODE   fill CODE into the VISIBLE car form's captcha,
                                  click its query link once, wait for /Member
  fetc_query.py read TAB          wait for the member page's unpaid table and
                                  print plate, amount due and unpaid bills
  fetc_query.py logout TAB        click the first visible logout link once and
                                  wait until the member page is gone

The home page carries a hidden duplicate of the car form with the same ids, so
a bare document.querySelector('#carLogin_validateCode') fills the WRONG field
and the query silently never leaves the home page. Everything here is scoped
to the single visible form. Run fetc_car_form.py TAB PLATE first.
"""
import json
import pathlib
import re
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent

FILL_AND_CLICK = r"""(() => {
const vis = n => !!n && n.getClientRects().length > 0 && getComputedStyle(n).visibility === 'visible';
if (location.origin !== 'https://www.fetc.net.tw') return JSON.stringify({error: 'not_fetc'});
const forms = [...document.forms].filter(f => vis(f) && f.querySelector('#carLogin_cln'));
if (forms.length !== 1) return JSON.stringify({error: 'visible_form_count', n: forms.length});
const f = forms[0];
const codes = [...f.querySelectorAll('#carLogin_validateCode,[name="carLogin_validateCode"]')].filter(vis);
if (codes.length !== 1) return JSON.stringify({error: 'visible_captcha_field_count', n: codes.length});
const c = codes[0];
c.focus(); c.value = __CODE__;
c.dispatchEvent(new Event('input', {bubbles: true})); c.dispatchEvent(new Event('change', {bubbles: true})); c.blur();
const links = [...document.querySelectorAll('a[onclick]')].filter(a => vis(a) &&
  new RegExp("recaptchaLoginSubmit\\(\\s*'" + f.id + "'\\s*,\\s*'car_login'").test(a.getAttribute('onclick')));
if (links.length !== 1) return JSON.stringify({error: 'query_link_count', n: links.length});
links[0].click();
return JSON.stringify({clicked: true, form: f.id});
})()"""

PAGE_STATE = r"""(() => {
const vis = n => !!n && n.getClientRects().length > 0 && getComputedStyle(n).visibility === 'visible';
const text = document.body ? document.body.innerText : '';
const forms = [...document.forms].filter(f => vis(f) && f.querySelector('#carLogin_cln'));
const code = forms.length === 1 ? ([...forms[0].querySelectorAll('#carLogin_validateCode')].filter(vis)[0] || {}).value : null;
const msg = (text.match(/(驗證碼[^\n]{0,20}(錯誤|不正確|失效)|查無[^\n]{0,20}資料|證號[^\n]{0,20}錯誤|請重新[^\n]{0,20})/) || [''])[0];
return JSON.stringify({path: location.pathname, origin: location.origin, visible_code: code, message: msg});
})()"""

READ_MEMBER = r"""(() => {
const vis = n => !!n && n.getClientRects().length > 0 && getComputedStyle(n).visibility === 'visible';
if (location.origin !== 'https://www.fetc.net.tw' || location.pathname !== '/Member')
  return JSON.stringify({state: 'not_member', path: location.pathname});
const text = document.body.innerText;
const plate = (text.match(/登出\s*\n\s*([A-Z0-9]{2,4}-[A-Z0-9]{2,4})/) || [])[1] || null;
const dueM = text.match(/應繳\s*通行費\s*([0-9,]+)\s*元/);
const rows = [...document.querySelectorAll('[data-billnumber]')].filter(vis)
  .map(e => ({bill: e.getAttribute('data-billnumber'), fee: e.getAttribute('data-fee')}));
const none = /查無近期通行欠費/.test(text);
if (!rows.length && !none) {
  const tab = [...document.querySelectorAll('a,li,span,button')].filter(n => vis(n) && n.textContent.trim() === '欠費未繳');
  if (tab.length === 1 && !window.__fetcUnpaidClicked) { window.__fetcUnpaidClicked = true; tab[0].click(); }
  return JSON.stringify({state: 'loading', plate});
}
return JSON.stringify({state: 'ready', plate, due_twd: dueM ? Number(dueM[1].replace(/,/g, '')) : null,
  no_arrears: none && !rows.length, bills: rows});
})()"""


# The site has two /Index/Logout links; the first VISIBLE one logs out.
LOGOUT_CLICK = r"""(() => {
if (location.origin !== 'https://www.fetc.net.tw') return JSON.stringify({error: 'not_fetc'});
const links = [...document.querySelectorAll('a[href*="/Index/Logout"]')].filter(a => a.offsetParent !== null);
if (!links.length) return JSON.stringify({clicked: false, path: location.pathname});
links[0].click();
return JSON.stringify({clicked: true});
})()"""

LOGOUT_STATE = r"""(() => JSON.stringify({
  path: location.pathname,
  ready: document.readyState === 'complete',
  logout_link: [...document.querySelectorAll('a[href*="/Index/Logout"]')].some(a => a.offsetParent !== null)
}))()"""


def run_js(tab, js, timeout=30):
    try:
        p = subprocess.run([sys.executable, str(HERE / 'fetc_tab_js.py'), tab], input=js.encode(),
                           capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        # A site alert() blocks AppleScript until dismissed.
        return {'error': 'page_blocked_possible_alert'}
    out = p.stdout.decode().strip()
    if out == '__TAB_NOT_FOUND__':
        return {'error': 'tab_not_found'}
    try:
        return json.loads(out)
    except ValueError:
        return {'error': 'bad_result'}


def submit(tab, code, wait=40):
    if not re.fullmatch(r'[0-9]{4}', code):
        return {'state': 'error', 'error': 'captcha_must_be_4_digits'}
    first = run_js(tab, FILL_AND_CLICK.replace('__CODE__', json.dumps(code)))
    if not first.get('clicked'):
        return {'state': 'error', **first}
    end = time.time() + wait
    last = {}
    while time.time() < end:
        time.sleep(2)
        last = run_js(tab, PAGE_STATE)
        if last.get('path') == '/Member':
            return {'state': 'member'}
        if last.get('message') or last.get('error'):
            break
    # Not navigated: report what the visible form shows; do not click again.
    return {'state': 'not_navigated', 'visible_code_kept': last.get('visible_code') == code,
            'message': last.get('message') or '', 'error': last.get('error')}


def read(tab, wait=30):
    end = time.time() + wait
    result = {}
    while time.time() < end:
        result = run_js(tab, READ_MEMBER)
        if result.get('state') in ('ready', 'not_member') or result.get('error'):
            return result
        time.sleep(2)
    return {'state': 'timeout', **result}


def logout(tab, wait=20):
    first = run_js(tab, LOGOUT_CLICK)
    if first.get('error'):
        return {'state': 'error', 'error': first['error']}
    if not first.get('clicked'):
        return {'state': 'already_logged_out'}
    end = time.time() + wait
    last = {}
    while time.time() < end:
        time.sleep(2)
        last = run_js(tab, LOGOUT_STATE)
        if last.get('ready') and not last.get('logout_link') and last.get('path') != '/Member':
            return {'state': 'logged_out'}
    # Clicked once; never click again. The tab is closed by fetc_tabs.py cleanup anyway.
    return {'state': 'not_confirmed', 'error': last.get('error')}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) >= 2 and not argv[1].isdigit():
        sys.exit('tab id must be numeric')
    if argv[:1] == ['submit'] and len(argv) == 3:
        print(json.dumps(submit(argv[1], argv[2]), ensure_ascii=False)); return 0
    if argv[:1] == ['read'] and len(argv) == 2:
        print(json.dumps(read(argv[1]), ensure_ascii=False)); return 0
    if argv[:1] == ['logout'] and len(argv) == 2:
        print(json.dumps(logout(argv[1]), ensure_ascii=False)); return 0
    sys.exit(__doc__)


if __name__ == '__main__':
    sys.exit(main())
