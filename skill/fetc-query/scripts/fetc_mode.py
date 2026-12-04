"""Which flow this install runs: 'query' (查詢＋LINE 通知) or 'query_and_pay'.

Stored in ~/.config/fetc-autopay/settings.json (override with
FETC_SETTINGS_FILE), next to owner.json, because a query-only install has no
PaymentExecutor folder. Missing, unreadable or unknown values mean 'query':
a broken setting never makes the system try to pay.

This is a flow switch, not a security boundary: paying still needs the card,
the owner's LINE button, the CVV and the bank app approval.

    python3 fetc_mode.py        -> {"mode": "query"} or {"mode": "query_and_pay"}
"""
import json
import os
import sys
import tempfile
from pathlib import Path

QUERY = 'query'
QUERY_AND_PAY = 'query_and_pay'
MODES = (QUERY, QUERY_AND_PAY)
DEFAULT_PATH = Path.home() / '.config' / 'fetc-autopay' / 'settings.json'


def settings_path():
    value = os.environ.get('FETC_SETTINGS_FILE')
    return Path(value) if value else DEFAULT_PATH


def load_settings(path=None):
    try:
        data = json.loads(Path(path or settings_path()).read_text('utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_mode(path=None):
    mode = load_settings(path).get('mode')
    return mode if mode in MODES else QUERY


def pays(path=None):
    return load_mode(path) == QUERY_AND_PAY


def save_settings(updates, path=None):
    """Merge updates into settings.json; written atomically, mode 600 in a 700 folder."""
    if 'mode' in updates and updates['mode'] not in MODES:
        raise ValueError('unknown_mode')
    path = Path(path or settings_path())
    data = load_settings(path)
    data.update(updates)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.settings-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.write('\n')
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


if __name__ == '__main__':
    print(json.dumps({'mode': load_mode()}))
    sys.exit(0)
