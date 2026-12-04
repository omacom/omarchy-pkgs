#!/bin/bash
# Package-local test: static checks that fail loudly on broken wiring.
set -euo pipefail
cd "$(dirname "$0")"

fail() { echo "FAIL: $1" >&2; exit 1; }

grep -q "speakerguardd" PKGBUILD || fail "PKGBUILD missing speakerguardd dependency"
grep -q "pkgrel=3" PKGBUILD || fail "pkgrel not bumped (expected 3)"
grep -q "usr/lib/omarchy-mlx" PKGBUILD || fail "PKGBUILD missing venv layout"
if grep -nE "snapshot_download|hf_download|curl|wget" PKGBUILD >/dev/null; then
  fail "model download must live in omarchy-voice-models.sh, not package()"
fi
grep -q "usr/lib/systemd/user/omarchy-voice.service" PKGBUILD || fail "unit not a user unit"
grep -q "voice-models.env" omarchy-voice || fail "entry missing env wiring"
grep -q 'VENV/bin/python' omarchy-voice || fail "entry missing venv exec"
if grep -q "'SKIP'" PKGBUILD; then fail "SKIP checksums are not allowed"; fi

python3 - <<'PY'
import hashlib, re, sys
p = open("PKGBUILD").read()
sums = re.findall(r"[0-9a-f]{64}", re.search(r"sha256sums=\(([^)]*)\)", p).group(1))
names = ["omarchy-voice", "omarchy-voice.service", "omarchy-voice-models.sh",
         "omarchy-voice-models.env", "omarchy-mac-ml.install"]
assert len(sums) == len(names) == 5, f"expected 5 sources+sums, got {len(sums)}"
for n, s in zip(names, sums):
    have = hashlib.sha256(open(n, "rb").read()).hexdigest()
    assert have == s, f"checksum mismatch for {n}"
print("checksums verified")
PY

echo "omarchy-mac-ml test.sh: all checks passed"
