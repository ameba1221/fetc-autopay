"""Owner settings for the skill scripts: the same site_config.py / config.json
the payment executor uses (see payment-executor/site_config.py).

Installed: loads ~/Library/Application Support/PaymentExecutor/app/site_config.py
(trusted: owned by the user, not group/world writable). Development and tests:
an importable site_config on sys.path is used instead.
"""
import importlib.util
import os
import stat
from pathlib import Path

PRIVATE = Path.home() / 'Library/Application Support/PaymentExecutor'
_module = None


def module():
    global _module
    if _module is None:
        try:
            import site_config as found  # repo checkout / tests
        except ImportError:
            path = PRIVATE / 'app/site_config.py'
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise RuntimeError('untrusted_site_config_code')
            spec = importlib.util.spec_from_file_location('fetc_site_config', path)
            found = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(found)
        _module = found
    return _module


def load():
    return module().load()
