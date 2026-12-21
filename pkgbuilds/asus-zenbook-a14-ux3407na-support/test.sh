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

power_rules="$package_dir/90-asus-zenbook-a14-ux3407na-power.rules"
if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$power_rules" >/dev/null ||
    fail "the power udev rules pass udevadm verify"
fi
grep -q 'ATTR{\[dmi/id\]sys_vendor}=="ASUS\*", ATTR{\[dmi/id\]board_name}=="UX3407NA\*"' "$power_rules" ||
  fail "power rules are positively DMI-guarded for UX3407NA"
grep -q 'TEST=="/run/archiso/bootmnt"' "$power_rules" ||
  fail "power rules skip live ISO sessions"
grep -q 'DRIVER=="dwc3-qcom"' "$power_rules" ||
  fail "power rules enable runtime PM on dwc3-qcom"
grep -q 'DRIVER=="xhci-hcd"' "$power_rules" ||
  fail "power rules enable runtime PM on xhci-hcd"
grep -q 'DRIVER=="qcom-qmp-combo-phy|qcom-qmp-usb-phy"' "$power_rules" ||
  fail "power rules enable runtime PM on QMP USB/combo PHYs"

# Sleep config
grep -qx 'MemorySleepMode=s2idle' "$package_dir/60-zenbook-a14-ux3407na-sleep.conf" ||
  fail "the sleep config selects s2idle"

# Sleep hook
sleep_hook="$package_dir/zenbook-a14-ux3407na-sleep"
bash -n "$sleep_hook" || fail "the sleep hook has valid syntax"

make_sleep_fixture() {
  local dir=$1 compat=$2 bt0=$3 bt1=${4:-}
  mkdir -p \
    "$dir/sys/firmware/devicetree/base" \
    "$dir/sys/bus/pci/devices/0004:00:00.0/power" \
    "$dir/sys/bus/pci/devices/0004:01:00.0/power" \
    "$dir/sys/bus/platform/devices/a400000.usb/power" \
    "$dir/sys/bus/platform/devices/a400000.usb/xhci-hcd.3.auto/power" \
    "$dir/sys/bus/platform/devices/a600000.usb/power" \
    "$dir/sys/bus/platform/devices/a600000.usb/xhci-hcd.5.auto/power" \
    "$dir/sys/bus/platform/devices/a800000.usb/power" \
    "$dir/sys/bus/platform/devices/a98000.serial/power" \
    "$dir/run"
  if [[ -n $compat ]]; then
    printf '%s\0qcom,glymur\0' "$compat" >"$dir/sys/firmware/devicetree/base/compatible"
  fi
  printf 'enabled\n' >"$dir/sys/bus/pci/devices/0004:00:00.0/power/wakeup"
  printf 'enabled\n' >"$dir/sys/bus/pci/devices/0004:01:00.0/power/wakeup"
  printf 'enabled\n' >"$dir/sys/bus/platform/devices/a400000.usb/power/wakeup"
  printf 'enabled\n' >"$dir/sys/bus/platform/devices/a400000.usb/xhci-hcd.3.auto/power/wakeup"
  printf 'disabled\n' >"$dir/sys/bus/platform/devices/a600000.usb/power/wakeup"
  printf 'enabled\n' >"$dir/sys/bus/platform/devices/a600000.usb/xhci-hcd.5.auto/power/wakeup"
  printf 'enabled\n' >"$dir/sys/bus/platform/devices/a800000.usb/power/wakeup"
  printf 'active\n' >"$dir/sys/bus/platform/devices/a98000.serial/power/runtime_status"
  printf '%s\n' "$bt0" >"$dir/bt_0"
  [[ -n $bt1 ]] && printf '%s\n' "$bt1" >"$dir/bt_1"
  cat >"$dir/rfkill" <<EOF
#!/bin/bash
if [[ \${1:-} == "-n" ]]; then
  if [[ \${LC_ALL:-} != "C" ]]; then
    echo "0 bluetooth localized_unblocked"
    exit 0
  fi
  echo "0 bluetooth \$(<"$dir/bt_0")"
  [[ -f "$dir/bt_1" ]] && echo "1 bluetooth \$(<"$dir/bt_1")"
  echo "2 wlan unblocked"
elif [[ \${1:-} == "block" ]]; then
  echo "blocked" >"$dir/bt_\$2"
  echo "suspended" >"$dir/sys/bus/platform/devices/a98000.serial/power/runtime_status"
  echo "block \$2" >>"$dir/rfkill.log"
elif [[ \${1:-} == "unblock" ]]; then
  echo "unblocked" >"$dir/bt_\$2"
  echo "active" >"$dir/sys/bus/platform/devices/a98000.serial/power/runtime_status"
  echo "unblock \$2" >>"$dir/rfkill.log"
fi
EOF
  chmod +x "$dir/rfkill"
}

run_sleep_hook() {
  local dir=$1
  shift
  ZA14_SLEEP_SYSFS="$dir/sys" \
    ZA14_SLEEP_RUN_DIR="$dir/run" \
    ZA14_SLEEP_RFKILL="$dir/rfkill" \
    ZA14_SLEEP_BT_WAIT_MS=100 \
    ZA14_SLEEP_BT_POLL_MS=10 \
    ZA14_SLEEP_BT_SETTLE=0 \
    bash "$sleep_hook" "$@"
}

# Pre/post suspend with mixed USB wakeup and mixed Bluetooth adapters (0 unblocked, 1 blocked)
f_a14="$scratch/sleep-a14"
make_sleep_fixture "$f_a14" asus,zenbook-a14-ux3407na unblocked blocked
run_sleep_hook "$f_a14" pre suspend
[[ $(<"$f_a14/sys/bus/pci/devices/0004:00:00.0/power/wakeup") == "disabled" &&
   $(<"$f_a14/sys/bus/pci/devices/0004:01:00.0/power/wakeup") == "disabled" ]] ||
  fail "pre suspend disables PCIe4 Wi-Fi root port and endpoint wakeup"
[[ $(<"$f_a14/sys/bus/platform/devices/a400000.usb/power/wakeup") == "disabled" &&
   $(<"$f_a14/sys/bus/platform/devices/a400000.usb/xhci-hcd.3.auto/power/wakeup") == "disabled" &&
   $(<"$f_a14/sys/bus/platform/devices/a600000.usb/power/wakeup") == "disabled" &&
   $(<"$f_a14/sys/bus/platform/devices/a600000.usb/xhci-hcd.5.auto/power/wakeup") == "disabled" &&
   $(<"$f_a14/sys/bus/platform/devices/a800000.usb/power/wakeup") == "disabled" ]] ||
  fail "pre suspend disables USB wakeup across all three controllers and child xhci-hcd devices"
[[ $(<"$f_a14/bt_0") == "blocked" && $(<"$f_a14/bt_1") == "blocked" ]] ||
  fail "pre suspend soft-blocks unblocked BT adapter 0 while leaving adapter 1 blocked"
[[ $(<"$f_a14/rfkill.log") == "block 0" ]] ||
  fail "pre suspend invokes rfkill block only on unblocked BT adapter 0"

# Repeated pre before post (e.g. failed suspend retry) preserves original saved state
run_sleep_hook "$f_a14" pre suspend
run_sleep_hook "$f_a14" post suspend
[[ $(<"$f_a14/sys/bus/pci/devices/0004:00:00.0/power/wakeup") == "disabled" &&
   $(<"$f_a14/sys/bus/pci/devices/0004:01:00.0/power/wakeup") == "disabled" ]] ||
  fail "post resume keeps PCIe4 Wi-Fi wakeup disabled"
[[ $(<"$f_a14/sys/bus/platform/devices/a400000.usb/power/wakeup") == "enabled" &&
   $(<"$f_a14/sys/bus/platform/devices/a400000.usb/xhci-hcd.3.auto/power/wakeup") == "enabled" &&
   $(<"$f_a14/sys/bus/platform/devices/a600000.usb/power/wakeup") == "disabled" &&
   $(<"$f_a14/sys/bus/platform/devices/a600000.usb/xhci-hcd.5.auto/power/wakeup") == "enabled" &&
   $(<"$f_a14/sys/bus/platform/devices/a800000.usb/power/wakeup") == "enabled" ]] ||
  fail "post resume restores only previously enabled USB and child xhci-hcd wakeups"
[[ $(<"$f_a14/bt_0") == "unblocked" && $(<"$f_a14/bt_1") == "blocked" ]] ||
  fail "post resume restores only previously unblocked BT adapter 0"
[[ -z $(ls -A "$f_a14/run") ]] ||
  fail "post resume cleans up runtime state files"

# Unplugged child xhci-hcd device during sleep does not fail post_resume
f_unplug="$scratch/sleep-unplug"
make_sleep_fixture "$f_unplug" asus,zenbook-a14-ux3407na blocked
run_sleep_hook "$f_unplug" pre suspend
rm -rf "$f_unplug/sys/bus/platform/devices/a600000.usb/xhci-hcd.5.auto"
run_sleep_hook "$f_unplug" post suspend
[[ $(<"$f_unplug/sys/bus/platform/devices/a400000.usb/xhci-hcd.3.auto/power/wakeup") == "enabled" &&
   -z $(ls -A "$f_unplug/run") ]] ||
  fail "post resume tolerates a child xhci-hcd device removed while suspended"

# Respect already-blocked Bluetooth
f_bt_off="$scratch/sleep-bt-off"
make_sleep_fixture "$f_bt_off" asus,zenbook-a14-ux3407na blocked
run_sleep_hook "$f_bt_off" pre suspend
run_sleep_hook "$f_bt_off" post suspend
[[ $(<"$f_bt_off/bt_0") == "blocked" && ! -e $f_bt_off/rfkill.log ]] ||
  fail "already-blocked Bluetooth is left untouched across suspend/resume"

# Hybrid-sleep and suspend-then-hibernate are handled
f_hybrid="$scratch/sleep-hybrid"
make_sleep_fixture "$f_hybrid" asus,zenbook-a14-ux3407na unblocked
run_sleep_hook "$f_hybrid" pre hybrid-sleep
[[ $(<"$f_hybrid/sys/bus/platform/devices/a400000.usb/power/wakeup") == "disabled" &&
   $(<"$f_hybrid/bt_0") == "blocked" ]] ||
  fail "hybrid-sleep runs pre_suspend"
run_sleep_hook "$f_hybrid" post suspend-then-hibernate
[[ $(<"$f_hybrid/sys/bus/platform/devices/a400000.usb/power/wakeup") == "enabled" &&
   $(<"$f_hybrid/bt_0") == "unblocked" ]] ||
  fail "suspend-then-hibernate runs post_resume"

# Non-matching board is left untouched
f_other="$scratch/sleep-other"
make_sleep_fixture "$f_other" asus,zenbook-a16-ux3607oa unblocked
run_sleep_hook "$f_other" pre suspend
[[ $(<"$f_other/sys/bus/pci/devices/0004:00:00.0/power/wakeup") == "enabled" &&
   $(<"$f_other/sys/bus/platform/devices/a400000.usb/power/wakeup") == "enabled" &&
   $(<"$f_other/bt_0") == "unblocked" && ! -e $f_other/rfkill.log &&
   -z $(ls -A "$f_other/run") ]] ||
  fail "non-UX3407NA boards are left untouched"

# Missing compatible file is a safe no-op
f_no_dt="$scratch/sleep-no-dt"
make_sleep_fixture "$f_no_dt" "" unblocked
run_sleep_hook "$f_no_dt" pre suspend
[[ $(<"$f_no_dt/sys/bus/platform/devices/a400000.usb/power/wakeup") == "enabled" &&
   $(<"$f_no_dt/bt_0") == "unblocked" && -z $(ls -A "$f_no_dt/run") ]] ||
  fail "machines without a device tree are left untouched"

# Hibernate skips s2idle hook
f_hib="$scratch/sleep-hib"
make_sleep_fixture "$f_hib" asus,zenbook-a14-ux3407na unblocked
run_sleep_hook "$f_hib" pre hibernate
[[ $(<"$f_hib/sys/bus/pci/devices/0004:00:00.0/power/wakeup") == "enabled" &&
   $(<"$f_hib/sys/bus/platform/devices/a400000.usb/power/wakeup") == "enabled" &&
   $(<"$f_hib/bt_0") == "unblocked" && -z $(ls -A "$f_hib/run") ]] ||
  fail "hibernate skips s2idle sleep hook"

# package() smoke test
pkgdir="$scratch/pkg"
(
  cd "$package_dir"
  # shellcheck source=/dev/null
  source ./PKGBUILD
  package
)
cmp -s "$pkgdir/usr/lib/systemd/sleep.conf.d/60-zenbook-a14-ux3407na.conf" \
  "$package_dir/60-zenbook-a14-ux3407na-sleep.conf" ||
  fail "package() installs 60-zenbook-a14-ux3407na.conf"
cmp -s "$pkgdir/usr/lib/systemd/system-sleep/zenbook-a14-ux3407na-sleep" \
  "$package_dir/zenbook-a14-ux3407na-sleep" &&
  [[ -x "$pkgdir/usr/lib/systemd/system-sleep/zenbook-a14-ux3407na-sleep" ]] ||
  fail "package() installs executable zenbook-a14-ux3407na-sleep"
cmp -s "$pkgdir/usr/lib/udev/rules.d/90-asus-zenbook-a14-ux3407na-power.rules" \
  "$package_dir/90-asus-zenbook-a14-ux3407na-power.rules" ||
  fail "package() installs 90-asus-zenbook-a14-ux3407na-power.rules"

echo "ok - ASUS Zenbook A14 UX3407NA camera, power, and deep-sleep plumbing"
