#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

# Gain helper
bash -n "$package_dir/zenbook-a16-camera-gain" || fail "the camera gain helper has valid syntax"
mkdir -p "$scratch/v4l/v4l-subdev3" "$scratch/v4l/v4l-subdev7"
echo 'ov02c10 27-0036' >"$scratch/v4l/v4l-subdev3/name"
echo 'hm1092 24-0024' >"$scratch/v4l/v4l-subdev7/name"
printf '#!/bin/sh\necho "$@" >>"%s/ctl.log"\n' "$scratch" >"$scratch/v4l2-ctl"
chmod +x "$scratch/v4l2-ctl"
ZA16_CAMERA_SYSFS="$scratch/v4l" ZA16_CAMERA_V4L2_CTL="$scratch/v4l2-ctl" sh "$package_dir/zenbook-a16-camera-gain" 2048
[[ $(<"$scratch/ctl.log") == '-d /dev/v4l-subdev3 -c digital_gain=2048' ]] ||
  fail "only the OV02C10 gets the digital gain"
mkdir -p "$scratch/none"
ZA16_CAMERA_SYSFS="$scratch/none" ZA16_CAMERA_V4L2_CTL=false sh "$package_dir/zenbook-a16-camera-gain" ||
  fail "the gain helper leaves a machine without the sensor alone"

# Relay drop-in
dropin="$package_dir/v4l2-relayd-zenbook-a16.service.conf"
grep -qx 'ConditionFirmware=|device-tree-compatible(asus,zenbook-a16-ux3607oa)' "$dropin" ||
  fail "the relay runs on the ASUS Zenbook A16"
(( $(grep -c '^ConditionFirmware=' "$dropin") == 1 )) || fail "the relay runs on no other machine"
grep -qx 'DeviceAllow=char-dma_heap rw' "$dropin" || fail "the software ISP can allocate its buffers"
grep -qx 'Environment=LIBCAMERA_IPA_CONFIG_PATH=/usr/share/asus-zenbook-a16-support/libcamera/ipa' "$dropin" || fail "the relay loads the package-private sensor tuning files"
! grep -q '^DeviceAllow=$' "$dropin" || fail "the relay keeps its own device list"

# Relay pipeline config
relay="$package_dir/v4l2-relayd-zenbook-a16.conf"
(
  source "$relay"
  [[ $VIDEOSRC == 'libcamerasrc camera-name=/base/soc@0/cci@ac16000/i2c-bus@1/camera@36 '* ]] ||
    fail "the relay opens the front camera by its device tree path"
  [[ $VIDEOSRC == *"width=${WIDTH},height=${HEIGHT}"* ]] || fail "the relay's source and output sizes agree"
  [[ $CARD_LABEL == 'Front Camera' ]] || fail "the relay fills the Front Camera device"
)
grep -q 'card_label="Front Camera"' "$package_dir/zenbook-a16-camera-modprobe.conf" ||
  fail "the loopback device is the one the relay fills"
grep -q 'blackLevel: 4096' "$package_dir/ov02c10.yaml" || fail "the OV02C10 tuning gives the sensor's black level"
grep -q 'blackLevel: 2048' "$package_dir/hm1092.yaml" || fail "the HM1092 tuning gives the sensor's black level"

# WirePlumber rules
cameras="$package_dir/50-zenbook-a16-cameras.conf"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac15000/i2c-bus@0/camera@24"' "$cameras" ||
  fail "pickers hide the HM1092 IR camera"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac16000/i2c-bus@1/camera@36"' "$cameras" ||
  fail "pickers hide the raw OV02C10 camera owned by the relay"
grep -q 'device.bus-path = "platform-acb6000.isp"' "$cameras" || fail "pickers hide the raw Glymur CAMSS nodes"

# Camera guard
guard="$package_dir/zenbook-a16-camera-guard"
bash -n "$guard" || fail "the camera guard has valid syntax"
grep -q '^unit=v4l2-relayd@zenbook-a16.service$' "$guard" || fail "the guard watches the relay the package enables"
for error in 'Failed to start streaming' 'allocation failure'; do
  grep -qF "*\"$error\"*" "$guard" || fail "the guard restarts the relay on \"$error\""
done
unit="$package_dir/zenbook-a16-camera-guard.service"
grep -qx 'ConditionFirmware=|device-tree-compatible(asus,zenbook-a16-ux3607oa)' "$unit" ||
  fail "the camera guard runs on the ASUS Zenbook A16"
(( $(grep -c '^ConditionFirmware=' "$unit") == 1 )) || fail "the camera guard runs on no other machine"
grep -qx 'ExecStart=/usr/lib/asus-zenbook-a16-support/zenbook-a16-camera-guard' "$unit" ||
  fail "the camera guard unit runs the installed script"
grep -qx 'ExecCondition=/usr/lib/asus-zenbook-a16-support/zenbook-a16-camera-guard --needed' "$unit" ||
  fail "the camera guard stands down once libcamera 0.8.0 is installed"

# Board-specific power management udev rules (devfreq + Realtek SD reader)
power_rules="$package_dir/90-asus-zenbook-a16-power.rules"
if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$power_rules" >/dev/null ||
    fail "the power rules pass udevadm verify"
fi
grep -qx 'ATTR{\[dmi/id\]board_name}=="UX3607OA", GOTO="zenbook_a16_power_start"' "$power_rules" ||
  fail "the power rules use a positive DMI guard for the ASUS Zenbook A16"
grep -qx 'GOTO="zenbook_a16_power_end"' "$power_rules" ||
  fail "the power rules skip non-matching machines"
awk '
  /\\$/ { sub(/\\$/, ""); buf = buf $0; next }
  { print buf $0; buf = "" }
' "$power_rules" >"$scratch/power.rules"
grep -q 'SUBSYSTEM=="devfreq", KERNEL=="ddr|ddr-qos|llcc",.*ATTR{polling_interval}="0"' "$scratch/power.rules" ||
  fail "the devfreq rule sets polling_interval=0"
awk '
  /^TEST=="\/run\/archiso\/bootmnt", GOTO="zenbook_a16_power_end"$/ { in_sd = 1; next }
  /^LABEL="zenbook_a16_power_end"$/ { in_sd = 0; next }
  in_sd && /SUBSYSTEM=="usb", ATTR\{idVendor\}=="0bda", ATTR\{idProduct\}=="0329",.*ATTR\{power\/control\}="auto", ATTR\{power\/autosuspend_delay_ms\}="200"/ { usb_reader = 1 }
  in_sd && /SUBSYSTEM=="scsi", ENV\{DEVTYPE\}=="scsi_device",.*ATTRS\{idVendor\}=="0bda", ATTRS\{idProduct\}=="0329",.*ATTR\{power\/control\}="auto", ATTR\{power\/autosuspend_delay_ms\}="200"/ { scsi_reader = 1 }
  in_sd && /SUBSYSTEM=="block", ENV\{DEVTYPE\}=="disk",.*ATTRS\{idVendor\}=="0bda", ATTRS\{idProduct\}=="0329",.*ATTR\{events_poll_msecs\}="15000"/ { block_reader = 1 }
  END { exit !(usb_reader && scsi_reader && block_reader) }
' "$scratch/power.rules" ||
  fail "the Realtek SD reader runtime PM rules sit inside the live-ISO skip"

# Board-specific USB-A runtime PM override (must sort after 90-qualcomm-glymur-power.rules)
usb_a_rules="$package_dir/95-asus-zenbook-a16-usb-a.rules"
[[ $(basename "$usb_a_rules") > "90-qualcomm-glymur-power.rules" ]] ||
  fail "the USB-A runtime PM override sorts after 90-qualcomm-glymur-power.rules"
if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$usb_a_rules" >/dev/null ||
    fail "the USB-A rules pass udevadm verify"
fi
grep -qx 'ATTR{\[dmi/id\]board_name}=="UX3607OA", GOTO="zenbook_a16_usb_a_start"' "$usb_a_rules" ||
  fail "the USB-A rules use a positive DMI guard for the ASUS Zenbook A16"
grep -qx 'GOTO="zenbook_a16_usb_a_end"' "$usb_a_rules" ||
  fail "the USB-A rules skip non-matching machines"
awk '
  /^[[:space:]]*#/ { next }
  /\\$/ { sub(/\\$/, ""); buf = buf $0; next }
  {
    line = buf $0
    buf = ""
    sub(/^[[:space:]]+/, "", line)
    if (line ~ /^LABEL[[:space:]]*=[[:space:]]*"zenbook_a16_usb_a_start"[[:space:]]*$/) {
      in_guard = 1
      next
    }
    if (in_guard && line ~ /(^|[[:space:],])(LABEL|GOTO)[[:space:]]*=[[:space:]]*e?"zenbook_a16_usb_a_end"([[:space:],]|$)/) {
      exit
    }
    if (in_guard) {
      print line
    }
  }
' "$usb_a_rules" >"$scratch/usb-a.rules"
grep -qE '^ACTION=="add\|bind\|change", SUBSYSTEM=="platform", KERNEL=="a400000\.usb\|fa3000\.phy\|fa5000\.phy",.*ATTR\{power/control\}="on"' "$scratch/usb-a.rules" ||
  fail "the USB-A rules keep a400000.usb and its QMP PHYs out of runtime suspend"
grep -qE '^ACTION=="add\|bind\|change", SUBSYSTEM=="platform", DRIVER=="xhci-hcd", KERNELS=="a400000\.usb",.*ATTR\{power/control\}="on"' "$scratch/usb-a.rules" ||
  fail "the USB-A rules keep the child xhci-hcd host out of runtime suspend"
grep -qE '^ACTION=="add\|bind\|change", SUBSYSTEM=="usb", ENV\{DEVTYPE\}=="usb_device", KERNEL=="usb\[0-9\]\*", KERNELS=="a400000\.usb",.*ATTR\{power/control\}="on"' "$scratch/usb-a.rules" ||
  fail "the USB-A rules keep the a400000.usb root hubs out of runtime suspend"

# Board-specific SoundWire sleep hook
sleep_hook="$package_dir/zenbook-a16-sleep"
bash -n "$sleep_hook" || fail "the sleep hook has valid syntax"

make_sleep_fixture() {
  local dir=$1 board=$2 sdw1_ctrl=${3:-on} sdw0_status=${4:-suspended}
  mkdir -p \
    "$dir/sys/class/dmi/id" \
    "$dir/sys/bus/platform/devices/6c80000.soundwire/power" \
    "$dir/sys/bus/platform/devices/6ca0000.soundwire/power" \
    "$dir/run"
  printf '%s\n' "$board" >"$dir/sys/class/dmi/id/board_name"
  printf 'on\n' >"$dir/sys/bus/platform/devices/6c80000.soundwire/power/control"
  printf '%s\n' "$sdw0_status" >"$dir/sys/bus/platform/devices/6c80000.soundwire/power/runtime_status"
  printf '%s\n' "$sdw1_ctrl" >"$dir/sys/bus/platform/devices/6ca0000.soundwire/power/control"
  printf 'suspended\n' >"$dir/sys/bus/platform/devices/6ca0000.soundwire/power/runtime_status"
}

run_sleep_hook() {
  local dir=$1
  shift
  ZA16_SLEEP_SYSFS="$dir/sys" \
    ZA16_SLEEP_RUN_DIR="$dir/run" \
    ZA16_SLEEP_SDW_POLL_S=0.01 \
    ZA16_SLEEP_SDW_MAX_POLLS=3 \
    bash "$sleep_hook" "$@"
}

# UX3607OA pre/post suspend with mixed SoundWire controls (6c80000 on, 6ca0000 auto)
f_a16="$scratch/sleep-a16"
make_sleep_fixture "$f_a16" UX3607OA auto suspended
run_sleep_hook "$f_a16" pre suspend
[[ $(<"$f_a16/sys/bus/platform/devices/6c80000.soundwire/power/control") == "auto" &&
   $(<"$f_a16/sys/bus/platform/devices/6ca0000.soundwire/power/control") == "auto" ]] ||
  fail "pre suspend sets 6c80000.soundwire to auto and preserves 6ca0000.soundwire auto"

# Repeated pre before post preserves saved SoundWire state
run_sleep_hook "$f_a16" pre suspend
run_sleep_hook "$f_a16" post suspend
[[ $(<"$f_a16/sys/bus/platform/devices/6c80000.soundwire/power/control") == "on" &&
   $(<"$f_a16/sys/bus/platform/devices/6ca0000.soundwire/power/control") == "auto" ]] ||
  fail "post resume restores only 6c80000.soundwire to on"

# SoundWire active timeout logs a warning and still completes cleanly
f_sdw_busy="$scratch/sleep-sdw-busy"
make_sleep_fixture "$f_sdw_busy" UX3607OA on active
sdw_warn=$(run_sleep_hook "$f_sdw_busy" pre hybrid-sleep 2>&1)
[[ $sdw_warn == *"SoundWire stayed active"* ]] ||
  fail "SoundWire timeout logs a warning to stderr"

# Post without prior pre is a safe no-op
f_post_only="$scratch/sleep-post-only"
make_sleep_fixture "$f_post_only" UX3607OA auto suspended
run_sleep_hook "$f_post_only" post suspend-then-hibernate
[[ $(<"$f_post_only/sys/bus/platform/devices/6ca0000.soundwire/power/control") == "auto" ]] ||
  fail "post without prior pre leaves SoundWire unchanged"

# No-op on hibernate and on other machines
f_other="$scratch/sleep-other"
make_sleep_fixture "$f_other" OTHER_BOARD
run_sleep_hook "$f_other" pre suspend
[[ $(<"$f_other/sys/bus/platform/devices/6c80000.soundwire/power/control") == "on" &&
   -z $(ls -A "$f_other/run") ]] ||
  fail "other machines are not modified by the sleep hook"

f_hib="$scratch/sleep-hib"
make_sleep_fixture "$f_hib" UX3607OA
run_sleep_hook "$f_hib" pre hibernate
[[ $(<"$f_hib/sys/bus/platform/devices/6c80000.soundwire/power/control") == "on" ]] ||
  fail "hibernate skips s2idle sleep hook"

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
[[ -f "$pkgdir/usr/lib/udev/rules.d/95-asus-zenbook-a16-usb-a.rules" ]] ||
  fail "package() installs 95-asus-zenbook-a16-usb-a.rules"

echo "ok - ASUS Zenbook A16 camera, SD/devfreq/USB-A/SoundWire plumbing, and shared Glymur power dependency"
