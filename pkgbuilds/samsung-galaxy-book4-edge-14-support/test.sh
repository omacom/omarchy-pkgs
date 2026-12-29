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

echo "ok - samsung-galaxy-book4-edge-14-support"
