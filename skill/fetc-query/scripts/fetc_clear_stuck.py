#!/usr/bin/env python3
"""Delete stuck FETC payments so they never block the next run (owner's rule).

Stuck = needs_review; an approval / CVV window that expired (deadline passed,
not mid-action in starting/finishing); or any unfinished payment not updated
for STALE_HOURS.
Whether the bill was really paid is decided by the next fresh site query, not
by keeping the row. Every deletion is preceded by a full DB backup.

Usage: fetc_clear_stuck.py [--dry-run]
"""
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

PRIVATE = Path.home() / 'Library/Application Support/PaymentExecutor'
STALE_HOURS = 24
# Grace after a deadline so a tap landing right at expiry is not raced.
EXPIRY_GRACE_MS = 60 * 1000


def stuck_ids(c, now_ms):
    cutoff = now_ms - STALE_HOURS * 3600 * 1000
    return [r[0] for r in c.execute(
        "SELECT id FROM payments WHERE state='needs_review' "
        "OR (state NOT IN ('paid','cancelled') AND updated_at < ?) "
        "OR (state NOT IN ('paid','cancelled','starting','finishing') "
        "    AND deadline IS NOT NULL AND deadline < ?)",
        (cutoff, now_ms - EXPIRY_GRACE_MS))]


def clear(private=PRIVATE, now_ms=None, dry_run=False, touch_waits=True):
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    db = private / 'live-bills.sqlite3'
    waits_db = private / 'hermes-bridge/waiting.sqlite3'
    state_file = private / 'live-worker-state.json'
    if not db.exists():  # fresh install: nothing to clear; do not create the file
        return {'stuck': []} if dry_run else {'deleted': []}
    with closing(sqlite3.connect(db, timeout=10)) as c:
        has_payments = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='payments'").fetchone()
        ids = stuck_ids(c, now_ms) if has_payments else []
        if dry_run:
            return {'stuck': ids}
        if not ids:
            return {'deleted': []}
        stamp = time.strftime('%Y%m%d-%H%M%S')
        backup = private / 'backups' / ('auto-clear-stuck-' + stamp)
        backup.mkdir(parents=True, exist_ok=False)
        with closing(sqlite3.connect(backup / 'live-bills.sqlite3')) as b:
            c.backup(b)
        if waits_db.exists():
            with closing(sqlite3.connect(waits_db)) as w, closing(sqlite3.connect(backup / 'waiting.sqlite3')) as b:
                w.backup(b)
        if state_file.exists():
            (backup / 'live-worker-state.json').write_bytes(state_file.read_bytes())
        c.execute('PRAGMA foreign_keys=ON')
        with c:
            for pid in ids:
                for table in ('card_form_claims', 'observed_bills', 'live_bindings', 'payments'):
                    c.execute('DELETE FROM %s WHERE id=?' % table, (pid,))
    if touch_waits and waits_db.exists():
        with closing(sqlite3.connect(waits_db, timeout=10)) as w, w:
            for wid, record in w.execute('SELECT id, record FROM waits').fetchall():
                try:
                    if json.loads(record).get('payment_id') in ids:
                        w.execute('DELETE FROM waits WHERE id=?', (wid,))
                except ValueError:
                    pass
    if state_file.exists():
        try:
            state = json.loads(state_file.read_text())
        except ValueError:
            state = None
        if isinstance(state, dict) and any(pid in state for pid in ids):
            for pid in ids:
                state.pop(pid, None)
            tmp = state_file.with_suffix('.tmp')
            tmp.write_text(json.dumps(state))
            os.replace(tmp, state_file)
    return {'deleted': ids, 'backup': str(backup)}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    print(json.dumps(clear(dry_run='--dry-run' in argv)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
