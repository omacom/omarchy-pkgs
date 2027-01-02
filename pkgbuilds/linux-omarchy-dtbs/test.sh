#!/usr/bin/bash
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
fw=$scratch/firmware
router=$fw/qcom/glymur
updates=$fw/updates/qcom/glymur
mkdir -p "$router" "$updates"
sed -e "s|/proc/device-tree/compatible|$scratch/compatible|g" \
    -e "s|/usr/lib/firmware|$fw|g" \
    "$here/61-omarchy-zenbook-a16-usb4.conf" > "$scratch/config"

modinfo() {
  [[ $* == '-k test -F filename thunderbolt_qcom' ]] || return 1
  echo "$driver"
}

check_config() {
  local KERNELVERSION=test driver=$1
  local -a MODULES=(existing) FILES=(existing)
  source "$scratch/config"
  [[ ${MODULES[*]} == "$2" && ${FILES[*]} == "$3" ]] || {
    declare -p MODULES FILES >&2
    exit 1
  }
}

printf 'asus,zenbook-a16-ux3607oa-other\0qcom,glymur\0' > "$scratch/compatible"
check_config /test.ko existing existing

printf 'asus,zenbook-a16-ux3607oa\0qcom,glymur\0' > "$scratch/compatible"
# Older firmware packages have neither router image. Only DTB fallbacks exist.
touch "$router"/{usb4.bin,usb4_v2.bin}.xz
check_config /test.ko 'existing thunderbolt_qcom' "existing $router/usb4.bin.xz $router/usb4_v2.bin.xz"

touch "$router/usb4.bin" "$router/usb4_v2.bin.zst" "$updates/usb4_v2.bin.zst"
check_config '(builtin)' existing "existing $router/usb4.bin $updates/usb4_v2.bin.zst"
touch "$updates/usb4.bin" "$router/usb4_v2.bin"
check_config /test.ko 'existing thunderbolt_qcom' "existing $updates/usb4.bin $router/usb4_v2.bin"
# A missing fallback should be reported by mkinitcpio instead of silently skipped.
mv "$router" "$scratch/saved"
mv "$updates" "$scratch/saved-updates"
check_config /test.ko 'existing thunderbolt_qcom' "existing $router/usb4.bin.xz $router/usb4_v2.bin.xz"
echo 'ok - Zenbook A16 early USB4 driver and router firmware selection'
