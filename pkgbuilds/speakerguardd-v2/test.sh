#!/bin/bash
# speakerguardd-v2: Omarchy's gate for the older speaker daemons.
# test_legacy_gate.py, with a stub for upstream's speakerguardd-gate. The
# PKGBUILD's check() sets SPEAKERGUARDD_SESSION_DIR to the pinned upstream
# packaging/session, and the suite then runs against the real gate as well.
set -euo pipefail
cd "$(dirname "$0")"
out=$(python3 -m unittest test_legacy_gate 2>&1) || { printf '%s\n' "$out"; exit 1; }
printf '%s\n' "$out"
# A suite that ran no test checked nothing.
grep -Eq '^Ran [1-9][0-9]* tests? in' <<<"$out"
