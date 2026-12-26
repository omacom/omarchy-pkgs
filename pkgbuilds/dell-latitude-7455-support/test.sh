#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

grep -q 'card_label="Front Camera"' "$package_dir/latitude-7455-camera-modprobe.conf" ||
  fail "the loopback device is labelled Front Camera"
grep -q 'video_nr=42' "$package_dir/latitude-7455-camera-modprobe.conf" ||
  fail "the loopback device is video42"
grep -q 'exclusive_caps=1' "$package_dir/latitude-7455-camera-modprobe.conf" ||
  fail "the loopback device uses exclusive_caps=1"
grep -qx 'v4l2loopback' "$package_dir/latitude-7455-camera-modules-load.conf" ||
  fail "v4l2loopback is loaded at boot"

cameras="$package_dir/50-latitude-7455-cameras.conf"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac16000/i2c-bus@1/camera@10"' "$cameras" ||
  fail "pickers hide the raw OV02E10 camera owned by the relay"
grep -q 'device.bus-path = "platform-acb7000.isp"' "$cameras" ||
  fail "pickers hide the raw CAMSS nodes"

rules="$package_dir/70-latitude-7455-camera.rules"
if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$rules" >/dev/null ||
    fail "the camera udev rules pass udevadm verify"
fi
grep -qx 'SUBSYSTEM=="dma_heap", KERNEL=="system", TAG+="uaccess"' "$rules" ||
  fail "udev grants uaccess on the system dma_heap"

echo "ok - Dell Latitude 7455 camera plumbing"
