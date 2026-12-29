#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

cameras="$package_dir/50-bluechip-cameras.conf"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac16000/i2c-bus@1/camera@10"' "$cameras" ||
  fail "pickers hide the raw OV08X40 camera owned by the relay"

install_script="$package_dir/anduril-bluechip-support.install"
sh -n "$install_script" || fail "install scriptlet has valid POSIX sh syntax"

# Exercise pre_upgrade and post_upgrade with a stub systemctl when systemd is present.
if [[ -d /run/systemd/system ]]; then
  work=$(mktemp -d)
  trap 'rm -rf "$work"' EXIT
  cat >"$work/systemctl" <<'SH'
#!/bin/sh
printf '%s\n' "$*" >>"$MOCK_LOG"
SH
  chmod +x "$work/systemctl"

  MOCK_LOG="$work/log" PATH="$work:$PATH" sh -c '
    . "$1"
    pre_upgrade 1-8 1-6
    post_upgrade 1-8 1-7
  ' _ "$install_script"
  grep -qx 'stop bluechip-camera-guard.service v4l2-relayd@bluechip.service' "$work/log" ||
    fail "upgrade scriptlet stops retired services when upgrading from < 1-8"
  grep -qx 'daemon-reload' "$work/log" ||
    fail "post_upgrade reloads systemd when upgrading from < 1-8"

  : >"$work/log"
  MOCK_LOG="$work/log" PATH="$work:$PATH" sh -c '
    . "$1"
    pre_upgrade 1-9 1-8
    post_upgrade 1-9 1-8
  ' _ "$install_script"
  [[ ! -s $work/log ]] || fail "upgrade scriptlet is a no-op once already on >= 1-8"
fi

scratch=$(mktemp -d)
trap 'rm -rf "$scratch" "${work:-}"' EXIT

# qcom-firmware-extract provided.d list for boot-started SOCCP firmware
provided_list="$package_dir/anduril,bluechip.list"
grep -qx 'qcom/glymur/soccp\.mbn' "$provided_list" ||
  fail "provided.d list names qcom/glymur/soccp.mbn"
grep -qx 'qcom/glymur/soccp_dtb\.mbn' "$provided_list" ||
  fail "provided.d list names qcom/glymur/soccp_dtb.mbn"
if grep -q 'adsp' "$provided_list"; then
  fail "provided.d list must not mask ADSP firmware"
fi

pkgdir="$scratch/pkg"
(
  cd "$package_dir"
  # shellcheck source=/dev/null
  source ./PKGBUILD
  package
  printf '%s\n' "${depends[@]}" >"$scratch/depends"
)
grep -qx 'qualcomm-camera-relay' "$scratch/depends" ||
  fail "package() declares dependency on qualcomm-camera-relay"
grep -qx 'qualcomm-glymur-power' "$scratch/depends" ||
  fail "package() declares dependency on qualcomm-glymur-power"
cmp -s "$pkgdir/usr/share/wireplumber/wireplumber.conf.d/50-bluechip-cameras.conf" "$cameras" ||
  fail "package() installs 50-bluechip-cameras.conf"
cmp -s "$pkgdir/usr/share/qcom-firmware-extract/provided.d/anduril,bluechip.list" "$provided_list" ||
  fail "package() installs provided.d/anduril,bluechip.list"

echo "ok - Anduril BlueChip camera sensor rule, SOCCP provided.d list, and shared Qualcomm dependencies"
