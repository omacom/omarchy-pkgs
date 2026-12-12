#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
reader="$package_dir/surface-laptop-7-battery-info"
command="$package_dir/surface-laptop-7-battery"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

# A static-information response in SAM's layout (struct spwr_bix): 204 cycles,
# 63830 and 59780 mWh, with a serial number that must not be published.
python - "$scratch/bix" <<'EOF_PY'
import struct, sys

fields = [0, 63830, 59780, 1, 11380, 0, 0, 204, 1000, 0xFFFFFFFF, 0xFFFFFFFF, 1000, 1000, 10, 10]
bix = struct.pack("<B15I21s11s5s21s", 0, *fields, b"1271364010", b"SERIAL0042", b"LION", b"SMP")
open(sys.argv[1], "wb").write(bix)
open(sys.argv[1] + ".short", "wb").write(bix[:-1])
open(sys.argv[1] + ".mah", "wb").write(struct.pack("<B15I21s11s5s21s", 0, 1, *fields[1:], b"M", b"S", b"LION", b"SMP"))
EOF_PY

printf 'microsoft,romulus15\0qcom,x1e80100\0' >"$scratch/romulus15"
printf 'microsoft,romulus13\0qcom,x1e80100\0' >"$scratch/romulus13"
printf 'microsoft,denali\0qcom,x1e80100\0' >"$scratch/other-surface"

read_pack() {
  SL7_BATTERY_COMPATIBLE="$scratch/$1" SL7_BATTERY_RESPONSE="$scratch/$2" \
    SL7_BATTERY_OUT="$scratch/out/$3" python "$reader"
}

read_pack romulus15 bix battery || fail "a full response is read"
grep -qx 'cycle_count=204' "$scratch/out/battery" || fail "the cycle count is published"
grep -qx 'full_charge_capacity_mwh=59780' "$scratch/out/battery" || fail "capacities in mWh are published"
grep -qx 'maker=SMP' "$scratch/out/battery" || fail "the pack's maker is published"
! grep -q 'SERIAL0042' "$scratch/out/battery" || fail "the serial number is not published"

if read_pack romulus15 bix.short short 2>/dev/null; then
  fail "a response of the wrong length is rejected"
fi
[[ ! -e $scratch/out/short ]] || fail "a rejected response leaves no output"

read_pack romulus15 bix.mah mah || fail "a response in mAh is read"
! grep -q capacity "$scratch/out/mah" || fail "capacities in mAh are not published as mWh"

read_pack romulus13 bix romulus13-out || fail "the 13.8\" is read"
grep -qx 'cycle_count=204' "$scratch/out/romulus13-out" || fail "the 13.8\" cycle count is published"

read_pack other-surface bix other || fail "another laptop is left alone without an error"
[[ ! -e $scratch/out/other ]] || fail "nothing is read on another laptop"

for unit in service timer; do
  f="$package_dir/surface-laptop-7-battery-info.$unit"
  for model in romulus13 romulus15; do
    grep -qx "ConditionFirmware=|device-tree-compatible(microsoft,$model)" "$f" ||
      fail "the battery $unit runs on the Surface Laptop 7 ($model)"
  done
  (( $(grep -c '^ConditionFirmware=' "$f") == 2 )) || fail "the battery $unit runs on no other machine"
done

# The command, on a fixture battery at 66% with a 75/80 limit.
mkdir -p "$scratch/sysfs"
echo 59780000 >"$scratch/sysfs/energy_full"
echo 63830000 >"$scratch/sysfs/energy_full_design"
echo 39455000 >"$scratch/sysfs/energy_now"
echo Discharging >"$scratch/sysfs/status"
echo 75 >"$scratch/sysfs/charge_control_start_threshold"
echo 80 >"$scratch/sysfs/charge_control_end_threshold"

report=$(SL7_BATTERY_OUT="$scratch/out/battery" SL7_BATTERY_SYSFS="$scratch/sysfs" bash "$command")
[[ $report == *'Charge          66% (Discharging)'* ]] || fail "the charge is rounded from the energy counters"
[[ $report == *'Health          94% of design (59.78 of 63.83 Wh)'* ]] || fail "health is full charge against design"
[[ $report == *'Cycles          204'* ]] || fail "the cycle count comes from the controller's reading"

report=$(SL7_BATTERY_OUT="$scratch/out/none" SL7_BATTERY_SYSFS="$scratch/sysfs" bash "$command")
[[ $report == *'not read yet'* && $report == *'Charge limit    start below 75%, stop at 80%'* ]] ||
  fail "without a reading the command still reports what Linux knows"

# The front camera relay.
bash -n "$package_dir/surface-laptop-7-camera-gain" || fail "the camera gain helper has valid syntax"
mkdir -p "$scratch/v4l/v4l-subdev3" "$scratch/v4l/v4l-subdev7"
echo 'ov02c10 12-0036' >"$scratch/v4l/v4l-subdev3/name"
echo 'vd55g0 11-0010' >"$scratch/v4l/v4l-subdev7/name"
printf '#!/bin/sh\necho "$@" >>"%s/ctl.log"\n' "$scratch" >"$scratch/v4l2-ctl"
chmod +x "$scratch/v4l2-ctl"
SL7_CAMERA_SYSFS="$scratch/v4l" SL7_CAMERA_V4L2_CTL="$scratch/v4l2-ctl" sh "$package_dir/surface-laptop-7-camera-gain" 2048
[[ $(<"$scratch/ctl.log") == '-d /dev/v4l-subdev3 -c digital_gain=2048' ]] ||
  fail "only the OV02C10 gets the digital gain"
mkdir -p "$scratch/none"
SL7_CAMERA_SYSFS="$scratch/none" SL7_CAMERA_V4L2_CTL=false sh "$package_dir/surface-laptop-7-camera-gain" ||
  fail "the gain helper leaves a machine without the sensor alone"

dropin="$package_dir/v4l2-relayd-surface-laptop-7.service.conf"
for model in romulus13 romulus15; do
  grep -qx "ConditionFirmware=|device-tree-compatible(microsoft,$model)" "$dropin" ||
    fail "the relay runs on the Surface Laptop 7 ($model)"
done
(( $(grep -c '^ConditionFirmware=' "$dropin") == 2 )) || fail "the relay runs on no other machine"
grep -qx 'DeviceAllow=char-dma_heap rw' "$dropin" || fail "the software ISP can allocate its buffers"
! grep -q '^DeviceAllow=$' "$dropin" || fail "the relay keeps its own device list"

relay="$package_dir/v4l2-relayd-surface-laptop-7.conf"
(
  source "$relay"
  [[ $VIDEOSRC == 'libcamerasrc camera-name=/base/soc@0/cci@ac16000/i2c-bus@1/camera@36 '* ]] ||
    fail "the relay opens the front camera by its device tree path"
  [[ $VIDEOSRC == *"width=${WIDTH},height=${HEIGHT}"* ]] || fail "the relay's source and output sizes agree"
  [[ $CARD_LABEL == 'Front Camera' ]] || fail "the relay fills the Front Camera device"
)
grep -q 'card_label="Front Camera"' "$package_dir/surface-laptop-7-camera-modprobe.conf" ||
  fail "the loopback device is the one the relay fills"
# The loopback device, when the module did not create it.
loopback="$package_dir/surface-laptop-7-camera-loopback"
sh -n "$loopback" || fail "the loopback helper has valid syntax"
grep -qx 'ExecStartPre=+/usr/lib/microsoft-surface-laptop-7-support/surface-laptop-7-camera-loopback' "$dropin" ||
  fail "the relay asks for its loopback device before it starts, outside its sandbox"
grep -qx 'DeviceAllow=/dev/v4l2loopback rw' "$dropin" || fail "the relay's device list lets the helper reach the module's control device"
mkdir -p "$scratch/loop/sys/video40" "$scratch/loop/sys/video50" "$scratch/loop/dev"
cat >"$scratch/loop/ctl" <<'EOF_CTL'
#!/bin/sh
printf '%s\n' "$*" >>"$(dirname "$0")/calls"
EOF_CTL
chmod +x "$scratch/loop/ctl"
run_loopback() {
  SL7_CAMERA_LOOPBACK_SYSFS="$scratch/loop/sys" SL7_CAMERA_LOOPBACK_DEV="$scratch/loop/dev" \
    SL7_CAMERA_LOOPBACK_CTL="$scratch/loop/ctl" sh "$loopback"
}
echo 'Someone Else' >"$scratch/loop/sys/video40/name"
echo 'Front Camera' >"$scratch/loop/sys/video50/name"
run_loopback
[[ ! -e $scratch/loop/calls ]] || fail "the loopback helper leaves an existing Front Camera alone"
rm "$scratch/loop/sys/video50/name"
run_loopback
[[ $(<"$scratch/loop/calls") == 'add -n Front Camera -x 1 -b 4 50' ]] ||
  fail "the loopback helper adds Front Camera as video50 when another module user left it out"
: >"$scratch/loop/calls"; : >"$scratch/loop/dev/video50"
run_loopback
[[ $(<"$scratch/loop/calls") == 'add -n Front Camera -x 1 -b 4' ]] ||
  fail "the loopback helper takes a free number when video50 belongs to something else"
grep -q 'blackLevel: 4096' "$package_dir/ov02c10.yaml" || fail "the tuning gives the sensor's black level"

cameras="$package_dir/50-surface-laptop-7-cameras.conf"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac16000/i2c-bus@1/camera@36"' "$cameras" ||
  fail "pickers don't offer the camera the relay owns"
grep -q 'device.bus-path = "platform-acb7000.isp"' "$cameras" || fail "pickers don't offer the raw camera nodes"

# The camera guard.
guard="$package_dir/surface-laptop-7-camera-guard"
bash -n "$guard" || fail "the camera guard has valid syntax"
grep -q '^unit=v4l2-relayd@surface-laptop-7.service$' "$guard" || fail "the guard watches the relay the package enables"
for error in 'Failed to start streaming' 'allocation failure'; do
  grep -qF "*\"$error\"*" "$guard" || fail "the guard restarts the relay on \"$error\""
done
unit="$package_dir/surface-laptop-7-camera-guard.service"
for model in romulus13 romulus15; do
  grep -qx "ConditionFirmware=|device-tree-compatible(microsoft,$model)" "$unit" ||
    fail "the camera guard runs on the Surface Laptop 7 ($model)"
done
(( $(grep -c '^ConditionFirmware=' "$unit") == 2 )) || fail "the camera guard runs on no other machine"
grep -qx 'ExecStart=/usr/lib/microsoft-surface-laptop-7-support/surface-laptop-7-camera-guard' "$unit" ||
  fail "the camera guard unit runs the installed script"
grep -qx 'ExecCondition=/usr/lib/microsoft-surface-laptop-7-support/surface-laptop-7-camera-guard --needed' "$unit" ||
  fail "the camera guard stands down once libcamera 0.8.0 is installed"

# USB and QMP PHY runtime PM udev rule.
usb_rules="$package_dir/60-surface-laptop-7-usb-runtime-pm.rules"
if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$usb_rules" >/dev/null || fail "the USB runtime-PM rule parses"
fi
grep -Fq 'ATTR{[dmi/id]sys_vendor}=="Microsoft Corporation"' "$usb_rules" ||
  fail "the USB runtime-PM rule is guarded on Microsoft Corporation"
grep -Fq 'ATTR{[dmi/id]board_name}=="Microsoft Surface Laptop, 7th Edition"' "$usb_rules" ||
  fail "the USB runtime-PM rule is guarded on Surface Laptop 7"
grep -Fq 'ATTR{[dmi/id]product_sku}=="Surface_Laptop_7th_Edition_2036|Surface_Laptop_7th_Edition_For_Business_2036", GOTO="sl7_usb_pm_apply"' "$usb_rules" ||
  fail "only the two 13.8-inch Snapdragon SKUs opt in to USB runtime PM"
awk '
  /^GOTO="sl7_usb_pm_end"$/ { skip = NR }
  /^LABEL="sl7_usb_pm_apply"$/ { inside = (skip && skip < NR) }
  /^LABEL="sl7_usb_pm_end"$/ { inside = 0 }
  /ATTR[{]power\// && !inside { exit 1 }
' "$usb_rules" || fail "unmatched systems skip every power setting"
grep -q 'DRIVER=="dwc3-qcom".*ATTR{power/control}="auto", ATTR{power/autosuspend_delay_ms}="200"' "$usb_rules" ||
  fail "the USB runtime-PM rule enables runtime PM on dwc3-qcom"
grep -q 'DRIVER=="xhci-hcd|qcom-qmp-combo-phy|qcom-qmp-usb-phy".*ATTR{power/control}="auto"' "$usb_rules" ||
  fail "the USB runtime-PM rule enables runtime PM on xhci-hcd and QMP PHYs"

# Superwhisper sleep helper and service.
sw_helper="$package_dir/surface-laptop-7-superwhisper-sleep"
bash -n "$sw_helper" || fail "the Superwhisper sleep helper has valid syntax"
sw_unit="$package_dir/surface-laptop-7-superwhisper-sleep.service"
for model in romulus13 romulus15; do
  grep -qx "ConditionFirmware=|device-tree-compatible(microsoft,$model)" "$sw_unit" ||
    fail "the Superwhisper sleep unit runs on the Surface Laptop 7 ($model)"
done
(( $(grep -c '^ConditionFirmware=' "$sw_unit") == 2 )) ||
  fail "the Superwhisper sleep unit runs on no other machine"
grep -qx 'Before=sleep.target' "$sw_unit" ||
  fail "the Superwhisper sleep unit runs before sleep.target freezes user.slice"
grep -qx 'StopWhenUnneeded=yes' "$sw_unit" ||
  fail "the Superwhisper sleep unit stops after resume"
grep -qx 'ExecStopPost=/usr/lib/microsoft-surface-laptop-7-support/surface-laptop-7-superwhisper-sleep post' "$sw_unit" ||
  fail "the Superwhisper sleep unit uses ExecStopPost so recovery runs even after a timed-out start"
grep -qx 'TimeoutStartSec=60' "$sw_unit" ||
  fail "the Superwhisper sleep unit gives enough headroom for stopping Superwhisper and waiting for capture close"

mkdir -p "$scratch/sw/asound/card0/pcm3c/sub0" "$scratch/sw/asound/card1/pcm0c/sub0"
printf 'X1E80100Romulus\n' >"$scratch/sw/asound/card0/id"
printf 'state: RUNNING\n' >"$scratch/sw/asound/card0/pcm3c/sub0/status"
printf 'USBMic\n' >"$scratch/sw/asound/card1/id"
printf 'state: RUNNING\n' >"$scratch/sw/asound/card1/pcm0c/sub0/status"
cat >"$scratch/sw/loginctl" <<'EOF_LOGIN'
#!/bin/sh
printf '1000 alice no active\n1001 bob no active\n'
EOF_LOGIN
cat >"$scratch/sw/systemctl" <<EOF_SYS
#!/bin/bash
printf '%s\n' "\$*" >>"$scratch/sw/calls"
case "\$*" in
  "--machine=alice@.host --user is-active --quiet superwhisper.service") exit 0 ;;
  "--machine=bob@.host --user is-active --quiet superwhisper.service") exit 3 ;;
  "--machine=alice@.host --user stop superwhisper.service")
    printf 'closed\n' >"$scratch/sw/asound/card0/pcm3c/sub0/status"
    exit 0 ;;
  *) exit 0 ;;
esac
EOF_SYS
chmod +x "$scratch/sw/loginctl" "$scratch/sw/systemctl"

# Pre-seed an existing user from an interrupted prior pre run; it must be preserved.
printf 'carol\n' >"$scratch/sw/users"

# With an unrelated USB mic still RUNNING on card1, a long tick would hang if
# capture_running didn't scope to the internal X1E80100 card.
SL7_SW_STATE="$scratch/sw/users" SL7_SW_LOGINCTL="$scratch/sw/loginctl" \
  SL7_SW_SYSTEMCTL="$scratch/sw/systemctl" SL7_SW_ASOUND="$scratch/sw/asound" \
  SL7_SW_TICK=5 SL7_SW_MAX_WAIT=2 bash "$sw_helper" pre ||
  fail "the Superwhisper sleep helper pre phase succeeds without waiting on unrelated USB mics"
grep -qx 'alice' "$scratch/sw/users" ||
  fail "active superwhisper.service user is recorded"
grep -qx 'carol' "$scratch/sw/users" ||
  fail "previously recorded user from an interrupted pre run is preserved"
! grep -qx 'bob' "$scratch/sw/users" ||
  fail "inactive superwhisper.service user is not recorded"
grep -qx -- '--machine=alice@.host --user stop superwhisper.service' "$scratch/sw/calls" ||
  fail "active superwhisper.service is stopped before sleep"
! grep -q -- '--machine=bob@.host --user stop' "$scratch/sw/calls" ||
  fail "inactive superwhisper.service is left alone"

SL7_SW_STATE="$scratch/sw/users" SL7_SW_LOGINCTL="$scratch/sw/loginctl" \
  SL7_SW_SYSTEMCTL="$scratch/sw/systemctl" SL7_SW_ASOUND="$scratch/sw/asound" \
  bash "$sw_helper" post ||
  fail "the Superwhisper sleep helper post phase succeeds"
[[ ! -e $scratch/sw/users ]] || fail "the Superwhisper state file is cleared on post"
grep -qx -- '--machine=alice@.host --user start superwhisper.service' "$scratch/sw/calls" ||
  fail "stopped superwhisper.service is restarted on resume"
grep -qx -- '--machine=carol@.host --user start superwhisper.service' "$scratch/sw/calls" ||
  fail "preserved user from prior interrupted pre run is also restarted on resume"

echo "ok - Surface Laptop 7 battery reader, command, front camera relay, guard, USB PM and sleep helper"
