"""Owner id (身分證字號／統一編號) used only to fill the FETC car-query form.

Kept OUTSIDE the skill folder, in a private file only the owner can read:
    ~/.config/fetc-autopay/owner.json   {"owner_cin": "..."}   mode 600
(override the path with FETC_OWNER_FILE). The AI never reads this file; only
fetc_car_form.py loads it and fills it into the page locally.

This keeps the id out of anything that is shared, synced or committed together
with the skill. It is not a defence against a program that already runs as the
same macOS user: such a program can read any of the owner's files.
"""
import json
import os
import re
import stat
import tempfile
from pathlib import Path

DEFAULT_PATH = Path.home() / '.config' / 'fetc-autopay' / 'owner.json'
# 身分證／新式居留證: letter + 1/2/8/9 + 8 digits. 統一編號: 8 digits.
CIN = re.compile(r'[A-Z][1289][0-9]{8}|[0-9]{8}')


class OwnerFileError(Exception):
    pass


def owner_path():
    value = os.environ.get('FETC_OWNER_FILE')
    return Path(value) if value else DEFAULT_PATH


def valid_cin(value):
    return isinstance(value, str) and CIN.fullmatch(value) is not None


def load_owner_cin(path=None):
    path = Path(path) if path else owner_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise OwnerFileError('owner_file_missing') from None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise OwnerFileError('owner_file_insecure')
    try:
        data = json.loads(path.read_text('utf-8'))
    except (OSError, ValueError):
        raise OwnerFileError('owner_file_unreadable') from None
    cin = data.get('owner_cin') if isinstance(data, dict) else None
    if not valid_cin(cin):
        raise OwnerFileError('owner_cin_invalid')
    return cin


def save_owner_cin(cin, path=None):
    """Write the id atomically with mode 600 in a 700 directory."""
    cin = (cin or '').strip().upper()
    if not valid_cin(cin):
        raise OwnerFileError('owner_cin_invalid')
    path = Path(path) if path else owner_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.owner-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump({'owner_cin': cin}, out)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path
