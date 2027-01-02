#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

usb4_conf="$package_dir/60-asus-zenbook-a14-ux3407na-usb4.conf"
bash -n "$usb4_conf" || fail "USB4 mkinitcpio drop-in has valid bash syntax"

# Stub modinfo returning a loadable module path.
stub_bin="$scratch/bin"
mkdir -p "$stub_bin"
cat >"$stub_bin/modinfo" <<'EOF'
#!/bin/bash
if [[ ${STUB_MODINFO_RESULT:-module} == module ]]; then
  echo "/usr/lib/modules/7.3.8-41-omarchy/kernel/drivers/thunderbolt/thunderbolt_qcom.ko.zst"
else
  echo "(builtin)"
fi
EOF
chmod +x "$stub_bin/modinfo"

# Firmware fixtures: updates/ beats packaged for the same suffix; plain beats .zst beats .xz.
fw_root="$scratch/fw"
mkdir -p "$fw_root/updates/qcom/glymur" "$fw_root/qcom/glymur"
printf 'u0' >"$fw_root/updates/qcom/glymur/usb4.bin"
printf 'p0' >"$fw_root/qcom/glymur/usb4.bin"
printf 'p1' >"$fw_root/qcom/glymur/usb4_v2.bin.zst"

compat_a14="$scratch/compat-a14"
printf 'asus,zenbook-a14-ux3407na\0qcom,glymur\0' >"$compat_a14"

compat_other="$scratch/compat-other"
printf 'qcom,x1e80100-crd\0qcom,x1e80100\0' >"$compat_other"

# 1. Matching UX3407NA adds thunderbolt_qcom and both router firmware images.
MODULES=()
FILES=()
PATH="$stub_bin:$PATH" \
  OMARCHY_ZENBOOK_A14_COMPATIBLE_FILE="$compat_a14" \
  OMARCHY_ZENBOOK_A14_FIRMWARE_ROOT="$fw_root" \
  source "$usb4_conf"
[[ ${#MODULES[@]} -eq 1 && ${MODULES[0]} == thunderbolt_qcom ]] ||
  fail "UX3407NA drop-in adds thunderbolt_qcom to MODULES (${MODULES[*]:-empty})"
[[ ${#FILES[@]} -eq 2 ]] ||
  fail "UX3407NA drop-in adds both router firmware images (${#FILES[@]})"
[[ ${FILES[0]} == "$fw_root/updates/qcom/glymur/usb4.bin" ]] ||
  fail "UX3407NA drop-in prefers updates/ over same-suffix packaged usb4.bin (${FILES[0]})"
[[ ${FILES[1]} == "$fw_root/qcom/glymur/usb4_v2.bin.zst" ]] ||
  fail "UX3407NA drop-in selects packaged compressed usb4_v2.bin.zst (${FILES[1]})"

# 2. Mixed suffix order: packaged plain beats updates/ .zst; packaged .zst beats updates/ .xz.
fw_mixed="$scratch/fw-mixed"
mkdir -p "$fw_mixed/updates/qcom/glymur" "$fw_mixed/qcom/glymur"
printf 'u0-xz' >"$fw_mixed/updates/qcom/glymur/usb4.bin.xz"
printf 'p0-zst' >"$fw_mixed/qcom/glymur/usb4.bin.zst"
printf 'u1-zst' >"$fw_mixed/updates/qcom/glymur/usb4_v2.bin.zst"
printf 'p1-plain' >"$fw_mixed/qcom/glymur/usb4_v2.bin"
MODULES=()
FILES=()
STUB_MODINFO_RESULT=builtin \
  PATH="$stub_bin:$PATH" \
  OMARCHY_ZENBOOK_A14_COMPATIBLE_FILE="$compat_a14" \
  OMARCHY_ZENBOOK_A14_FIRMWARE_ROOT="$fw_mixed" \
  source "$usb4_conf"
[[ ${#MODULES[@]} -eq 0 ]] ||
  fail "built-in thunderbolt_qcom is omitted from MODULES (${MODULES[*]})"
[[ ${#FILES[@]} -eq 2 ]] ||
  fail "mixed-suffix fixtures add both router images (${#FILES[@]})"
[[ ${FILES[0]} == "$fw_mixed/qcom/glymur/usb4.bin.zst" ]] ||
  fail "packaged .zst beats updates/ .xz (${FILES[0]})"
[[ ${FILES[1]} == "$fw_mixed/qcom/glymur/usb4_v2.bin" ]] ||
  fail "packaged plain beats updates/ .zst (${FILES[1]})"

# 3. Non-UX3407NA board leaves MODULES and FILES untouched.
MODULES=()
FILES=()
PATH="$stub_bin:$PATH" \
  OMARCHY_ZENBOOK_A14_COMPATIBLE_FILE="$compat_other" \
  OMARCHY_ZENBOOK_A14_FIRMWARE_ROOT="$fw_root" \
  source "$usb4_conf"
[[ ${#MODULES[@]} -eq 0 && ${#FILES[@]} -eq 0 ]] ||
  fail "non-UX3407NA board leaves MODULES and FILES empty"

# 4. Missing router firmware files on UX3407NA still add thunderbolt_qcom cleanly.
fw_missing="$scratch/fw-missing"
mkdir -p "$fw_missing"
MODULES=()
FILES=()
PATH="$stub_bin:$PATH" \
  OMARCHY_ZENBOOK_A14_COMPATIBLE_FILE="$compat_a14" \
  OMARCHY_ZENBOOK_A14_FIRMWARE_ROOT="$fw_missing" \
  source "$usb4_conf"
[[ ${#MODULES[@]} -eq 1 && ${MODULES[0]} == thunderbolt_qcom ]] ||
  fail "missing firmware still adds thunderbolt_qcom (${MODULES[*]:-empty})"
[[ ${#FILES[@]} -eq 0 ]] ||
  fail "missing firmware leaves FILES empty (${FILES[*]:-empty})"

echo "ok - linux-omarchy-dtbs UX3407NA USB4 mkinitcpio drop-in"
