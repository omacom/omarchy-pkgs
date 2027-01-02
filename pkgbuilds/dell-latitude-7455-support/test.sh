#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

cameras="$package_dir/50-latitude-7455-cameras.conf"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac16000/i2c-bus@1/camera@10"' "$cameras" ||
  fail "pickers hide the raw OV02E10 camera owned by the relay"

# package() smoke test and the shared camera relay dependency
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
cmp -s "$pkgdir/usr/share/wireplumber/wireplumber.conf.d/50-latitude-7455-cameras.conf" "$cameras" ||
  fail "package() installs 50-latitude-7455-cameras.conf"

echo "ok - Dell Latitude 7455 camera plumbing"
