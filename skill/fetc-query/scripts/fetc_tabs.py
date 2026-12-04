#!/usr/bin/env python3
"""Close leftover FETC tabs in regular Chrome.

Only tabs whose URL is on https://www.fetc.net.tw are ever looked at or closed;
other tabs are never read (the host filter runs inside AppleScript). Tabs still
needed by an unfinished payment or a verified re-query are kept automatically.

Usage: fetc_tabs.py list | cleanup [--keep TAB ...]
"""
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

PRIVATE = Path.home() / 'Library/Application Support/PaymentExecutor'
PREFIX = 'https://www.fetc.net.tw/'
# Payment states in which the payment no longer needs its tab.
DONE = ('paid', 'cancelled', 'needs_review')
# Waiting states whose recorded re-query tab is about to be used by live start.
WAIT_ACTIVE = ('verified', 'preparing', 'queued')

LIST_SCRIPT = '''tell application "Google Chrome"
  set out to ""
  repeat with w in windows
    repeat with t in tabs of w
      if (URL of t as text) starts with "%s" then set out to out & (id of t as text) & linefeed
    end repeat
  end repeat
  return out
end tell
''' % PREFIX

CLOSE_SCRIPT = '''on run argv
  set closedCount to 0
  tell application "Google Chrome"
    repeat with w in windows
      repeat with i from (count of tabs of w) to 1 by -1
        set t to tab i of w
        if (argv contains (id of t as text)) and ((URL of t as text) starts with "%s") then
          close t
          set closedCount to closedCount + 1
        end if
      end repeat
    end repeat
  end tell
  return closedCount
end run
''' % PREFIX


def _osascript(script, args=()):
    proc = subprocess.run(['/usr/bin/osascript', '-', *args], input=script.encode('utf-8'),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError('chrome_not_reachable')
    return proc.stdout.decode('utf-8')


def fetc_tabs():
    return [line.strip() for line in _osascript(LIST_SCRIPT).splitlines() if line.strip().isdigit()]


def tabs_in_use(private=PRIVATE):
    """Tab ids an unfinished payment or a verified re-query still needs."""
    keep = set()
    try:
        state = json.loads((private / 'live-worker-state.json').read_text())
    except (OSError, ValueError):
        state = {}
    db = private / 'live-bills.sqlite3'
    if state and db.exists():
        with closing(sqlite3.connect('file:%s?mode=ro' % db, uri=True)) as c:
            states = dict(c.execute('SELECT id, state FROM payments'))
        for payment_id, entry in state.items():
            if not (isinstance(entry, dict) and entry.get('tab')):
                continue
            current = states.get(payment_id)
            # A frozen payment whose card was already submitted keeps its tab as
            # evidence until fetc_clear_stuck.py removes the payment.
            if current not in DONE or (current == 'needs_review' and entry.get('submitted_at')):
                keep.add(str(entry['tab']))
    waits = private / 'hermes-bridge/waiting.sqlite3'
    if waits.exists():
        with closing(sqlite3.connect('file:%s?mode=ro' % waits, uri=True)) as c:
            for (record,) in c.execute('SELECT record FROM waits'):
                try:
                    r = json.loads(record)
                except ValueError:
                    continue
                tab = (r.get('fresh') or {}).get('tab')
                if r.get('state') in WAIT_ACTIVE and tab:
                    keep.add(str(tab))
    return keep


def cleanup(keep=(), private=PRIVATE, lister=fetc_tabs, closer=None):
    """Close every FETC tab not in use. Returns the ids closed."""
    keep = set(map(str, keep)) | tabs_in_use(private)
    targets = [t for t in lister() if t not in keep]
    if targets:
        (closer or (lambda ids: _osascript(CLOSE_SCRIPT, ids)))(targets)
    return targets


def cleanup_quietly(keep=()):
    """For callers: tab cleanup must never fail or change a payment step."""
    try:
        return cleanup(keep)
    except Exception:
        return None


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['list']:
        print(json.dumps({'fetc_tabs': fetc_tabs(), 'in_use': sorted(tabs_in_use())}))
        return 0
    if argv[:1] == ['cleanup']:
        keep = [a for a in argv[1:] if a != '--keep']
        if not all(k.isdigit() for k in keep):
            sys.exit('tab id must be numeric')
        print(json.dumps({'closed': cleanup(keep)}))
        return 0
    sys.exit(__doc__)


if __name__ == '__main__':
    sys.exit(main())
