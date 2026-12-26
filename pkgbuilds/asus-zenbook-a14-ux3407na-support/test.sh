#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

cameras="$package_dir/50-zenbook-a14-ux3407na-cameras.conf"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac15000/i2c-bus@0/camera@24"' "$cameras" ||
  fail "pickers hide the monochrome HM1092 IR camera"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac16000/i2c-bus@1/camera@36"' "$cameras" ||
  fail "pickers hide the raw OV02C10 camera owned by the relay"

soft_volume="$package_dir/60-zenbook-a14-ux3407na-soft-volume.conf"
grep -q 'api.alsa.card.longname = "ASUSTeKCOMPUTERINC.-ZenbookA14UX3407NA-1.0-UX3407NA"' "$soft_volume" ||
  fail "soft-volume rule matches the Zenbook A14 UX3407NA sound card"
grep -q 'api.alsa.soft-mixer = true' "$soft_volume" ||
  fail "soft-volume rule enables api.alsa.soft-mixer"

rules="$package_dir/70-zenbook-a14-ux3407na-camera.rules"
usb="$package_dir/91-zenbook-a14-ux3407na-usb-a.rules"
if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$rules" "$usb" >/dev/null ||
    fail "the camera and USB rules pass udevadm verify"
fi
grep -q 'KERNEL=="ir:flash\*".*ATTR{brightness}="0"' "$rules" ||
  fail "udev keeps the IR emitter off on probe"

# package() smoke test & shared Glymur/camera dependencies
pkgdir="$scratch/pkg"
(
  cd "$package_dir"
  # shellcheck source=/dev/null
  source ./PKGBUILD
  package
  printf '%s\n' "${depends[@]}" >"$scratch/depends"
)
grep -qx 'qualcomm-camera-relay' "$scratch/depends" ||
  fail "package() declares dependency on qualcomm-camera-relay"
grep -qx 'qualcomm-glymur-power' "$scratch/depends" ||
  fail "package() declares dependency on qualcomm-glymur-power"
cmp -s "$pkgdir/usr/share/wireplumber/wireplumber.conf.d/50-zenbook-a14-ux3407na-cameras.conf" "$cameras" ||
  fail "package() installs 50-zenbook-a14-ux3407na-cameras.conf"
cmp -s "$pkgdir/usr/share/wireplumber/wireplumber.conf.d/60-zenbook-a14-ux3407na-soft-volume.conf" "$soft_volume" ||
  fail "package() installs 60-zenbook-a14-ux3407na-soft-volume.conf"
cmp -s "$pkgdir/usr/lib/udev/rules.d/70-zenbook-a14-ux3407na-camera.rules" "$rules" ||
  fail "package() installs 70-zenbook-a14-ux3407na-camera.rules"
cmp -s "$pkgdir/usr/lib/udev/rules.d/91-zenbook-a14-ux3407na-usb-a.rules" "$usb" ||
  fail "package() installs the USB-A override after the shared power rule"

echo "ok - ASUS Zenbook A14 UX3407NA IR/sensor plumbing and shared Qualcomm dependencies"
