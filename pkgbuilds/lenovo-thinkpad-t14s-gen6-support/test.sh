#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

cameras="$package_dir/50-lenovo-thinkpad-t14s-gen6-cameras.conf"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac16000/i2c-bus@1/camera@36"' "$cameras" ||
  fail "pickers hide the raw OV02C10 camera owned by the relay"
grep -q 'device.bus-path = "platform-acb7000.isp"' "$cameras" ||
  fail "pickers hide the raw X1E CAMSS capture nodes"

pkgdir="$scratch/pkg"
(
  cd "$package_dir"
  # shellcheck source=/dev/null
  source ./PKGBUILD
  [[ " ${arch[*]} " == " aarch64 " && " ${groups[*]} " == *" omarchy-platform-qualcomm "* ]] ||
    fail "the package is tagged Qualcomm-only for aarch64"
  package
  printf '%s\n' "${depends[@]}" >"$scratch/depends"
)
grep -qx 'qualcomm-camera-relay' "$scratch/depends" ||
  fail "package() declares dependency on qualcomm-camera-relay"
cmp -s "$pkgdir/usr/share/wireplumber/wireplumber.conf.d/50-lenovo-thinkpad-t14s-gen6-cameras.conf" "$cameras" ||
  fail "package() installs 50-lenovo-thinkpad-t14s-gen6-cameras.conf"
[[ -s "$pkgdir/usr/share/doc/lenovo-thinkpad-t14s-gen6-support/README.md" ]] ||
  fail "package() installs README.md"

echo "ok - Lenovo ThinkPad T14s Gen 6 camera plumbing and shared Qualcomm relay dependency"
