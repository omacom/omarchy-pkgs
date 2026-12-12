#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

# Power management udev rules
power_rules="$package_dir/90-hp-omnibook-ultra-14-power.rules"
if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$power_rules" >/dev/null ||
    fail "the power rules pass udevadm verify"
fi
grep -qx 'ATTR{\[dmi/id\]sys_vendor}=="HP", ATTR{\[dmi/id\]board_name}=="8F03", GOTO="hp_omnibook_ultra_14_power_start"' "$power_rules" ||
  fail "the power rules use a positive DMI guard for the HP OmniBook Ultra 14"
grep -qx 'TEST=="/run/archiso/bootmnt", GOTO="hp_omnibook_ultra_14_power_usb_end"' "$power_rules" ||
  fail "the power rules skip USB runtime PM on live ISO mounts"

awk '
  /\\$/ { sub(/\\$/, ""); buf = buf $0; next }
  { print buf $0; buf = "" }
' "$power_rules" >"$scratch/power.rules"

awk '
  /^LABEL="hp_omnibook_ultra_14_power_start"$/ { inside = 1; next }
  /^LABEL="hp_omnibook_ultra_14_power_usb_end"$/ { inside = 0; next }
  inside && /DRIVER=="dwc3-qcom",.*ATTR\{power\/control\}="auto", ATTR\{power\/autosuspend_delay_ms\}="200"/ { dwc3 = 1 }
  inside && /DRIVER=="xhci-hcd",.*ATTR\{power\/control\}="auto"/ { xhci = 1 }
  inside && /DRIVER=="qcom-qmp-combo-phy\|qcom-qmp-usb-phy",.*ATTR\{power\/control\}="auto"/ { phy = 1 }
  END { exit !(dwc3 && xhci && phy) }
' "$scratch/power.rules" ||
  fail "USB controller and PHY runtime PM rules sit inside the DMI guard and before the live ISO skip label"

awk '
  /^LABEL="hp_omnibook_ultra_14_power_usb_end"$/ { after_usb = 1; next }
  /^LABEL="hp_omnibook_ultra_14_power_end"$/ { after_usb = 0; next }
  after_usb && /KERNEL=="0004:00:00\.0\|0004:01:00\.0".*ATTR\{power\/wakeup\}="disabled"/ { found = 1 }
  END { exit !found }
' "$scratch/power.rules" ||
  fail "the PCIe4 Wi-Fi root port and endpoint wakeup rule sits inside the DMI guard after the USB skip label"

# Sleep config
grep -qx 'MemorySleepMode=s2idle' "$package_dir/60-hp-omnibook-ultra-14-sleep.conf" ||
  fail "the sleep config selects s2idle"

# Sleep hook
sleep_hook="$package_dir/hp-omnibook-ultra-14-sleep"
bash -n "$sleep_hook" || fail "the sleep hook has valid syntax"

make_sleep_fixture() {
  local dir=$1 compat=$2 bt0=$3 bt1=${4:-}
  mkdir -p \
    "$dir/sys/firmware/devicetree/base" \
    "$dir/sys/bus/pci/devices/0004:00:00.0/power" \
    "$dir/sys/bus/pci/devices/0004:01:00.0/power" \
    "$dir/sys/bus/platform/devices/a000000.usb/power" \
    "$dir/sys/bus/platform/devices/a200000.usb/power" \
    "$dir/sys/bus/platform/devices/a200000.usb/xhci-hcd.5.auto/power" \
    "$dir/sys/bus/platform/devices/a600000.usb/power" \
    "$dir/sys/bus/platform/devices/a600000.usb/xhci-hcd.7.auto/power" \
    "$dir/sys/bus/platform/devices/a800000.usb/power" \
    "$dir/sys/bus/platform/devices/a800000.usb/xhci-hcd.9.auto/power" \
    "$dir/run"
  if [[ -n $compat ]]; then
    printf '%s\0qcom,glymur\0' "$compat" >"$dir/sys/firmware/devicetree/base/compatible"
  fi
  printf 'enabled\n' >"$dir/sys/bus/pci/devices/0004:00:00.0/power/wakeup"
  printf 'enabled\n' >"$dir/sys/bus/pci/devices/0004:01:00.0/power/wakeup"
  printf 'enabled\n' >"$dir/sys/bus/platform/devices/a000000.usb/power/wakeup"
  printf 'enabled\n' >"$dir/sys/bus/platform/devices/a200000.usb/power/wakeup"
  printf 'enabled\n' >"$dir/sys/bus/platform/devices/a200000.usb/xhci-hcd.5.auto/power/wakeup"
  printf 'disabled\n' >"$dir/sys/bus/platform/devices/a600000.usb/power/wakeup"
  printf 'enabled\n' >"$dir/sys/bus/platform/devices/a600000.usb/xhci-hcd.7.auto/power/wakeup"
  printf 'enabled\n' >"$dir/sys/bus/platform/devices/a800000.usb/power/wakeup"
  printf 'disabled\n' >"$dir/sys/bus/platform/devices/a800000.usb/xhci-hcd.9.auto/power/wakeup"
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
  echo "block \$2" >>"$dir/rfkill.log"
elif [[ \${1:-} == "unblock" ]]; then
  echo "unblocked" >"$dir/bt_\$2"
  echo "unblock \$2" >>"$dir/rfkill.log"
fi
EOF
  chmod +x "$dir/rfkill"
}

run_sleep_hook() {
  local dir=$1
  shift
  HPOU14_SLEEP_SYSFS="$dir/sys" \
    HPOU14_SLEEP_RUN_DIR="$dir/run" \
    HPOU14_SLEEP_RFKILL="$dir/rfkill" \
    HPOU14_SLEEP_BT_SETTLE=0 \
    bash "$sleep_hook" "$@"
}

# Pre/post suspend with mixed USB wakeup and mixed Bluetooth adapters (0 unblocked, 1 blocked)
f_hp="$scratch/sleep-hp"
make_sleep_fixture "$f_hp" hp,omnibook-ultra-kg0xxx unblocked blocked
run_sleep_hook "$f_hp" pre suspend
[[ $(<"$f_hp/sys/bus/pci/devices/0004:00:00.0/power/wakeup") == "disabled" &&
   $(<"$f_hp/sys/bus/pci/devices/0004:01:00.0/power/wakeup") == "disabled" ]] ||
  fail "pre suspend disables PCIe4 Wi-Fi root port and endpoint wakeup"
[[ $(<"$f_hp/sys/bus/platform/devices/a000000.usb/power/wakeup") == "disabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a200000.usb/power/wakeup") == "disabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a200000.usb/xhci-hcd.5.auto/power/wakeup") == "disabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a600000.usb/power/wakeup") == "disabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a600000.usb/xhci-hcd.7.auto/power/wakeup") == "disabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a800000.usb/power/wakeup") == "disabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a800000.usb/xhci-hcd.9.auto/power/wakeup") == "disabled" ]] ||
  fail "pre suspend disables USB wakeup across all four controllers and child xhci-hcd devices"
[[ $(<"$f_hp/bt_0") == "blocked" && $(<"$f_hp/bt_1") == "blocked" ]] ||
  fail "pre suspend soft-blocks unblocked BT adapter 0 while leaving adapter 1 blocked"
[[ $(<"$f_hp/rfkill.log") == "block 0" ]] ||
  fail "pre suspend invokes rfkill block only on unblocked BT adapter 0"

run_sleep_hook "$f_hp" post suspend
[[ $(<"$f_hp/sys/bus/pci/devices/0004:00:00.0/power/wakeup") == "disabled" &&
   $(<"$f_hp/sys/bus/pci/devices/0004:01:00.0/power/wakeup") == "disabled" ]] ||
  fail "post resume keeps PCIe4 Wi-Fi wakeup disabled"
[[ $(<"$f_hp/sys/bus/platform/devices/a000000.usb/power/wakeup") == "enabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a200000.usb/power/wakeup") == "enabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a200000.usb/xhci-hcd.5.auto/power/wakeup") == "enabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a600000.usb/power/wakeup") == "disabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a600000.usb/xhci-hcd.7.auto/power/wakeup") == "enabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a800000.usb/power/wakeup") == "enabled" &&
   $(<"$f_hp/sys/bus/platform/devices/a800000.usb/xhci-hcd.9.auto/power/wakeup") == "disabled" ]] ||
  fail "post resume restores only previously enabled USB and child xhci-hcd wakeups"
[[ $(<"$f_hp/bt_0") == "unblocked" && $(<"$f_hp/bt_1") == "blocked" ]] ||
  fail "post resume restores only previously unblocked BT adapter 0"
[[ -z $(ls -A "$f_hp/run") ]] ||
  fail "post resume cleans up runtime state files"

# Unplugged child xhci-hcd device during sleep does not fail post_resume
f_unplug="$scratch/sleep-unplug"
make_sleep_fixture "$f_unplug" hp,omnibook-ultra-kg0xxx blocked
run_sleep_hook "$f_unplug" pre suspend
rm -rf "$f_unplug/sys/bus/platform/devices/a600000.usb/xhci-hcd.7.auto"
run_sleep_hook "$f_unplug" post suspend
[[ $(<"$f_unplug/sys/bus/platform/devices/a200000.usb/xhci-hcd.5.auto/power/wakeup") == "enabled" &&
   -z $(ls -A "$f_unplug/run") ]] ||
  fail "post resume tolerates a child xhci-hcd device removed while suspended"

# Respect already-blocked Bluetooth
f_bt_off="$scratch/sleep-bt-off"
make_sleep_fixture "$f_bt_off" hp,omnibook-ultra-kg0xxx blocked
run_sleep_hook "$f_bt_off" pre suspend
run_sleep_hook "$f_bt_off" post suspend
[[ $(<"$f_bt_off/bt_0") == "blocked" && ! -e $f_bt_off/rfkill.log ]] ||
  fail "already-blocked Bluetooth is left untouched across suspend/resume"

# Hybrid-sleep and suspend-then-hibernate are handled
f_hybrid="$scratch/sleep-hybrid"
make_sleep_fixture "$f_hybrid" hp,omnibook-ultra-kg0xxx unblocked
run_sleep_hook "$f_hybrid" pre hybrid-sleep
[[ $(<"$f_hybrid/sys/bus/platform/devices/a000000.usb/power/wakeup") == "disabled" &&
   $(<"$f_hybrid/bt_0") == "blocked" ]] ||
  fail "hybrid-sleep runs pre_suspend"
run_sleep_hook "$f_hybrid" post suspend-then-hibernate
[[ $(<"$f_hybrid/sys/bus/platform/devices/a000000.usb/power/wakeup") == "enabled" &&
   $(<"$f_hybrid/bt_0") == "unblocked" ]] ||
  fail "suspend-then-hibernate runs post_resume"

# Post without prior pre is a safe no-op
f_post_only="$scratch/sleep-post-only"
make_sleep_fixture "$f_post_only" hp,omnibook-ultra-kg0xxx blocked
run_sleep_hook "$f_post_only" post suspend
[[ $(<"$f_post_only/sys/bus/platform/devices/a600000.usb/power/wakeup") == "disabled" &&
   $(<"$f_post_only/bt_0") == "blocked" && ! -e $f_post_only/rfkill.log ]] ||
  fail "post without prior pre is a safe no-op"

# Non-matching board is left untouched
f_other="$scratch/sleep-other"
make_sleep_fixture "$f_other" asus,zenbook-a16-ux3607oa unblocked
run_sleep_hook "$f_other" pre suspend
[[ $(<"$f_other/sys/bus/pci/devices/0004:00:00.0/power/wakeup") == "enabled" &&
   $(<"$f_other/sys/bus/pci/devices/0004:01:00.0/power/wakeup") == "enabled" &&
   $(<"$f_other/sys/bus/platform/devices/a000000.usb/power/wakeup") == "enabled" &&
   $(<"$f_other/sys/bus/platform/devices/a200000.usb/xhci-hcd.5.auto/power/wakeup") == "enabled" &&
   $(<"$f_other/bt_0") == "unblocked" && ! -e $f_other/rfkill.log &&
   -z $(ls -A "$f_other/run") ]] ||
  fail "non-HP OmniBook Ultra 14 boards are left untouched"

# Missing compatible file is a safe no-op
f_no_dt="$scratch/sleep-no-dt"
make_sleep_fixture "$f_no_dt" "" unblocked
run_sleep_hook "$f_no_dt" pre suspend
[[ $(<"$f_no_dt/sys/bus/platform/devices/a000000.usb/power/wakeup") == "enabled" &&
   $(<"$f_no_dt/bt_0") == "unblocked" && -z $(ls -A "$f_no_dt/run") ]] ||
  fail "machines without a device tree are left untouched"

# Hibernate skips s2idle hook
f_hib="$scratch/sleep-hib"
make_sleep_fixture "$f_hib" hp,omnibook-ultra-kg0xxx unblocked
run_sleep_hook "$f_hib" pre hibernate
[[ $(<"$f_hib/sys/bus/pci/devices/0004:00:00.0/power/wakeup") == "enabled" &&
   $(<"$f_hib/sys/bus/platform/devices/a000000.usb/power/wakeup") == "enabled" &&
   $(<"$f_hib/sys/bus/platform/devices/a200000.usb/xhci-hcd.5.auto/power/wakeup") == "enabled" &&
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
cmp -s "$pkgdir/usr/lib/systemd/sleep.conf.d/60-hp-omnibook-ultra-14.conf" \
  "$package_dir/60-hp-omnibook-ultra-14-sleep.conf" ||
  fail "package() installs 60-hp-omnibook-ultra-14.conf"
cmp -s "$pkgdir/usr/lib/udev/rules.d/90-hp-omnibook-ultra-14-power.rules" \
  "$package_dir/90-hp-omnibook-ultra-14-power.rules" ||
  fail "package() installs 90-hp-omnibook-ultra-14-power.rules"
cmp -s "$pkgdir/usr/lib/systemd/system-sleep/hp-omnibook-ultra-14-sleep" \
  "$package_dir/hp-omnibook-ultra-14-sleep" &&
  [[ -x "$pkgdir/usr/lib/systemd/system-sleep/hp-omnibook-ultra-14-sleep" ]] ||
  fail "package() installs executable hp-omnibook-ultra-14-sleep"
cmp -s "$pkgdir/usr/share/doc/hp-omnibook-ultra-14-support/README.md" \
  "$package_dir/README.package.md" ||
  fail "package() installs README.md"
cmp -s "$pkgdir/usr/share/licenses/hp-omnibook-ultra-14-support/LICENSE" \
  "$package_dir/LICENSE" ||
  fail "package() installs LICENSE"

echo "ok - HP OmniBook Ultra 14 power rules, deep sleep config, sleep hook, and package layout"
