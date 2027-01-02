#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

cameras="$package_dir/50-lenovo-yoga-slim-7-14q8y11-cameras.conf"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac16000/i2c-bus@1/camera@10"' "$cameras" ||
  fail "pickers hide the raw OV08X40 camera owned by the relay"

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
cmp -s "$pkgdir/usr/share/wireplumber/wireplumber.conf.d/50-lenovo-yoga-slim-7-14q8y11-cameras.conf" "$cameras" ||
  fail "package() installs 50-lenovo-yoga-slim-7-14q8y11-cameras.conf"
[[ -s "$pkgdir/usr/share/doc/lenovo-yoga-slim-7-14q8y11-support/README.md" ]] ||
  fail "package() installs README.md"

switch="$package_dir/lenovo-yoga-slim-7-14q8y11-camera-switch"
cmp -s "$pkgdir/usr/lib/lenovo-yoga-slim-7-14q8y11-support/lenovo-yoga-slim-7-14q8y11-camera-switch" "$switch" &&
  [[ -x "$pkgdir/usr/lib/lenovo-yoga-slim-7-14q8y11-support/lenovo-yoga-slim-7-14q8y11-camera-switch" ]] ||
  fail "package() installs the camera switch follower"
exec_start=$(sed -n 's/^ExecStart=//p' "$pkgdir/usr/lib/systemd/system/lenovo-yoga-slim-7-14q8y11-camera-switch.service")
[[ -x "$pkgdir$exec_start" ]] || fail "the service starts the installed follower"
grep -q 'ATTR{name}=="ov08x40 \*".*SYSTEMD_WANTS}+="lenovo-yoga-slim-7-14q8y11-camera-switch.service"' \
  "$pkgdir/usr/lib/udev/rules.d/70-lenovo-yoga-slim-7-14q8y11-camera-switch.rules" ||
  fail "the udev rule starts the follower with the OV08X40"

python3 - "$switch" <<'PY' || fail "the follower blocks and frees the camera"
import importlib.machinery, importlib.util, sys

sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader("camera_switch", sys.argv[1])
module = importlib.util.module_from_spec(importlib.util.spec_from_loader("camera_switch", loader))
loader.exec_module(module)

sensor, writes = [0], []


def put(value):
    sensor[0] = value
    writes.append(value)


def step(blocked, last):
    return module.follow(blocked, last, lambda: sensor[0], put)


sensor[0] = 1
last = step(False, None)
assert sensor == [0], "an open switch clears bars left behind at the start"
last = step(True, last)
assert sensor == [1], "an engaged switch blocks"
sensor[0] = 0
last = step(True, last)
assert sensor == [1], "a reset control is set again"
count = len(writes)
last = step(True, last)
assert len(writes) == count, "nothing is written while nothing changes"
last = step(False, last)
assert sensor == [0], "an open switch frees the camera"
sensor[0] = 3
step(False, last)
assert sensor == [3], "a pattern set on purpose is left alone while open"
PY

echo "ok - Lenovo Yoga Slim 7 14Q8Y11 camera plumbing, privacy switch, and shared Qualcomm relay dependency"
