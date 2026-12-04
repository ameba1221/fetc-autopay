#!/bin/sh
# Build native-security (card vault + controlled card fill) from source.
# Usage: tools/build_native.sh [output-path]   (default: payment-executor/native/build/native-security)
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
SRC=$ROOT/payment-executor/native
OUT=${1:-$SRC/build/native-security}
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
cp "$SRC/NativeSecurity.swift" "$STAGE/main.swift"   # top-level entry point must be main.swift
cp "$SRC/FETCChromeFill.swift" "$SRC/SiteConfig.swift" "$SRC/NativeBindingTests.swift" "$STAGE/"
mkdir -p "$(dirname "$OUT")"
swiftc -O -o "$OUT" "$STAGE"/*.swift
chmod 700 "$OUT"
echo "built $OUT"
