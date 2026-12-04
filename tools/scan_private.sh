#!/bin/sh
# Scan the repo for personal values before publishing.
# The pattern list lives OUTSIDE the repo (one literal per line), default:
#   ~/.config/fetc-autopay/private-patterns.txt
# Prints file:line for every hit, never the matched value. Exit 1 if any hit.
set -eu
PATTERNS=${1:-$HOME/.config/fetc-autopay/private-patterns.txt}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
[ -s "$PATTERNS" ] || { echo "pattern file missing: $PATTERNS" >&2; exit 2; }
hits=$(cd "$ROOT" && git ls-files -co --exclude-standard -z | xargs -0 grep -I -n -F -f "$PATTERNS" -o 2>/dev/null | cut -d: -f1,2 || true)
if [ -n "$hits" ]; then
  echo "$hits"
  echo "--- $(echo "$hits" | wc -l | tr -d ' ') hit(s) in $(echo "$hits" | cut -d: -f1 | sort -u | wc -l | tr -d ' ') file(s)" >&2
  exit 1
fi
echo "clean"
