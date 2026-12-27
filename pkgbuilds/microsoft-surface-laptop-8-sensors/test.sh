#!/bin/bash

# Offline tests for surface-laptop-8-sensors-setup and
# surface-laptop-8-sensors-sleep against made-up files and a mocked systemctl.
# Touches no device and no system path.

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
extract="$package_dir/surface-laptop-8-sensors-extract"
setup="$package_dir/surface-laptop-8-sensors-setup"
sleep_hook="$package_dir/surface-laptop-8-sensors-sleep"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

share="$scratch/share"
mkdir -p "$share/config" "$share/socinfo" "$scratch/soc0"
for file in json.lst sensor_a.json sensor_b.json calibration.bin camera.pb; do
  printf '%s\n' "$file" >"$share/config/$file"
done
printf 'config line\n' >"$share/sns_reg.conf"
printf 'CRD\n' >"$share/socinfo/hw_platform"
printf 'Unknown\n' >"$share/socinfo/platform_subtype"
printf '0\n' >"$share/socinfo/platform_subtype_id"
printf '65536\n' >"$share/socinfo/platform_version"
printf 'manifest one\n' >"$share/manifest"
printf '693\n' >"$scratch/soc0/soc_id"
printf '1.0\n' >"$scratch/soc0/revision"
printf 'microsoft,surface-laptop-8-13p8\0qcom,mahua\0' >"$scratch/compatible"

run() {
  SL8_SENSORS_SHARE="$share" SL8_SENSORS_ROOT="$scratch/state/root" SL8_SENSORS_SOC="$scratch/soc0" \
    SL8_SENSORS_COMPATIBLE="$scratch/compatible" bash "$setup"
}

run >/dev/null 2>&1 || fail "the first run builds the root"
root="$scratch/state/root"
[[ -f $root/sensors/config/json.lst && -f $root/sensors/config/sensor_b.json && -f $root/sensors/config/camera.pb ]] ||
  fail "every configuration file is copied"
[[ $(<"$root/sensors/sns_reg.conf") == "config line" ]] || fail "sns_reg.conf is installed"
[[ $(<"$root/socinfo/hw_platform") == CRD && $(<"$root/socinfo/platform_version") == 65536 ]] ||
  fail "board identifiers come from the profile"
[[ $(<"$root/socinfo/soc_id") == 693 && $(<"$root/socinfo/revision") == 1.0 ]] ||
  fail "the SoC ID and revision come from the running system"
[[ $(od -An -c "$root/socinfo/soc_id" | tr -d ' ') == '693\n' ]] ||
  fail "identifiers are written as single lines, like sysfs"
[[ -d $root/sensors/persist/registry && -f $root/stamp ]] || fail "an empty registry and a stamp are created"
[[ ! -e $root/manifest ]] || fail "the local manifest is not served to the DSP"

printf 'generated\n' >"$root/sensors/persist/registry/sns_record"
: >"$root/sensors/persist/registry/color_calibration.bin"
touch -d '2000-01-01' "$root/sensors/config/json.lst"
run >/dev/null 2>&1 || fail "a second run succeeds"
[[ -f $root/sensors/persist/registry/sns_record ]] || fail "the registry the DSP generated survives"
[[ ! -e $root/sensors/persist/registry/color_calibration.bin ]] ||
  fail "an empty calibration record, which crashes the sensor process, is removed"
[[ $(stat -c %Y "$root/sensors/config/json.lst") == $(date -d '2000-01-01' +%s) ]] ||
  fail "an unchanged configuration is left in place"

# Damaged staged configuration with matching stamp must be rebuilt while keeping registry.
rm "$root/sensors/config/json.lst"
run >/dev/null 2>&1 || fail "a damaged staged root is repaired"
[[ -s $root/sensors/config/json.lst && -f $root/sensors/persist/registry/sns_record ]] ||
  fail "missing staged config is restored without losing the registry"

# Interrupted swap: root missing, registry only in root.old must be recovered.
mv "$root" "$root.old"
run >/dev/null 2>&1 || fail "an interrupted swap recovers root.old"
[[ -d $root && ! -e $root.old && -f $root/sensors/persist/registry/sns_record ]] ||
  fail "registry stored only in root.old survives recovery"

printf '2.0\n' >"$scratch/soc0/revision"
run >/dev/null 2>&1 || fail "a changed SoC revision rebuilds the root"
[[ $(<"$root/socinfo/revision") == 2.0 && -f $root/sensors/persist/registry/sns_record ]] ||
  fail "the rebuild takes the new revision and keeps the registry"

printf 'manifest two\n' >"$share/manifest"
printf 'new\n' >"$share/config/sensor_c.json"
mkdir -p "$root.old/stale"
run >/dev/null 2>&1 || fail "a changed local configuration rebuilds the root"
[[ -f $root/sensors/config/sensor_c.json && ! -e $root.old && ! -e $root/root.old ]] ||
  fail "the new configuration is installed and a leftover backup is cleared"
[[ -z $(find "$scratch/state" -maxdepth 1 -name '.root.*') ]] || fail "no staging directory is left behind"

rm "$share/sns_reg.conf"
if run >/dev/null 2>&1; then
  fail "an incomplete local configuration is rejected"
fi
[[ -f $root/sensors/sns_reg.conf ]] || fail "a rejected run leaves the installed root untouched"
printf 'config line\n' >"$share/sns_reg.conf"

printf 'microsoft,surface-laptop-8-15\0qcom,mahua\0' >"$scratch/compatible"
rm -rf "$scratch/state"
run >/dev/null 2>&1 || fail "the 15-inch model builds the root"
[[ -f $root/sensors/sns_reg.conf ]] || fail "the 15-inch model gets a sensor root"

# The Surface Pro shares the SoC but requires different sensor support.
printf 'microsoft,surface-pro-12th-edition\0qcom,mahua\0' >"$scratch/compatible"
rm -rf "$scratch/state"
run >/dev/null 2>&1 || fail "other machines exit cleanly"
[[ ! -e $scratch/state ]] || fail "other machines get no sensor root"

# A different machine must be refused before the MSI is even staged.
import_profile() {
  SL8_SENSORS_COMPATIBLE="$scratch/compatible" SL8_SENSORS_STATE="$scratch/import" \
    bash "$extract" "$scratch/invalid.msi" >"$scratch/import.log" 2>&1
}
printf 'invalid\n' >"$scratch/invalid.msi"
if import_profile || [[ -e $scratch/import ]]; then
  fail "importer touches other machines"
fi

# Sleep hook tests with mocked systemctl.
mockbin="$scratch/mockbin"
mkdir -p "$mockbin"
cat >"$mockbin/systemctl" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >>"$MOCK_LOG"
case "$1" in
  is-enabled) [[ ${MOCK_ENABLED:-0} == 1 ]] ;;
  is-active)  [[ ${MOCK_ACTIVE:-0} == 1 ]] ;;
  stop|start) exit 0 ;;
  *)          exit 1 ;;
esac
EOF
chmod +x "$mockbin/systemctl"

run_sleep() {
  PATH="$mockbin:$PATH" \
    MOCK_LOG="$scratch/systemctl.log" \
    SL8_SENSORS_COMPATIBLE="$scratch/compatible" \
    SL8_SENSORS_SHARE="$share" \
    SL8_SENSORS_SLEEP_FLAG="$scratch/sleep.flag" \
    bash "$sleep_hook" "$@"
}

# 1. Incompatible machine: no-op.
: >"$scratch/systemctl.log"
MOCK_ENABLED=1 MOCK_ACTIVE=1 run_sleep pre
[[ ! -s $scratch/systemctl.log && ! -e $scratch/sleep.flag ]] || fail "sleep hook is a no-op on other machines"

rm "$scratch/compatible"
run >/dev/null 2>&1 || fail "missing device tree exits cleanly"
MOCK_ENABLED=1 MOCK_ACTIVE=1 run_sleep pre
[[ ! -e $scratch/state && ! -s $scratch/systemctl.log ]] || fail "missing device tree leaves sensors alone"

for model in 13p8 15; do
  printf 'microsoft,surface-laptop-8-%s\0qcom,mahua\0' "$model" >"$scratch/compatible"
  for unit in surface-laptop-8-sensors{,-setup}.service; do
    grep -Fxq "ConditionFirmware=|device-tree-compatible(microsoft,surface-laptop-8-$model)" "$package_dir/$unit" ||
      fail "$unit must allow the $model model"
  done

  # Reject unverified input without changing an existing profile.
  mkdir -p "$scratch/import/source"
  echo kept >"$scratch/import/source/manifest"
  if import_profile || ! grep -q 'SHA-256 mismatch' "$scratch/import.log"; then
    fail "importer must validate the MSI for $model"
  fi
  [[ $(<"$scratch/import/source/manifest") == kept && -z $(find "$scratch/import" -name '.extract.*') ]] ||
    fail "failed import must preserve the local profile and remove staging files"

  : >"$scratch/systemctl.log"
  mv "$share/config/json.lst" "$share/config/json.bak"
  MOCK_ENABLED=1 MOCK_ACTIVE=1 run_sleep pre
  [[ ! -s $scratch/systemctl.log ]] || fail "sleep hook leaves proxy alone before import"
  mv "$share/config/json.bak" "$share/config/json.lst"

  # 2. Compatible machine, sensor service disabled: no-op.
  : >"$scratch/systemctl.log"
  MOCK_ENABLED=0 MOCK_ACTIVE=1 run_sleep pre
  ! grep -qE '^(stop|start) ' "$scratch/systemctl.log" && [[ ! -e $scratch/sleep.flag ]] ||
    fail "sleep hook does not touch proxy when sensor service is disabled"

  # 3. Compatible machine, sensor service enabled, proxy inactive: no stop/start.
  : >"$scratch/systemctl.log"
  MOCK_ENABLED=1 MOCK_ACTIVE=0 run_sleep pre
  MOCK_ENABLED=1 MOCK_ACTIVE=0 run_sleep post
  ! grep -qE '^(stop|start) ' "$scratch/systemctl.log" && [[ ! -e $scratch/sleep.flag ]] ||
    fail "sleep hook does not stop/start an inactive proxy"

  # 4. Compatible machine, sensor service enabled, proxy active: stops on pre, starts on post.
  : >"$scratch/systemctl.log"
  MOCK_ENABLED=1 MOCK_ACTIVE=1 run_sleep pre
  [[ -e $scratch/sleep.flag ]] || fail "sleep flag missing"
  grep -qx 'stop iio-sensor-proxy.service' "$scratch/systemctl.log" ||
    fail "sleep hook stops active proxy on pre"
  MOCK_ENABLED=1 MOCK_ACTIVE=0 run_sleep post
  [[ ! -e $scratch/sleep.flag ]] || fail "sleep flag left behind"
  grep -qx 'start iio-sensor-proxy.service' "$scratch/systemctl.log" ||
    fail "sleep hook restarts proxy on post and clears flag"
done

echo "ok - surface-laptop-8-sensors setup and sleep hook tests passed"
