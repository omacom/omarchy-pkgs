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
power_rules="$package_dir/90-qualcomm-glymur-power.rules"
if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$power_rules" >/dev/null ||
    fail "power udev rules pass udevadm verify"
fi
grep -qx 'PROGRAM!="/usr/bin/grep -qzaFx -e qcom,glymur -e qcom,mahua -e qcom,kalambo /sys/firmware/devicetree/base/compatible", GOTO="qualcomm_glymur_power_end"' "$power_rules" ||
  fail "power rules guard execution on qcom,glymur/mahua/kalambo compatible"
awk '
  /\\$/ { sub(/\\$/, ""); buf = buf $0; next }
  { print buf $0; buf = "" }
' "$power_rules" >"$scratch/power.rules"
awk '
  /^TEST=="\/run\/archiso\/bootmnt", GOTO="qualcomm_glymur_power_usb_end"$/ { in_usb = 1; next }
  /^LABEL="qualcomm_glymur_power_usb_end"$/ { in_usb = 0; after_usb = 1; next }
  in_usb && /DRIVER=="dwc3-qcom", KERNEL!="a400000\.usb",.*ATTR\{power\/control\}="auto", ATTR\{power\/autosuspend_delay_ms\}="200"/ { dwc3 = 1 }
  in_usb && /DRIVER=="xhci-hcd", DRIVERS=="dwc3-qcom", KERNELS!="a400000\.usb",.*ATTR\{power\/control\}="auto"/ { xhci = 1 }
  in_usb && /DRIVER=="qcom-qmp-combo-phy",.*ATTR\{power\/control\}="auto"/ { phy = 1 }
  in_usb && /DRIVER=="dwc3-qcom", KERNEL=="a400000\.usb",.*ATTR\{power\/control\}="on"/ { usb_a_dwc3 = 1 }
  in_usb && /DRIVER=="xhci-hcd", DRIVERS=="dwc3-qcom", KERNELS=="a400000\.usb",.*ATTR\{power\/control\}="on"/ { usb_a_xhci = 1 }
  in_usb && /DRIVER=="qcom-qmp-usb-phy",.*ATTR\{power\/control\}="on"/ { usb_a_phy = 1 }
  in_usb && /DRIVER=="qcom-qmp-usb-phy",.*ATTR\{power\/control\}="auto"/ { bad_usb_phy = 1 }
  in_usb && /SUBSYSTEM=="usb", ENV\{DEVTYPE\}=="usb_device", KERNEL=="usb\[0-9\]\*", KERNELS=="a400000\.usb",.*ATTR\{power\/control\}="on"/ { roothub = 1 }
  after_usb && /ATTR\{vendor\}=="0x17cb", ATTR\{class\}=="0x028000",.*ATTR\{power\/wakeup\}="disabled", ATTR\{\.\.\/power\/wakeup\}="disabled"/ { wifi = 1 }
  END { exit !(dwc3 && xhci && phy && usb_a_dwc3 && usb_a_xhci && usb_a_phy && roothub && wifi && !bad_usb_phy) }
' "$scratch/power.rules" ||
  fail "USB-C/PHY runtime PM and USB-A keep-awake rules sit inside live-ISO skip and PCIe Wi-Fi wakeup rule sits after it"

# Sleep config
grep -qx 'MemorySleepMode=s2idle' "$package_dir/60-qualcomm-glymur-sleep.conf" ||
  fail "sleep config selects s2idle"

# Sleep hook
sleep_hook="$package_dir/qualcomm-glymur-sleep"
bash -n "$sleep_hook" || fail "sleep hook has valid syntax"

make_sleep_fixture() {
  local dir=$1 compat=$2 bt0=$3 bt1=${4:-} delay_s=${5:-0}
  local uart="$dir/sys/devices/platform/soc@0/ac0000.geniqup/a98000.serial"
  local serdev="$uart/a98000.serial:0/a98000.serial:0.0/serial0/serial0-0"
  local pci_root="$dir/sys/devices/pci0004:00/0004:00:00.0"
  local pci_ep="$pci_root/0004:01:00.0"

  mkdir -p \
    "$dir/sys/firmware/devicetree/base" \
    "$dir/sys/bus/pci/devices" \
    "$dir/sys/bus/platform/drivers/dwc3-qcom" \
    "$dir/sys/bus/platform/drivers/qcom_geni_serial" \
    "$dir/sys/bus/serial/drivers/hci_uart_qca" \
    "$pci_root/power" \
    "$pci_ep/power" \
    "$dir/sys/devices/platform/soc@0/a400000.usb/power" \
    "$dir/sys/devices/platform/soc@0/a400000.usb/xhci-hcd.3.auto/power" \
    "$dir/sys/devices/platform/soc@0/a600000.usb/power" \
    "$dir/sys/devices/platform/soc@0/a600000.usb/xhci-hcd.5.auto/power" \
    "$dir/sys/devices/platform/soc@0/a800000.usb/power" \
    "$uart/power" \
    "$serdev/power" \
    "$dir/run"

  printf '0x17cb\n' >"$pci_ep/vendor"
  printf '0x028000\n' >"$pci_ep/class"
  printf 'enabled\n' >"$pci_root/power/wakeup"
  printf 'enabled\n' >"$pci_ep/power/wakeup"
  ln -s "$pci_root" "$dir/sys/bus/pci/devices/0004:00:00.0"
  ln -s "$pci_ep" "$dir/sys/bus/pci/devices/0004:01:00.0"

  ln -s "$dir/sys/devices/platform/soc@0/a400000.usb" "$dir/sys/bus/platform/drivers/dwc3-qcom/a400000.usb"
  ln -s "$dir/sys/devices/platform/soc@0/a600000.usb" "$dir/sys/bus/platform/drivers/dwc3-qcom/a600000.usb"
  ln -s "$dir/sys/devices/platform/soc@0/a800000.usb" "$dir/sys/bus/platform/drivers/dwc3-qcom/a800000.usb"
  ln -s "$dir/sys/bus/platform/drivers/qcom_geni_serial" "$uart/driver"
  ln -s "$serdev" "$dir/sys/bus/serial/drivers/hci_uart_qca/serial0-0"
  mkdir -p "$dir/sys/module/hci_uart"
  ln -s "$dir/sys/module/hci_uart" "$dir/sys/bus/serial/drivers/hci_uart_qca/module"

  if [[ -n $compat ]]; then
    printf 'board,test\0%s\0' "$compat" >"$dir/sys/firmware/devicetree/base/compatible"
  fi
  printf 'enabled\n' >"$dir/sys/devices/platform/soc@0/a400000.usb/power/wakeup"
  printf 'enabled\n' >"$dir/sys/devices/platform/soc@0/a400000.usb/xhci-hcd.3.auto/power/wakeup"
  printf 'disabled\n' >"$dir/sys/devices/platform/soc@0/a600000.usb/power/wakeup"
  printf 'enabled\n' >"$dir/sys/devices/platform/soc@0/a600000.usb/xhci-hcd.5.auto/power/wakeup"
  printf 'enabled\n' >"$dir/sys/devices/platform/soc@0/a800000.usb/power/wakeup"
  printf 'active\n' >"$uart/power/runtime_status"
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
  if [[ -f "$dir/fail_block" ]]; then
    exit 1
  fi
  echo "blocked" >"$dir/bt_\$2"
  echo "block \$2" >>"$dir/rfkill.log"
  if [[ \$2 == "0" ]]; then
    if [[ "$delay_s" != "0" ]]; then
      ( sleep "$delay_s"; echo "suspended" >"$uart/power/runtime_status" ) &
    else
      echo "suspended" >"$uart/power/runtime_status"
    fi
  fi
elif [[ \${1:-} == "unblock" ]]; then
  if [[ -f "$dir/fail_unblock_count" ]]; then
    rem=\$(<"$dir/fail_unblock_count")
    if (( rem > 0 )); then
      echo \$((rem - 1)) >"$dir/fail_unblock_count"
      exit 1
    fi
  fi
  echo "unblocked" >"$dir/bt_\$2"
  [[ \$2 == "0" ]] && echo "active" >"$uart/power/runtime_status"
  echo "unblock \$2" >>"$dir/rfkill.log"
fi
EOF
  chmod +x "$dir/rfkill"
}

run_sleep_hook() {
  local dir=$1
  shift
  GLYMUR_SLEEP_SYSFS="$dir/sys" \
    GLYMUR_SLEEP_RUN_DIR="$dir/run" \
    GLYMUR_SLEEP_RFKILL="$dir/rfkill" \
    GLYMUR_SLEEP_BT_POLL_S=0.02 \
    GLYMUR_SLEEP_BT_MAX_POLLS=25 \
    GLYMUR_SLEEP_BT_SETTLE=0 \
    GLYMUR_SLEEP_BT_UNBLOCK_RETRY_S=0 \
    bash "$sleep_hook" "$@"
}

# Pre/post suspend with delayed UART suspend, PCIe Wi-Fi wakeup, mixed USB & BT
f_ok="$scratch/sleep-ok"
make_sleep_fixture "$f_ok" qcom,glymur unblocked blocked 0.08
uart_status="$f_ok/sys/devices/platform/soc@0/ac0000.geniqup/a98000.serial/power/runtime_status"
run_sleep_hook "$f_ok" pre suspend
[[ $(<"$f_ok/sys/devices/pci0004:00/0004:00:00.0/power/wakeup") == "disabled" &&
   $(<"$f_ok/sys/devices/pci0004:00/0004:00:00.0/0004:01:00.0/power/wakeup") == "disabled" ]] ||
  fail "pre suspend disables Qualcomm PCIe Wi-Fi root port and endpoint wakeup"
[[ $(<"$uart_status") == "suspended" ]] ||
  fail "pre suspend polls until delayed qcom_geni_serial UART finishes suspending"
[[ $(<"$f_ok/sys/devices/platform/soc@0/a400000.usb/power/wakeup") == "disabled" &&
   $(<"$f_ok/sys/devices/platform/soc@0/a400000.usb/xhci-hcd.3.auto/power/wakeup") == "disabled" &&
   $(<"$f_ok/sys/devices/platform/soc@0/a600000.usb/power/wakeup") == "disabled" &&
   $(<"$f_ok/sys/devices/platform/soc@0/a600000.usb/xhci-hcd.5.auto/power/wakeup") == "disabled" &&
   $(<"$f_ok/sys/devices/platform/soc@0/a800000.usb/power/wakeup") == "disabled" ]] ||
  fail "pre suspend disables wakeup on all bound dwc3-qcom controllers and child xhci-hcd hosts"
[[ $(<"$f_ok/bt_0") == "blocked" && $(<"$f_ok/bt_1") == "blocked" && $(<"$f_ok/rfkill.log") == "block 0" ]] ||
  fail "pre suspend soft-blocks only previously unblocked Bluetooth adapter 0"

# Repeated pre before post preserves original saved state
run_sleep_hook "$f_ok" pre suspend
run_sleep_hook "$f_ok" post suspend
[[ $(<"$f_ok/sys/devices/pci0004:00/0004:00:00.0/power/wakeup") == "disabled" &&
   $(<"$f_ok/sys/devices/pci0004:00/0004:00:00.0/0004:01:00.0/power/wakeup") == "disabled" ]] ||
  fail "post resume keeps Qualcomm PCIe Wi-Fi wakeup disabled"
[[ $(<"$f_ok/sys/devices/platform/soc@0/a400000.usb/power/wakeup") == "enabled" &&
   $(<"$f_ok/sys/devices/platform/soc@0/a400000.usb/xhci-hcd.3.auto/power/wakeup") == "enabled" &&
   $(<"$f_ok/sys/devices/platform/soc@0/a600000.usb/power/wakeup") == "disabled" &&
   $(<"$f_ok/sys/devices/platform/soc@0/a600000.usb/xhci-hcd.5.auto/power/wakeup") == "enabled" &&
   $(<"$f_ok/sys/devices/platform/soc@0/a800000.usb/power/wakeup") == "enabled" ]] ||
  fail "post resume restores only previously enabled USB and child xhci-hcd wakeups"
[[ $(<"$f_ok/bt_0") == "unblocked" && $(<"$f_ok/bt_1") == "blocked" && -z $(ls -A "$f_ok/run") ]] ||
  fail "post resume restores only previously unblocked BT adapter 0 and cleans up /run state"

# Failed rfkill block is not recorded and does not trigger UART polling
f_rfkill_fail="$scratch/sleep-rfkill-fail"
make_sleep_fixture "$f_rfkill_fail" qcom,glymur unblocked
touch "$f_rfkill_fail/fail_block"
run_sleep_hook "$f_rfkill_fail" pre suspend
[[ ! -e $f_rfkill_fail/run/qualcomm-glymur-sleep-bt ]] ||
  fail "failed rfkill block must not record adapter state"

# Transient rfkill unblock failure retries and recovers; persistent failure logs
f_unblock_retry="$scratch/sleep-unblock-retry"
make_sleep_fixture "$f_unblock_retry" qcom,glymur unblocked
run_sleep_hook "$f_unblock_retry" pre suspend
echo 2 >"$f_unblock_retry/fail_unblock_count"
run_sleep_hook "$f_unblock_retry" post suspend
[[ $(<"$f_unblock_retry/bt_0") == "unblocked" ]] ||
  fail "post resume retries transient rfkill unblock failures"

f_unblock_fail="$scratch/sleep-unblock-fail"
make_sleep_fixture "$f_unblock_fail" qcom,glymur unblocked
run_sleep_hook "$f_unblock_fail" pre suspend
echo 5 >"$f_unblock_fail/fail_unblock_count"
unblock_err=$(run_sleep_hook "$f_unblock_fail" post suspend 2>&1)
[[ $unblock_err == *"failed to unblock Bluetooth adapter 0"* ]] ||
  fail "persistent rfkill unblock failure logs a warning to stderr"

# Missing hci_uart_qca UART logs a fallback diagnostic
f_no_uart="$scratch/sleep-no-uart"
make_sleep_fixture "$f_no_uart" qcom,glymur unblocked
rm -f "$f_no_uart/sys/bus/serial/drivers/hci_uart_qca/serial0-0"
no_uart_err=$(run_sleep_hook "$f_no_uart" pre suspend 2>&1)
[[ $no_uart_err == *"no hci_uart_qca UART found"* ]] ||
  fail "missing hci_uart_qca UART logs a fallback warning to stderr"

# Active UART timeout logs warning without failing suspend
f_stuck="$scratch/sleep-stuck"
make_sleep_fixture "$f_stuck" qcom,glymur blocked unblocked 0
stuck_err=$(
  GLYMUR_SLEEP_SYSFS="$f_stuck/sys" \
    GLYMUR_SLEEP_RUN_DIR="$f_stuck/run" \
    GLYMUR_SLEEP_RFKILL="$f_stuck/rfkill" \
    GLYMUR_SLEEP_BT_POLL_S=0.01 \
    GLYMUR_SLEEP_BT_MAX_POLLS=2 \
    bash "$sleep_hook" pre suspend 2>&1
)
[[ $stuck_err == *"Bluetooth UART stayed active"* ]] ||
  fail "stuck UART logs a warning to stderr without aborting suspend"

# Unplugged child xhci-hcd during sleep does not fail post_resume
f_unplug="$scratch/sleep-unplug"
make_sleep_fixture "$f_unplug" qcom,glymur blocked
run_sleep_hook "$f_unplug" pre suspend
rm -rf "$f_unplug/sys/devices/platform/soc@0/a600000.usb/xhci-hcd.5.auto"
run_sleep_hook "$f_unplug" post suspend
[[ $(<"$f_unplug/sys/devices/platform/soc@0/a400000.usb/xhci-hcd.3.auto/power/wakeup") == "enabled" &&
   -z $(ls -A "$f_unplug/run") ]] ||
  fail "post resume tolerates a child xhci-hcd device removed during sleep"

# Already-blocked Bluetooth is untouched; hybrid-sleep & suspend-then-hibernate work
f_bt_off="$scratch/sleep-bt-off"
make_sleep_fixture "$f_bt_off" qcom,glymur blocked
run_sleep_hook "$f_bt_off" pre hybrid-sleep
run_sleep_hook "$f_bt_off" post suspend-then-hibernate
[[ $(<"$f_bt_off/bt_0") == "blocked" && ! -e $f_bt_off/rfkill.log ]] ||
  fail "already-blocked Bluetooth is untouched across hybrid-sleep / suspend-then-hibernate"

# Mahua and Kalambo compatibles also run the sleep hook cleanly
for x2_compat in qcom,mahua qcom,kalambo; do
  f_x2="$scratch/sleep-${x2_compat//,/-}"
  make_sleep_fixture "$f_x2" "$x2_compat" unblocked
  run_sleep_hook "$f_x2" pre suspend
  [[ $(<"$f_x2/sys/devices/pci0004:00/0004:00:00.0/power/wakeup") == "disabled" &&
     $(<"$f_x2/sys/devices/platform/soc@0/a400000.usb/power/wakeup") == "disabled" &&
     $(<"$f_x2/bt_0") == "blocked" ]] ||
    fail "pre suspend runs on $x2_compat"
  run_sleep_hook "$f_x2" post suspend
  [[ $(<"$f_x2/sys/devices/platform/soc@0/a400000.usb/power/wakeup") == "enabled" &&
     $(<"$f_x2/bt_0") == "unblocked" && -z $(ls -A "$f_x2/run") ]] ||
    fail "post resume restores state on $x2_compat"
done

# Non-Glymur boards, missing DT, and hibernate are safe no-ops
for case_spec in "qcom,x1e80100:suspend" ":suspend" "qcom,glymur:hibernate"; do
  compat=${case_spec%%:*}
  action=${case_spec##*:}
  f_noop="$scratch/sleep-noop-${compat:-nodt}-$action"
  make_sleep_fixture "$f_noop" "$compat" unblocked
  run_sleep_hook "$f_noop" pre "$action"
  [[ $(<"$f_noop/sys/devices/pci0004:00/0004:00:00.0/power/wakeup") == "enabled" &&
     $(<"$f_noop/sys/devices/platform/soc@0/a400000.usb/power/wakeup") == "enabled" &&
     $(<"$f_noop/bt_0") == "unblocked" && ! -e $f_noop/rfkill.log &&
     -z $(ls -A "$f_noop/run") ]] ||
    fail "case compat='${compat}' action='${action}' must be a safe no-op"
done

# package() smoke test
pkgdir="$scratch/pkg"
(
  cd "$package_dir"
  # shellcheck source=/dev/null
  source ./PKGBUILD
  package
)
cmp -s "$pkgdir/usr/lib/systemd/sleep.conf.d/60-qualcomm-glymur.conf" \
  "$package_dir/60-qualcomm-glymur-sleep.conf" ||
  fail "package() installs 60-qualcomm-glymur.conf"
cmp -s "$pkgdir/usr/lib/udev/rules.d/90-qualcomm-glymur-power.rules" \
  "$package_dir/90-qualcomm-glymur-power.rules" ||
  fail "package() installs 90-qualcomm-glymur-power.rules"
cmp -s "$pkgdir/usr/lib/systemd/system-sleep/qualcomm-glymur-sleep" \
  "$package_dir/qualcomm-glymur-sleep" &&
  [[ -x "$pkgdir/usr/lib/systemd/system-sleep/qualcomm-glymur-sleep" ]] ||
  fail "package() installs executable qualcomm-glymur-sleep"
cmp -s "$pkgdir/usr/share/doc/qualcomm-glymur-power/README.md" \
  "$package_dir/README.package.md" ||
  fail "package() installs README.md"
cmp -s "$pkgdir/usr/share/licenses/qualcomm-glymur-power/LICENSE" \
  "$package_dir/LICENSE" ||
  fail "package() installs LICENSE"

echo "ok - Qualcomm Glymur shared power rules, deep-sleep config, sleep hook, and package layout"
