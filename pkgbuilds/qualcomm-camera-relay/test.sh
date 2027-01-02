#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

grep -qx 'options v4l2loopback video_nr=50 card_label="Front Camera" exclusive_caps=1 max_buffers=4' \
  "$package_dir/qualcomm-camera-relay-modprobe.conf" ||
  fail "modprobe config defines the Front Camera loopback device at /dev/video50"
grep -qx 'v4l2loopback' "$package_dir/qualcomm-camera-relay-modules-load.conf" ||
  fail "v4l2loopback is loaded at boot"

rules="$package_dir/70-qualcomm-camera-relay.rules"
if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$rules" >/dev/null ||
    fail "udev rules pass udevadm verify"
fi
[[ $(sed '/^[[:space:]]*#/d; /^[[:space:]]*$/d' "$rules") == 'SUBSYSTEM=="dma_heap", KERNEL=="system", TAG+="uaccess"' ]] ||
  fail "udev grants uaccess on the system dma_heap only"

wp="$package_dir/50-qualcomm-camera-relay.conf"
if ! grep -q '^monitor\.v4l2\.rules = \[' "$wp" ||
  ! grep -q 'device.bus-path = "platform-acb6000.isp"' "$wp" ||
  ! grep -q 'device.disabled = true' "$wp"; then
  fail "WirePlumber monitor.v4l2.rules disables the raw Glymur CAMSS nodes"
fi

pkgdir="$scratch/pkg"
(
  cd "$package_dir"
  # shellcheck source=PKGBUILD
  source ./PKGBUILD
  [[ " ${arch[*]} " == " aarch64 " && " ${groups[*]} " == *" omarchy-platform-qualcomm "* ]] ||
    fail "package is tagged Qualcomm-only for aarch64"
  (( ${#source[@]} == ${#sha256sums[@]} )) || fail "every source has a checksum"
  package
)

cmp -s "$pkgdir/usr/lib/modprobe.d/qualcomm-camera-relay.conf" \
  "$package_dir/qualcomm-camera-relay-modprobe.conf" ||
  fail "package() installs modprobe.d/qualcomm-camera-relay.conf"
cmp -s "$pkgdir/usr/lib/modules-load.d/qualcomm-camera-relay.conf" \
  "$package_dir/qualcomm-camera-relay-modules-load.conf" ||
  fail "package() installs modules-load.d/qualcomm-camera-relay.conf"
cmp -s "$pkgdir/usr/lib/udev/rules.d/70-qualcomm-camera-relay.rules" "$rules" ||
  fail "package() installs 70-qualcomm-camera-relay.rules"
cmp -s "$pkgdir/usr/share/wireplumber/wireplumber.conf.d/50-qualcomm-camera-relay.conf" "$wp" ||
  fail "package() installs 50-qualcomm-camera-relay.conf"
cmp -s "$pkgdir/usr/share/wireplumber/scripts/monitors/v4l2/omarchy-camera-relay.lua" \
  "$package_dir/omarchy-camera-relay.lua" || fail "package() installs the loopback discovery hook"
if command -v lua >/dev/null; then
  XDG_RUNTIME_DIR="$scratch" lua "$package_dir/tests/relay.lua" \
    "$pkgdir/usr/share/wireplumber/scripts/monitors/v4l2/omarchy-camera-relay.lua"
fi
cmp -s "$pkgdir/usr/share/doc/qualcomm-camera-relay/README.md" \
  "$package_dir/README.package.md" ||
  fail "package() installs README.md"
cmp -s "$pkgdir/usr/share/licenses/qualcomm-camera-relay/LICENSE" \
  "$package_dir/LICENSE" ||
  fail "package() installs LICENSE"

echo "ok - Qualcomm camera relay modprobe, modules-load, dma_heap udev rule, CAMSS WirePlumber rule, and package layout"
