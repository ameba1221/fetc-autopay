#!/usr/bin/env python3
"""Run a one-shot re-query cron job NOW, then remove it so the scheduler's
fallback slot never runs it a second time.

Usage: fetc_start_requery.py JOB_ID   (started detached by CronHandoff)

Measured on 2026-11-24: a manual `hermes cron run` does not count toward the
job's repeat=1, so without the removal the scheduler fires it again later. If
the manual run did not actually execute, the job is kept and the scheduler's
fallback slot ('in 5m') still runs it.
"""
import re
import subprocess
import sys
from pathlib import Path

LAUNCHER = Path.home() / '.local/share/hermes-agent/.hermes/bin/hermes'


def main(argv=None, run=subprocess.run):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or not re.fullmatch(r'[0-9a-f]{6,64}', argv[0]):
        sys.exit(__doc__)
    job = argv[0]
    result = run([str(LAUNCHER), 'cron', 'run', job], capture_output=True, text=True, timeout=1800)
    if 'Ran now:' in (result.stdout or ''):
        run([str(LAUNCHER), 'cron', 'remove', job], capture_output=True, text=True, timeout=120)
        return 0
    return 1


if __name__ == '__main__':
    sys.exit(main())
