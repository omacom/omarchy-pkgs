#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

grep -q 'card_label="Front Camera"' "$package_dir/zenbook-a14-ux3407na-camera-modprobe.conf" ||
  fail "the loopback device is labelled Front Camera"
grep -q 'exclusive_caps=1' "$package_dir/zenbook-a14-ux3407na-camera-modprobe.conf" ||
  fail "the loopback device uses exclusive_caps=1"
grep -qx 'v4l2loopback' "$package_dir/zenbook-a14-ux3407na-camera-modules-load.conf" ||
  fail "v4l2loopback is loaded at boot"

cameras="$package_dir/50-zenbook-a14-ux3407na-cameras.conf"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac15000/i2c-bus@0/camera@24"' "$cameras" ||
  fail "pickers hide the monochrome HM1092 IR camera"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac16000/i2c-bus@1/camera@36"' "$cameras" ||
  fail "pickers hide the raw OV02C10 camera owned by the relay"
grep -q 'device.bus-path = "platform-acb6000.isp"' "$cameras" ||
  fail "pickers hide the raw Glymur CAMSS nodes"

rules="$package_dir/70-zenbook-a14-ux3407na-camera.rules"
if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$rules" >/dev/null ||
    fail "the camera udev rules pass udevadm verify"
fi
grep -qx 'SUBSYSTEM=="dma_heap", KERNEL=="system", TAG+="uaccess"' "$rules" ||
  fail "udev grants uaccess on the system dma_heap"
grep -q 'KERNEL=="ir:flash\*".*ATTR{brightness}="0"' "$rules" ||
  fail "udev keeps the IR emitter off on probe"

# package() smoke test & shared Glymur power dependency
pkgdir="$scratch/pkg"
(
  cd "$package_dir"
  # shellcheck source=/dev/null
  source ./PKGBUILD
  package
  printf '%s\n' "${depends[@]}" >"$scratch/depends"
)
grep -qx 'qualcomm-glymur-power' "$scratch/depends" ||
  fail "package() declares dependency on qualcomm-glymur-power"
cmp -s "$pkgdir/usr/lib/udev/rules.d/70-zenbook-a14-ux3407na-camera.rules" "$rules" ||
  fail "package() installs 70-zenbook-a14-ux3407na-camera.rules"

echo "ok - ASUS Zenbook A14 UX3407NA camera plumbing and shared Glymur power dependency"
