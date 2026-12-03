#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
extractor="$package_dir/extract-ath12k-board.py"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

python_bin=$(command -v python3 || command -v python)
sha256_bin() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@" | cut -d' ' -f1
  else
    shasum -a 256 "$@" | cut -d' ' -f1
  fi
}

# Build a board-2.bin container with two named records, in the ath12k layout.
"$python_bin" - "$scratch/board-2.bin" <<'EOF'
import struct, sys

def ie(kind, payload):
    return struct.pack("<II", kind, len(payload)) + payload + b"\0" * (-len(payload) % 4)

def board(name, data):
    return ie(0, ie(0, name.encode()) + ie(1, data))

content = b"QCA-ATH12K-BOARD\0mmm" + board("bus=pci,other", b"other-board-data") + board("bus=pci,wanted", b"wanted-board-data!")
open(sys.argv[1], "wb").write(content)
EOF

wanted_sha=$(printf 'wanted-board-data!' | sha256_bin)
"$python_bin" "$extractor" --expected-bytes 18 --expected-sha256 "$wanted_sha" \
  "$scratch/board-2.bin" "bus=pci,wanted" "$scratch/board.bin" ||
  fail "the named board record is extracted"
[[ $(<"$scratch/board.bin") == "wanted-board-data!" ]] ||
  fail "the extracted board record is unmodified"

if "$python_bin" "$extractor" --expected-bytes 18 --expected-sha256 "$(printf x | sha256_bin)" \
  "$scratch/board-2.bin" "bus=pci,wanted" "$scratch/wrong.bin" 2>/dev/null; then
  fail "a record with an unexpected checksum is rejected"
fi
[[ ! -e $scratch/wrong.bin ]] || fail "a rejected record leaves no output"

if "$python_bin" "$extractor" --expected-bytes 16 --expected-sha256 "$wanted_sha" \
  "$scratch/board-2.bin" "bus=pci,missing" "$scratch/missing.bin" 2>/dev/null; then
  fail "a missing record is rejected"
fi

source "$package_dir/PKGBUILD"
[[ $_board_record == *"subsystem-device=3378,qmi-chip-id=2,qmi-board-id=255" ]] ||
  fail "the package selects the reference board record"
[[ " ${options[*]} " == *" !strip "* ]] ||
  fail "the ELF board data is packaged without stripping"
[[ " ${arch[*]} " == " aarch64 " && " ${groups[*]} " == *" omarchy-platform-qualcomm "* ]] ||
  fail "the package is tagged Qualcomm-only for aarch64"
grep -q "^_audioreach_commit=b4c1510fe6686ab8053715a02c34bec875ca5c6c$" "$package_dir/PKGBUILD" ||
  fail "the topology builds from pinned AudioReach source"
(( ${#source[@]} == ${#sha256sums[@]} )) || fail "every source has a checksum"

# Verify every local source file checksum matches PKGBUILD.
for i in "${!source[@]}"; do
  src="${source[$i]}"
  [[ $src == *"::"* ]] && continue
  actual=$(sha256_bin "$package_dir/$src")
  [[ $actual == "${sha256sums[$i]}" ]] || fail "checksum mismatch for $src ($actual != ${sha256sums[$i]})"
done

# Audio: the card profile points at the shipped verb and speaker sequences.
grep -q 'File "/Qualcomm/surface-pro-12th-edition/HiFi.conf"' "$package_dir/GLYMUR-Microsoft-Surface-Pro-12.conf" ||
  fail "the card profile points at the shipped HiFi verb"
for name in WSAInit.conf SpeakerSeq.conf; do
  grep -rq "/Qualcomm/surface-pro-12th-edition/$name" "$package_dir"/*.conf ||
    fail "the profile includes the shipped $name"
done

# Board list names the SOCCP pair and both USB4 router images.
listed=$(sed 's/#.*//; s/[[:space:]]//g; /^$/d' "$package_dir/qcom-firmware-extract-provided.list")
[[ $listed == $'qcom/glymur/microsoft/surface-pro-12th-edition/soccp.mbn\nqcom/glymur/microsoft/surface-pro-12th-edition/soccp_dtb.mbn\nqcom/glymur/surface-pro-12th-edition/usb4-router-legacy.bin\nqcom/glymur/surface-pro-12th-edition/usb4-router-v2.bin' ]] ||
  fail "the extractor's board list names the SOCCP pair and the two router images"

# USB4 router images: found by their load records and pinned hashes.
router="$package_dir/surface-pro-12th-edition-usb4-firmware"
"$python_bin" -I - "$router" <<'PY' || fail "the router image is found only with its pinned hash"
import hashlib, importlib.machinery, importlib.util, struct, sys
loader = importlib.machinery.SourceFileLoader('router', sys.argv[1])
router = importlib.util.module_from_spec(importlib.util.spec_from_loader('router', loader))
loader.exec_module(router)

def record(address, words):
    return struct.pack('<II', address, len(words)) + b''.join(struct.pack('<I', w) for w in words)

image = record(0, [1, 2, 3]) + record(0x8000, [4, 5])
wanted = router.Image('test.bin', hashlib.sha256(image).hexdigest(), len(image), 'test port')
driver = b'MZ' + b'\xff' * 30 + image + b'\xff' * 12
assert router.find_image(driver, wanted) == image
assert router.find_image(b'\xff' * 4 + driver, wanted) == image
other = record(0, [1, 2, 9]) + record(0x8000, [4, 5])
assert router.find_image(b'\xff' * 32 + other, wanted) is None
PY

bash -n "$package_dir/surface-pro-12th-edition-iptsd-sleep" || fail "iptsd sleep hook has valid bash syntax"

echo "ok - microsoft-surface-pro-12th-edition-support"
