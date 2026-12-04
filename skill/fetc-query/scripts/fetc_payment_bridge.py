"""Shared helpers between the Hermes side and the local PaymentExecutor.

PaymentExecutor remains the payment authority. No card numbers, CVV, OTP,
vault keys or browser secrets are accepted here.
"""
import importlib.util
import os
import stat
from pathlib import Path

PRIVATE = Path.home() / 'Library/Application Support/PaymentExecutor'


class Blocked(Exception):
    pass


def load_executor_module():
    """Load the installed local executor, never a vault or a copied payment engine."""
    path = PRIVATE / 'app/executor.py'
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise Blocked('untrusted_executor_code')
    spec = importlib.util.spec_from_file_location('fetc_existing_executor', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Blocked('unsafe_bridge_directory')
    return path
