"""Loader for the installed PaymentExecutor Chrome worker.

The worker implementation lives in the PaymentExecutor application directory
so the CVV service and Hermes run the exact same code. Nothing here is a
second copy of it.
"""
import importlib.util
import os
import pathlib
import stat

PRIVATE = pathlib.Path.home() / 'Library/Application Support/PaymentExecutor'


def load_worker_module():
    path = PRIVATE / 'app' / 'chrome_worker.py'
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022):
        raise RuntimeError('untrusted_worker_code')
    spec = importlib.util.spec_from_file_location('paymentexecutor_chrome_worker', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ChromeWorker = load_worker_module().ChromeWorker
