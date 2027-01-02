#!/bin/bash
# aurora-speaker-upgrade: Omarchy boot policy gate and notice checks.
set -euo pipefail
cd "$(dirname "$0")"
out=$(python3 -B -m unittest test_omarchy_boot_gate 2>&1) || { printf '%s\n' "$out"; exit 1; }
printf '%s\n' "$out"
# A suite that ran no test checked nothing.
grep -Eq '^Ran [1-9][0-9]* tests? in' <<<"$out"
