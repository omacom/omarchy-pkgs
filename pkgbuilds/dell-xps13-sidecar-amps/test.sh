#!/bin/bash
# shellcheck disable=SC2030,SC2031
set -Eeuo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
install_script="$package_dir/dell-xps13-sidecar-amps.install"
apply_script="$package_dir/dell-xps13-sidecar-amps-apply"
scratch=$(mktemp -d)
current_case="setup"
trap 'rm -rf "$scratch"' EXIT
trap 'echo "not ok - ${current_case} (line ${LINENO})" >&2' ERR

make_stub() {
  printf '#!/bin/bash\n%s\n' "$3" >"$1/$2"
  chmod +x "$1/$2"
}

assert_no_match() {
  local pattern=$1 file=$2 rc=0
  [[ -f $file ]] || { printf 'missing log: %s\n' "$file" >&2; return 1; }
  grep -Eq "$pattern" "$file" || rc=$?
  (( rc == 1 )) || { printf 'unexpected match or grep error (rc=%d) for %s in %s\n' "$rc" "$pattern" "$file" >&2; return 1; }
}

setup_env() {
  work="$scratch/$1"; bin="$work/bin"; calls="$work/calls"
  mkdir -p "$bin" "$work/run-systemd"
  make_stub "$bin" systemd-detect-virt 'exit 1'
  make_stub "$bin" limine-mkinitcpio "printf 'limine-mkinitcpio\n' >>\"$calls\""
  make_stub "$bin" mkinitcpio "printf 'mkinitcpio %s\n' \"\$*\" >>\"$calls\""
  make_stub "$bin" apply-stub "printf 'apply %s\n' \"\$*\" >>\"$calls\""
}

run_lifecycle() {
  local systemd_dir=$1
  shift
  (
    set +Eeuo pipefail
    trap - ERR
    export PATH="$bin:/usr/bin:/bin"
    # shellcheck source=/dev/null
    source "$install_script"
    _apply_command="$bin/apply-stub"
    _systemd_runtime_dir="$systemd_dir"
    for fn in "$@"; do
      "$fn" || exit $?
    done
  )
}

run_case() { current_case=$1; shift; "$@"; echo "ok - $current_case"; }

case_checksums() {
  (
    source=(); sha256sums=()
    # shellcheck source=/dev/null
    source "$package_dir/PKGBUILD"
    (( ${#source[@]} == ${#sha256sums[@]} )) || exit 1
    for i in "${!source[@]}"; do
      [[ ${source[i]} == *://* ]] && continue
      actual=$(sha256sum "$package_dir/${source[i]}" | cut -d" " -f1)
      [[ $actual == "${sha256sums[i]}" ]] || { printf 'checksum mismatch for %s\n' "${source[i]}" >&2; exit 1; }
    done
  )
}

case_chroot_and_offline_skip_rebuild() {
  # systemd-detect-virt -r
  setup_env chroot
  # shellcheck disable=SC2016
  make_stub "$bin" systemd-detect-virt '[[ ${1:-} == -r ]] && exit 0; exit 1'
  run_lifecycle "$work/run-systemd" post_install post_upgrade post_remove >"$work/stdout" 2>"$work/stderr"
  [[ $(grep -cFx "apply --no-rebuild" "$calls") -eq 2 ]]
  [[ ! -s $work/stdout ]]
  [[ $(grep -cF "chroot/offline environment" "$work/stderr") -eq 3 ]]
  assert_no_match "^(limine-mkinitcpio|mkinitcpio)" "$calls"

  # missing /run/systemd/system
  setup_env no-systemd
  run_lifecycle "$work/missing-systemd" post_install post_remove >"$work/stdout" 2>"$work/stderr"
  grep -Fxq "apply --no-rebuild" "$calls"
  [[ ! -s $work/stdout ]]
  [[ $(grep -cF "chroot/offline environment" "$work/stderr") -eq 2 ]]
  assert_no_match "^(limine-mkinitcpio|mkinitcpio)" "$calls"
}

case_live_rebuilds_and_fallback() {
  setup_env live
  run_lifecycle "$work/run-systemd" post_install post_upgrade post_remove >"$work/stdout"
  [[ $(grep -cFx "apply " "$calls") -eq 2 ]]
  grep -Fxq "limine-mkinitcpio" "$calls"
  grep -Fq "Reboot to enable" "$work/stdout"
  grep -Fq "Reboot to finish removing" "$work/stdout"

  # Masked per-kernel ERROR line in limine-mkinitcpio fails non-zero.
  make_stub "$bin" limine-mkinitcpio 'echo "ERROR: failed to build UKI"; exit 0'
  local rc=0
  run_lifecycle "$work/run-systemd" post_remove >/dev/null || rc=$?
  (( rc != 0 ))

  # Direct non-zero exit from limine-mkinitcpio propagates its status under ALPM shell options.
  make_stub "$bin" limine-mkinitcpio 'echo "build failed"; exit 42'
  rc=0
  run_lifecycle "$work/run-systemd" post_remove >/dev/null || rc=$?
  (( rc == 42 ))

  # Fallback to mkinitcpio -P when limine-mkinitcpio is absent (isolated from host PATH).
  rm -f "$bin/limine-mkinitcpio"
  (
    set +Eeuo pipefail
    trap - ERR
    export PATH="$bin:/usr/bin:/bin"
    # shellcheck disable=SC2329
    command() { [[ ${1:-} == -v && ${2:-} == limine-mkinitcpio ]] && return 1; builtin command "$@"; }
    # shellcheck source=/dev/null
    source "$install_script"
    _systemd_runtime_dir="$work/run-systemd"
    post_remove >/dev/null
  )
  grep -Fxq "mkinitcpio -P" "$calls"
}

case_apply_no_rebuild() {
  setup_env apply-no-rebuild
  mkdir -p "$work/etc/modprobe.d"
  printf 'options snd_soc_sof_sdw quirk=65536\n' >"$work/etc/modprobe.d/legacy.conf"
  local sum
  sum=$(sha256sum "$work/etc/modprobe.d/legacy.conf" | cut -d" " -f1)

  (
    set +Eeuo pipefail
    trap - ERR
    export PATH="$bin:/usr/bin:/bin"
    # shellcheck source=/dev/null
    source "$apply_script"
    _legacy_override="$work/etc/modprobe.d/legacy.conf"
    _legacy_sha256="$sum"
    apply_sidecar_amp_workaround --no-rebuild >/dev/null
  )
  [[ ! -e $work/etc/modprobe.d/legacy.conf && ! -e $calls ]]

  printf 'options snd_soc_sof_sdw quirk=12345\n' >"$work/etc/modprobe.d/legacy.conf"
  (
    set +Eeuo pipefail
    trap - ERR
    export PATH="$bin:/usr/bin:/bin"
    # shellcheck source=/dev/null
    source "$apply_script"
    _legacy_override="$work/etc/modprobe.d/legacy.conf"
    _legacy_sha256="$sum"
    apply_sidecar_amp_workaround --no-rebuild >/dev/null
  )
  [[ -f $work/etc/modprobe.d/legacy.conf && ! -e $calls ]]

  # Default apply always rebuilds and propagates failure.
  make_stub "$bin" limine-mkinitcpio 'exit 1'
  local rc=0
  (
    set +Eeuo pipefail
    trap - ERR
    export PATH="$bin:/usr/bin:/bin"
    # shellcheck source=/dev/null
    source "$apply_script"
    _legacy_override="$work/etc/modprobe.d/legacy.conf"
    _legacy_sha256="$sum"
    apply_sidecar_amp_workaround >/dev/null
  ) || rc=$?
  (( rc != 0 ))
}

run_case "PKGBUILD local source checksums match disk" case_checksums
run_case "chroot and offline skip boot-image rebuild" case_chroot_and_offline_skip_rebuild
run_case "live rebuilds, propagates ERROR/status, and falls back to mkinitcpio" case_live_rebuilds_and_fallback
run_case "apply --no-rebuild migrates legacy override and default apply propagates rebuild failure" case_apply_no_rebuild
