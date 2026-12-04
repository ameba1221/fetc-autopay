#!/bin/sh
# Run every offline test. Nothing here touches the real site, a real card,
# LINE, or the network.
#   PE_PY      Python with requirements (default: payment-executor/.venv/bin/python)
#   HERMES_PY  Hermes' bundled Python (needed for the skill/plugin tests)
#   HERMES_AGENT  Hermes agent checkout containing hermes_bootstrap.py
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
PE_PY=${PE_PY:-$ROOT/payment-executor/.venv/bin/python}
status=0
# Tests always use the fixture config, never the owner's real one.
export PAYMENT_EXECUTOR_CONFIG="$ROOT/payment-executor/testdata/config.test.json"
echo "== payment-executor"
(cd "$ROOT/payment-executor" && "$PE_PY" -c "
import sys, unittest
sys.path[:0] = ['.', '$ROOT/skill/fetc-query/scripts']
r = unittest.TextTestRunner(verbosity=1).run(unittest.defaultTestLoader.discover('.', pattern='test_*.py'))
sys.exit(not r.wasSuccessful())") || status=1
echo "== setup wizard"
(cd "$ROOT" && "$PE_PY" -c "
import sys, unittest
r = unittest.TextTestRunner(verbosity=1).run(unittest.defaultTestLoader.discover('tools/tests', pattern='test_*.py'))
sys.exit(not r.wasSuccessful())") || status=1
if [ -n "${HERMES_PY:-}" ] && [ -n "${HERMES_AGENT:-}" ]; then
  echo "== skill + hermes plugin"
  (cd /tmp && "$HERMES_PY" -I -c "
import sys, unittest
sys.path.insert(0, '$HERMES_AGENT'); import hermes_bootstrap  # noqa
sys.path[:0] = ['$ROOT/skill/fetc-query/scripts', '$ROOT/payment-executor']
r = unittest.TextTestRunner(verbosity=1).run(unittest.defaultTestLoader.discover('$ROOT/skill/fetc-query/scripts/tests', pattern='test_*.py'))
sys.exit(not r.wasSuccessful())") || status=1
else
  echo "== skill tests skipped (set HERMES_PY and HERMES_AGENT)"
fi
exit $status
