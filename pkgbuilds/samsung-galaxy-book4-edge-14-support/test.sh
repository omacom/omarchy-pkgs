#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

hook="$package_dir/samsung-galaxy-book4-edge-14-sleep"
bash -n "$hook" || fail "sleep hook has valid syntax"

# Set up fake sysfs and run dir
setup_env() {
  local dir=$1
  rm -rf "$dir"
  mkdir -p \
    "$dir/sys/bus/platform/drivers/dwc3-qcom/a200000.usb" \
    "$dir/sys/bus/platform/devices/a600000.usb/power" \
    "$dir/sys/bus/platform/devices/a800000.usb/power" \
    "$dir/run"
  : >"$dir/sys/bus/platform/drivers/dwc3-qcom/unbind"
  : >"$dir/sys/bus/platform/drivers/dwc3-qcom/bind"
  printf 'enabled\n' >"$dir/sys/bus/platform/devices/a600000.usb/power/wakeup"
  printf 'disabled\n' >"$dir/sys/bus/platform/devices/a800000.usb/power/wakeup"
  printf 'samsung,galaxy-book4-edge-14\0samsung,galaxy-book4-edge\0qcom,x1e80100\0' >"$dir/compat"
}

# 1. Non-matching board is left completely untouched
setup_env "$scratch/other"
printf 'asus,zenbook-14-ux3480qa\0qcom,x1p42100\0' >"$scratch/other/compat"
GB4_14_SLEEP_DT_COMPAT="$scratch/other/compat" \
  GB4_14_SLEEP_SYSFS="$scratch/other/sys" \
  GB4_14_SLEEP_RUN_DIR="$scratch/other/run" \
  bash "$hook" pre suspend
[[ ! -s $scratch/other/sys/bus/platform/drivers/dwc3-qcom/unbind ]] || fail "other boards must not unbind a200000.usb"
[[ $(<"$scratch/other/sys/bus/platform/devices/a600000.usb/power/wakeup") == "enabled" ]] ||
  fail "other boards must not touch a600000.usb wakeup"

# 2. Non-suspend sleep action (hibernate) is ignored
setup_env "$scratch/hib"
GB4_14_SLEEP_DT_COMPAT="$scratch/hib/compat" \
  GB4_14_SLEEP_SYSFS="$scratch/hib/sys" \
  GB4_14_SLEEP_RUN_DIR="$scratch/hib/run" \
  bash "$hook" pre hibernate
[[ ! -s $scratch/hib/sys/bus/platform/drivers/dwc3-qcom/unbind ]] || fail "hibernate must not unbind a200000.usb"
[[ $(<"$scratch/hib/sys/bus/platform/devices/a600000.usb/power/wakeup") == "enabled" ]] ||
  fail "hibernate must not touch a600000.usb wakeup"

# 3. Full pre -> post suspend cycle unbinds/rebinds a200000.usb and preserves exact wakeup state
setup_env "$scratch/cycle"
GB4_14_SLEEP_DT_COMPAT="$scratch/cycle/compat" \
  GB4_14_SLEEP_SYSFS="$scratch/cycle/sys" \
  GB4_14_SLEEP_RUN_DIR="$scratch/cycle/run" \
  bash "$hook" pre suspend
[[ $(<"$scratch/cycle/sys/bus/platform/drivers/dwc3-qcom/unbind") == "a200000.usb" ]] ||
  fail "pre must unbind a200000.usb"
[[ $(<"$scratch/cycle/sys/bus/platform/devices/a600000.usb/power/wakeup") == "disabled" ]] ||
  fail "pre must disable enabled a600000.usb wakeup"
[[ $(<"$scratch/cycle/sys/bus/platform/devices/a800000.usb/power/wakeup") == "disabled" ]] ||
  fail "pre must keep disabled a800000.usb wakeup disabled"

# Simulate kernel removing the bound symlink after unbind
rmdir "$scratch/cycle/sys/bus/platform/drivers/dwc3-qcom/a200000.usb"

GB4_14_SLEEP_DT_COMPAT="$scratch/cycle/compat" \
  GB4_14_SLEEP_SYSFS="$scratch/cycle/sys" \
  GB4_14_SLEEP_RUN_DIR="$scratch/cycle/run" \
  bash "$hook" post suspend
[[ $(<"$scratch/cycle/sys/bus/platform/drivers/dwc3-qcom/bind") == "a200000.usb" ]] ||
  fail "post must rebind a200000.usb"
[[ $(<"$scratch/cycle/sys/bus/platform/devices/a600000.usb/power/wakeup") == "enabled" ]] ||
  fail "post must restore previously enabled a600000.usb wakeup"
[[ $(<"$scratch/cycle/sys/bus/platform/devices/a800000.usb/power/wakeup") == "disabled" ]] ||
  fail "post must leave previously disabled a800000.usb wakeup disabled"
[[ ! -e $scratch/cycle/run/samsung-galaxy-book4-edge-14-sleep-usb2 ]] || fail "post must clear usb2 marker"
[[ ! -e $scratch/cycle/run/samsung-galaxy-book4-edge-14-sleep-usb-wake ]] || fail "post must clear wakeup state"

# 4. Already-unbound a200000.usb stays unbound across suspend
setup_env "$scratch/unbound"
rmdir "$scratch/unbound/sys/bus/platform/drivers/dwc3-qcom/a200000.usb"
GB4_14_SLEEP_DT_COMPAT="$scratch/unbound/compat" \
  GB4_14_SLEEP_SYSFS="$scratch/unbound/sys" \
  GB4_14_SLEEP_RUN_DIR="$scratch/unbound/run" \
  bash "$hook" pre suspend
GB4_14_SLEEP_DT_COMPAT="$scratch/unbound/compat" \
  GB4_14_SLEEP_SYSFS="$scratch/unbound/sys" \
  GB4_14_SLEEP_RUN_DIR="$scratch/unbound/run" \
  bash "$hook" post suspend
[[ ! -s $scratch/unbound/sys/bus/platform/drivers/dwc3-qcom/bind ]] ||
  fail "post must not bind a200000.usb if it was already unbound"

# --- Wi-Fi address helper tests ---
wifi="$package_dir/wifi-address"
bash -n "$wifi" || fail "wifi-address has valid syntax"

grep -q 'DRIVERS=="ath12k_pci|ath12k_wifi7_pci".*RUN+="/usr/lib/samsung-galaxy-book4-edge-14/wifi-address \$name"' \
  <(tr -d '\\\n' <"$package_dir/81-samsung-galaxy-book4-edge-14-wifi.rules") ||
  fail "81-samsung-galaxy-book4-edge-14-wifi.rules invokes wifi-address for ath12k"

wifi_bin="$scratch/wifi-bin"
mkdir -p "$wifi_bin"
cat >"$wifi_bin/ip" <<'STUB'
#!/bin/bash
printf '%s\n' "$*" >"$IP_STATE"
STUB
chmod +x "$wifi_bin/ip"

setup_wifi_env() {
  local dir=$1 compat=$2 mac=$3 flags=$4 mid=${5:-0123456789abcdef0123456789abcdef}
  rm -rf "$dir"
  mkdir -p "$dir/sys/wlP4p1s0"
  printf '%s' "$compat" >"$dir/compat"
  printf '%s\n' "$mac" >"$dir/sys/wlP4p1s0/address"
  printf '%s\n' "$flags" >"$dir/sys/wlP4p1s0/flags"
  printf '%s\n' "$mid" >"$dir/machine-id"
  : >"$dir/ip.state"
}

# 5. Non-matching board is ignored
setup_wifi_env "$scratch/w-other" $'hp,omnibook-ultra-kg0xxx\0qcom,mahua\0' "00:03:7f:12:34:56" "0x1002"
PATH="$wifi_bin:$PATH" IP_STATE="$scratch/w-other/ip.state" \
  GB4_14_WIFI_DT_COMPAT="$scratch/w-other/compat" \
  GB4_14_WIFI_SYSFS="$scratch/w-other/sys" \
  GB4_14_WIFI_MACHINE_ID="$scratch/w-other/machine-id" \
  bash "$wifi" wlP4p1s0 >/dev/null
[[ ! -s $scratch/w-other/ip.state ]] || fail "wifi-address must ignore non-matching boards"

# 6. Real non-placeholder MAC is left untouched
setup_wifi_env "$scratch/w-real" $'samsung,galaxy-book4-edge-14\0qcom,x1e80100\0' "aa:bb:cc:dd:ee:ff" "0x1002"
PATH="$wifi_bin:$PATH" IP_STATE="$scratch/w-real/ip.state" \
  GB4_14_WIFI_DT_COMPAT="$scratch/w-real/compat" \
  GB4_14_WIFI_SYSFS="$scratch/w-real/sys" \
  GB4_14_WIFI_MACHINE_ID="$scratch/w-real/machine-id" \
  bash "$wifi" wlP4p1s0 >/dev/null
[[ ! -s $scratch/w-real/ip.state ]] || fail "wifi-address must leave non-placeholder MACs alone"

# 7. Running (IFF_UP) interface is left untouched
setup_wifi_env "$scratch/w-up" $'samsung,galaxy-book4-edge-14\0qcom,x1e80100\0' "00:03:7f:12:34:56" "0x1003"
PATH="$wifi_bin:$PATH" IP_STATE="$scratch/w-up/ip.state" \
  GB4_14_WIFI_DT_COMPAT="$scratch/w-up/compat" \
  GB4_14_WIFI_SYSFS="$scratch/w-up/sys" \
  GB4_14_WIFI_MACHINE_ID="$scratch/w-up/machine-id" \
  bash "$wifi" wlP4p1s0 >/dev/null
[[ ! -s $scratch/w-up/ip.state ]] || fail "wifi-address must not change an already-UP interface"

# 8. Down placeholder interface gets deterministic locally-administered MAC distinct from bdaddr
setup_wifi_env "$scratch/w-ok" $'samsung,galaxy-book4-edge-14\0qcom,x1e80100\0' "00:03:7F:12:3C:D1" "0x1002"
PATH="$wifi_bin:$PATH" IP_STATE="$scratch/w-ok/ip.state" \
  GB4_14_WIFI_DT_COMPAT="$scratch/w-ok/compat" \
  GB4_14_WIFI_SYSFS="$scratch/w-ok/sys" \
  GB4_14_WIFI_MACHINE_ID="$scratch/w-ok/machine-id" \
  bash "$wifi" wlP4p1s0 >/dev/null
expected_id=$( { printf 'wifi\n'; cat "$scratch/w-ok/machine-id"; } | sha256sum | cut -c1-10 )
expected_mac="02:${expected_id:0:2}:${expected_id:2:2}:${expected_id:4:2}:${expected_id:6:2}:${expected_id:8:2}"
bt_id=$(sha256sum "$scratch/w-ok/machine-id" | cut -c1-10)
bt_mac="02:${bt_id:0:2}:${bt_id:2:2}:${bt_id:4:2}:${bt_id:6:2}:${bt_id:8:2}"
[[ $(<"$scratch/w-ok/ip.state") == "link set dev wlP4p1s0 address $expected_mac" ]] ||
  fail "wifi-address must set deterministic MAC ($expected_mac), got: $(<"$scratch/w-ok/ip.state")"
[[ $expected_mac != "$bt_mac" ]] || fail "wifi MAC must differ from bdaddr MAC"

# 9. Power udev rule guards on samsung,galaxy-book4-edge-14 and targets only a200000.usb
power_rules="$package_dir/90-samsung-galaxy-book4-edge-14-power.rules"
grep -q 'grep -qzaFx samsung,galaxy-book4-edge-14 /sys/firmware/devicetree/base/compatible' "$power_rules" ||
  fail "power rules must guard on samsung,galaxy-book4-edge-14 compatible"
grep -q 'KERNEL=="a200000.usb"' "$power_rules" || fail "power rules must target a200000.usb"
! grep -v '^[[:space:]]*#' "$power_rules" | grep -qE 'a600000\.usb|a800000\.usb' ||
  fail "power rules must not touch external USB-C controllers"

echo "ok - samsung-galaxy-book4-edge-14-support"
