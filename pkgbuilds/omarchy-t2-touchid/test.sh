#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

for script in \
  "$package_dir/omarchy-t2-touchid-setup" \
  "$package_dir/omarchy-t2-touchid-remove" \
  "$package_dir/omarchy-t2-touchid-status" \
  "$package_dir/omarchy-t2-touchid.install" \
  "$package_dir/PKGBUILD"; do
  bash -n "$script" || fail "syntax error in ${script##*/}"
done

for pam_file in "$package_dir"/pam-*; do
  grep -q '/usr/local/' "$pam_file" && fail "unexpected /usr/local path in ${pam_file##*/}"
done

sys_fixture=$scratch/sys
mkdir -p \
  "$sys_fixture/bus/pci/devices/0000:02:00.2" \
  "$sys_fixture/bus/acpi/devices/APP0001:00" \
  "$sys_fixture/bus/usb/devices/7-1/7-1:1.0" \
  "$sys_fixture/bus/usb/drivers/cdc_ncm" \
  "$sys_fixture/class/net/enp2s0f1u1"

echo "0x106b" >"$sys_fixture/bus/pci/devices/0000:02:00.2/vendor"
echo "0x1802" >"$sys_fixture/bus/pci/devices/0000:02:00.2/device"
echo "response-received:1" >"$sys_fixture/bus/acpi/devices/APP0001:00/t2_sep_boot_state"
echo "05ac" >"$sys_fixture/bus/usb/devices/7-1/idVendor"
echo "8233" >"$sys_fixture/bus/usb/devices/7-1/idProduct"
ln -s "$sys_fixture/bus/usb/drivers/cdc_ncm" "$sys_fixture/bus/usb/devices/7-1/7-1:1.0/driver"
ln -s "$sys_fixture/bus/usb/devices/7-1/7-1:1.0" "$sys_fixture/class/net/enp2s0f1u1/device"

fake_bin=$scratch/bin
mkdir -p "$fake_bin"
cat >"$fake_bin/lsblk" <<'EOF'
#!/bin/bash
printf 'PATH="/dev/nvme0n1" TYPE="disk" PARTTYPE="" FSTYPE=""\n'
printf 'PATH="/dev/nvme0n1p1" TYPE="part" PARTTYPE="c12a7328-f81f-11d2-ba4b-00a0c93ec93b" FSTYPE="vfat"\n'
printf 'PATH="/dev/nvme0n1p2" TYPE="part" PARTTYPE="0fc63daf-8483-4772-8e79-3d69d8477de4" FSTYPE="crypto_LUKS"\n'
EOF
chmod +x "$fake_bin/lsblk"

dev_fixture=$scratch/dev
mkdir -p "$dev_fixture"

out=$(PATH="$fake_bin:$PATH" OMARCHY_T2_SYS_ROOT="$sys_fixture" OMARCHY_T2_DEV_ROOT="$dev_fixture" bash "$package_dir/omarchy-t2-touchid-setup" --check)
grep -Fq "T2 hardware:     detected" <<<"$out" || fail "T2 hardware check"
grep -Fq "SMC driver:      applesmc" <<<"$out" || fail "legacy applesmc driver check"
grep -Fq "SEP boot state:  response-received:1" <<<"$out" || fail "applesmc SEP boot state check"
grep -Fq "T2 net iface:    enp2s0f1u1" <<<"$out" || fail "T2 interface check"
grep -Fq "macOS storage:   none detected (safe)" <<<"$out" || fail "clean lsblk guard"

# Linux 7.3+ macsmc fixture: requires both /dev/smc and bound macsmc-acpi APP0001.
macsmc_sys=$scratch/sys-macsmc
mkdir -p \
  "$macsmc_sys/bus/pci/devices/0000:02:00.2" \
  "$macsmc_sys/bus/platform/drivers/macsmc-acpi/APP0001:00" \
  "$macsmc_sys/module/t2_sep_boot_state/parameters" \
  "$macsmc_sys/bus/usb/devices/7-1/7-1:1.0" \
  "$macsmc_sys/bus/usb/drivers/cdc_ncm" \
  "$macsmc_sys/class/net/enp2s0f1u1"
echo "0x106b" >"$macsmc_sys/bus/pci/devices/0000:02:00.2/vendor"
echo "0x1802" >"$macsmc_sys/bus/pci/devices/0000:02:00.2/device"
echo "response-received:1" >"$macsmc_sys/module/t2_sep_boot_state/parameters/result"
echo "05ac" >"$macsmc_sys/bus/usb/devices/7-1/idVendor"
echo "8233" >"$macsmc_sys/bus/usb/devices/7-1/idProduct"
ln -s "$macsmc_sys/bus/usb/drivers/cdc_ncm" "$macsmc_sys/bus/usb/devices/7-1/7-1:1.0/driver"
ln -s "$macsmc_sys/bus/usb/devices/7-1/7-1:1.0" "$macsmc_sys/class/net/enp2s0f1u1/device"

# Without /dev/smc, macsmc_active must stay false even when macsmc-acpi is present.
out_no_dev=$(PATH="$fake_bin:$PATH" OMARCHY_T2_SYS_ROOT="$macsmc_sys" OMARCHY_T2_DEV_ROOT="$dev_fixture" bash "$package_dir/omarchy-t2-touchid-setup" --check)
grep -Fq "SMC driver:      macsmc (missing /dev/smc)" <<<"$out_no_dev" || fail "macsmc missing /dev/smc check"

ln -s /dev/null "$dev_fixture/smc"
out_macsmc=$(PATH="$fake_bin:$PATH" OMARCHY_T2_SYS_ROOT="$macsmc_sys" OMARCHY_T2_DEV_ROOT="$dev_fixture" bash "$package_dir/omarchy-t2-touchid-setup" --check)
grep -Fq "T2 hardware:     detected" <<<"$out_macsmc" || fail "macsmc T2 hardware check"
grep -Fq "SMC driver:      macsmc" <<<"$out_macsmc" || fail "macsmc driver check"
grep -Fq "SEP boot state:  response-received:1" <<<"$out_macsmc" || fail "macsmc SEP boot state check"

modprobe_macsmc=$scratch/modprobe-macsmc
(
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SYS_ROOT="$macsmc_sys" \
  OMARCHY_T2_DEV_ROOT="$dev_fixture" \
  OMARCHY_T2_MODPROBE_DIR="$modprobe_macsmc" \
    source "$package_dir/omarchy-t2-touchid-setup"
  modprobe_changed=0
  write_boot_state_modprobe_conf
  (( modprobe_changed == 1 )) || exit 1
  modprobe_changed=0
  write_boot_state_modprobe_conf
  (( modprobe_changed == 0 )) || exit 1
) || fail "macsmc modprobe.d write/idempotence failed"

grep -Fxq "options t2_sep_boot_state publish=1 epoch_major=1 epoch_minor=0" "$modprobe_macsmc/t2-sep-boot-state.conf" || fail "missing macsmc options line"
grep -Fxq "softdep t2_sep_transport pre: t2_sep_boot_state" "$modprobe_macsmc/t2-sep-boot-state.conf" || fail "missing macsmc softdep line"

modprobe_applesmc=$scratch/modprobe-applesmc
(
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SYS_ROOT="$sys_fixture" \
  OMARCHY_T2_DEV_ROOT="$scratch/dev-empty" \
  OMARCHY_T2_MODPROBE_DIR="$modprobe_applesmc" \
    source "$package_dir/omarchy-t2-touchid-setup"
  modprobe_changed=0
  write_boot_state_modprobe_conf
  (( modprobe_changed == 1 )) || exit 1
) || fail "applesmc modprobe.d write failed"

grep -Fxq "options applesmc t2_sep_boot_state=1 t2_sep_epoch_major=1 t2_sep_epoch_minor=0" "$modprobe_applesmc/t2-sep-boot-state.conf" || fail "missing applesmc options line"
grep -Fxq "softdep t2_sep_transport pre: applesmc" "$modprobe_applesmc/t2-sep-boot-state.conf" || fail "missing applesmc softdep line"

# Upgrading an existing applesmc modprobe.d config to macsmc overwrites it and marks modprobe_changed.
(
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SYS_ROOT="$macsmc_sys" \
  OMARCHY_T2_DEV_ROOT="$dev_fixture" \
  OMARCHY_T2_MODPROBE_DIR="$modprobe_applesmc" \
    source "$package_dir/omarchy-t2-touchid-setup"
  modprobe_changed=0
  write_boot_state_modprobe_conf
  (( modprobe_changed == 1 )) || exit 1
) || fail "applesmc -> macsmc modprobe.d migration failed"
grep -Fxq "options t2_sep_boot_state publish=1 epoch_major=1 epoch_minor=0" "$modprobe_applesmc/t2-sep-boot-state.conf" || fail "migrated macsmc options line missing"
grep -Fxq "softdep t2_sep_transport pre: t2_sep_boot_state" "$modprobe_applesmc/t2-sep-boot-state.conf" || fail "migrated macsmc softdep line missing"

status_macsmc=$(OMARCHY_T2_SYS_ROOT="$macsmc_sys" OMARCHY_T2_DEV_ROOT="$dev_fixture" OMARCHY_T2_PAM_DIR="$scratch/empty-pam" bash "$package_dir/omarchy-t2-touchid-status")
grep -Fq "SMC driver:                  macsmc" <<<"$status_macsmc" || fail "status macsmc driver output"
grep -Fq "SEP boot state:              response-received:1" <<<"$status_macsmc" || fail "status macsmc boot state output"

# Unloaded t2_sep_boot_state on macsmc with module installed on disk.
macsmc_unloaded=$scratch/sys-macsmc-unloaded
mkdir -p "$macsmc_unloaded/bus/platform/drivers/macsmc-acpi/APP0001:00"
fake_modinfo=$scratch/bin-modinfo
mkdir -p "$fake_modinfo"
cat >"$fake_modinfo/modinfo" <<'EOF'
#!/bin/bash
[[ $* == *"t2_sep_boot_state"* ]] && echo "/lib/modules/7.3.6-arch1-4-t2/updates/dkms/t2_sep_boot_state.ko.zst" && exit 0
exit 1
EOF
chmod +x "$fake_modinfo/modinfo"
status_unloaded=$(PATH="$fake_modinfo:$PATH" OMARCHY_T2_SYS_ROOT="$macsmc_unloaded" OMARCHY_T2_DEV_ROOT="$dev_fixture" OMARCHY_T2_PAM_DIR="$scratch/empty-pam" bash "$package_dir/omarchy-t2-touchid-status")
grep -Fq "SEP boot state:              not loaded (t2_sep_boot_state installed on disk)" <<<"$status_unloaded" || fail "status unloaded macsmc module output"

# Ambiguous sysfs state when both applesmc and t2_sep_boot_state report values.
ambig_sys=$scratch/sys-ambig
mkdir -p "$ambig_sys/bus/acpi/devices/APP0001:00" "$ambig_sys/module/t2_sep_boot_state/parameters"
echo "response-received:1" >"$ambig_sys/bus/acpi/devices/APP0001:00/t2_sep_boot_state"
echo "response-received:1" >"$ambig_sys/module/t2_sep_boot_state/parameters/result"
ambig_res=$(
  OMARCHY_T2_SOURCE_ONLY=1 OMARCHY_T2_SYS_ROOT="$ambig_sys" \
    source "$package_dir/omarchy-t2-touchid-setup"
  sep_boot_state_result
)
[[ $ambig_res == "ambiguous" ]] || fail "expected ambiguous boot state, got: $ambig_res"

# State-machine tests for ensure_sep_boot_state on macsmc.
# 1. commit-uncertain refuses to rmmod/modprobe and exits 3.
(
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SYS_ROOT="$macsmc_sys" \
  OMARCHY_T2_DEV_ROOT="$dev_fixture" \
  OMARCHY_T2_MODPROBE_DIR="$scratch/mp-uncertain" \
    source "$package_dir/omarchy-t2-touchid-setup"
  rmmod() { echo "unexpected rmmod" >&2; exit 99; }
  modprobe() { echo "unexpected modprobe" >&2; exit 99; }
  rc=0
  ensure_sep_boot_state commit-uncertain 0 2>/dev/null || rc=$?
  (( rc == 3 )) || exit 1
) || fail "commit-uncertain guard failed"

# 2. absent loads t2_sep_boot_state with explicit publish params without rmmod and succeeds on response-received:1.
(
  sys_t=$scratch/sys-absent
  mkdir -p "$sys_t/bus/platform/drivers/macsmc-acpi/APP0001:00"
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SYS_ROOT="$sys_t" \
  OMARCHY_T2_DEV_ROOT="$dev_fixture" \
  OMARCHY_T2_MODPROBE_DIR="$scratch/mp-absent" \
    source "$package_dir/omarchy-t2-touchid-setup"
  rmmod() { echo "unexpected rmmod" >&2; exit 99; }
  modprobe() {
    [[ "$*" == "t2_sep_boot_state publish=1 epoch_major=1 epoch_minor=0" ]] || exit 98
    mkdir -p "$sys_root/module/t2_sep_boot_state/parameters"
    echo "response-received:1" >"$sys_root/module/t2_sep_boot_state/parameters/result"
  }
  modprobe_changed=0
  ensure_sep_boot_state absent 0
  (( modprobe_changed == 1 )) || exit 1
  [[ -f $scratch/mp-absent/t2-sep-boot-state.conf ]] || exit 1
) || fail "macsmc absent -> response-received:1 failed"

# 3. disabled unloads via rmmod, loads via modprobe, and writes modprobe.d on response-received:1.
(
  sys_t=$scratch/sys-disabled
  mkdir -p "$sys_t/bus/platform/drivers/macsmc-acpi/APP0001:00" "$sys_t/module/t2_sep_boot_state/parameters"
  echo "disabled" >"$sys_t/module/t2_sep_boot_state/parameters/result"
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SYS_ROOT="$sys_t" \
  OMARCHY_T2_DEV_ROOT="$dev_fixture" \
  OMARCHY_T2_MODPROBE_DIR="$scratch/mp-disabled" \
    source "$package_dir/omarchy-t2-touchid-setup"
  rmmod_called=0
  rmmod() { [[ $1 == t2_sep_boot_state ]] || exit 99; rmmod_called=1; }
  modprobe() {
    [[ "$*" == "t2_sep_boot_state publish=1 epoch_major=1 epoch_minor=0" ]] || exit 98
    echo "response-received:1" >"$sys_root/module/t2_sep_boot_state/parameters/result"
  }
  modprobe_changed=0
  ensure_sep_boot_state disabled 0
  (( rmmod_called == 1 && modprobe_changed == 1 )) || exit 1
) || fail "macsmc disabled -> response-received:1 failed"

# 4. ready unloads via rmmod, loads via modprobe, and rebuilds boot images on response-received:3.
(
  sys_t=$scratch/sys-ready
  mkdir -p "$sys_t/bus/platform/drivers/macsmc-acpi/APP0001:00" "$sys_t/module/t2_sep_boot_state/parameters"
  echo "ready" >"$sys_t/module/t2_sep_boot_state/parameters/result"
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SYS_ROOT="$sys_t" \
  OMARCHY_T2_DEV_ROOT="$dev_fixture" \
  OMARCHY_T2_MODPROBE_DIR="$scratch/mp-ready" \
    source "$package_dir/omarchy-t2-touchid-setup"
  rmmod_called=0
  rebuilt=0
  rmmod() { [[ $1 == t2_sep_boot_state ]] || exit 99; rmmod_called=1; }
  modprobe() { echo "response-received:3" >"$sys_root/module/t2_sep_boot_state/parameters/result"; }
  rebuild_boot_images() { rebuilt=1; }
  modprobe_changed=0
  rc=0
  ensure_sep_boot_state ready 0 2>/dev/null || rc=$?
  (( rc == 3 && rmmod_called == 1 && rebuilt == 1 )) || exit 1
  [[ -f $scratch/mp-ready/t2-sep-boot-state.conf ]] || exit 1
) || fail "macsmc ready -> response-received:3 rebuild check failed"

# 5. rmmod failure exits 2 without persisting modprobe.d.
(
  sys_t=$scratch/sys-rmmod-fail
  mkdir -p "$sys_t/bus/platform/drivers/macsmc-acpi/APP0001:00" "$sys_t/module/t2_sep_boot_state/parameters"
  echo "ready" >"$sys_t/module/t2_sep_boot_state/parameters/result"
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SYS_ROOT="$sys_t" \
  OMARCHY_T2_DEV_ROOT="$dev_fixture" \
  OMARCHY_T2_MODPROBE_DIR="$scratch/mp-rmmod-fail" \
    source "$package_dir/omarchy-t2-touchid-setup"
  rmmod() { return 1; }
  modprobe() { echo "unexpected modprobe" >&2; exit 99; }
  rc=0
  ensure_sep_boot_state ready 0 2>/dev/null || rc=$?
  (( rc == 2 )) || exit 1
  [[ ! -e $scratch/mp-rmmod-fail/t2-sep-boot-state.conf ]] || exit 1
) || fail "macsmc rmmod failure guard failed"

# 6. modprobe failure reports a diagnostic, exits 2, and does not persist modprobe.d.
modprobe_rc=0
modprobe_err=$( (
  sys_t=$scratch/sys-modprobe-fail
  mkdir -p "$sys_t/bus/platform/drivers/macsmc-acpi/APP0001:00"
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SYS_ROOT="$sys_t" \
  OMARCHY_T2_DEV_ROOT="$dev_fixture" \
  OMARCHY_T2_MODPROBE_DIR="$scratch/mp-fail" \
    source "$package_dir/omarchy-t2-touchid-setup"
  modprobe() { return 1; }
  modprobe_changed=0
  ensure_sep_boot_state absent 0
) 2>&1 ) || modprobe_rc=$?
(( modprobe_rc == 2 )) || fail "expected modprobe failure exit 2, got $modprobe_rc"
grep -Fq "dmesg" <<<"$modprobe_err" || fail "missing dmesg hint on modprobe failure: $modprobe_err"
[[ ! -e $scratch/mp-fail/t2-sep-boot-state.conf ]] || fail "modprobe failure should not persist modprobe.d"

# 7. post-modprobe commit-uncertain exits 3 and rejected exits 2 without persisting modprobe.d.
(
  sys_t=$scratch/sys-post-uncertain
  mkdir -p "$sys_t/bus/platform/drivers/macsmc-acpi/APP0001:00"
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SYS_ROOT="$sys_t" \
  OMARCHY_T2_DEV_ROOT="$dev_fixture" \
  OMARCHY_T2_MODPROBE_DIR="$scratch/mp-post-uncertain" \
    source "$package_dir/omarchy-t2-touchid-setup"
  modprobe() {
    mkdir -p "$sys_root/module/t2_sep_boot_state/parameters"
    echo "commit-uncertain" >"$sys_root/module/t2_sep_boot_state/parameters/result"
  }
  rc=0
  ensure_sep_boot_state absent 0 2>/dev/null || rc=$?
  (( rc == 3 )) || exit 1
  [[ ! -e $scratch/mp-post-uncertain/t2-sep-boot-state.conf ]] || exit 1
) || fail "post-modprobe commit-uncertain guard failed"

(
  sys_t=$scratch/sys-post-rejected
  mkdir -p "$sys_t/bus/platform/drivers/macsmc-acpi/APP0001:00"
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SYS_ROOT="$sys_t" \
  OMARCHY_T2_DEV_ROOT="$dev_fixture" \
  OMARCHY_T2_MODPROBE_DIR="$scratch/mp-post-rejected" \
    source "$package_dir/omarchy-t2-touchid-setup"
  modprobe() {
    mkdir -p "$sys_root/module/t2_sep_boot_state/parameters"
    echo "rejected" >"$sys_root/module/t2_sep_boot_state/parameters/result"
  }
  rc=0
  ensure_sep_boot_state absent 0 2>/dev/null || rc=$?
  (( rc == 2 )) || exit 1
  [[ ! -e $scratch/mp-post-rejected/t2-sep-boot-state.conf ]] || exit 1
) || fail "post-modprobe rejected guard failed"

cat >"$fake_bin/lsblk" <<'EOF'
#!/bin/bash
printf 'PATH="/dev/nvme0n1p2" TYPE="part" PARTTYPE="7c3457ef-0000-11aa-aa11-00306543ecac" FSTYPE="apfs"\n'
EOF
chmod +x "$fake_bin/lsblk"

if apfs_err=$(SUDO_USER=testuser PATH="$fake_bin:$PATH" OMARCHY_T2_SYS_ROOT="$sys_fixture" bash "$package_dir/omarchy-t2-touchid-setup" 2>&1); then
  fail "expected refusal on APFS partition"
fi
grep -Fq "cannot rule out macOS" <<<"$apfs_err" || fail "APFS refusal did not reach macOS guard: $apfs_err"
grep -Fq "Apple partition type" <<<"$apfs_err" || fail "APFS refusal missing partition reason: $apfs_err"

pam_share=$scratch/share
mkdir -p "$pam_share/pam"
cp "$package_dir/pam-sudo" "$pam_share/pam/sudo"
cp "$package_dir/pam-polkit-1" "$pam_share/pam/polkit-1"
cp "$package_dir/pam-omarchy-lock-fingerprint" "$pam_share/pam/omarchy-lock-fingerprint"

pam_dir=$scratch/pam.d
backup_dir=$scratch/backups
mkdir -p "$pam_dir" "$backup_dir"
cat >"$pam_dir/sudo" <<'EOF'
#%PAM-1.0
auth		include		system-auth
account		include		system-auth
session		include		system-auth
session		optional	pam_systemd.so class=none
EOF
cp "$pam_dir/sudo" "$scratch/sudo.orig"
printf '#%%PAM-1.0\nauth required pam_unix.so\n' >"$pam_dir/omarchy-lock-password"

(
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SHARE_DIR="$pam_share" \
  OMARCHY_T2_PAM_DIR="$pam_dir" \
  OMARCHY_T2_BACKUP_DIR="$backup_dir" \
    source "$package_dir/omarchy-t2-touchid-setup"
  preflight_pam_stack
  apply_pam_stack
) || fail "PAM install failed"

cmp -s "$pam_dir/sudo" "$pam_share/pam/sudo" || fail "sudo PAM mismatch"
cmp -s "$pam_dir/polkit-1" "$pam_share/pam/polkit-1" || fail "polkit-1 PAM mismatch"
cmp -s "$pam_dir/omarchy-lock-fingerprint" "$pam_share/pam/omarchy-lock-fingerprint" || fail "lock PAM mismatch"

(
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_PAM_DIR="$pam_dir" \
  OMARCHY_T2_BACKUP_DIR="$backup_dir" \
    source "$package_dir/omarchy-t2-touchid-remove"
  restore_pam_stack check
  restore_pam_stack apply
) || fail "PAM rollback failed"

cmp -s "$pam_dir/sudo" "$scratch/sudo.orig" || fail "sudo PAM not restored"
[[ ! -e $pam_dir/polkit-1 && ! -e $pam_dir/omarchy-lock-fingerprint ]] || fail "created PAM files not removed"

(
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SHARE_DIR="$pam_share" \
  OMARCHY_T2_PAM_DIR="$pam_dir" \
  OMARCHY_T2_BACKUP_DIR="$backup_dir" \
    source "$package_dir/omarchy-t2-touchid-setup"
  preflight_pam_stack
  apply_pam_stack
) || fail "PAM reinstall failed"

printf '#%%PAM-1.0\nauth sufficient pam_fprintd.so\n' >"$pam_dir/omarchy-lock-fingerprint"
if (
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_PAM_DIR="$pam_dir" \
  OMARCHY_T2_BACKUP_DIR="$backup_dir" \
    source "$package_dir/omarchy-t2-touchid-remove"
  restore_pam_stack check
) 2>/dev/null; then
  fail "expected refusal on modified lock PAM without --package-removal"
fi

pkg_rm_err=$( (
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_PAM_DIR="$pam_dir" \
  OMARCHY_T2_BACKUP_DIR="$backup_dir" \
    source "$package_dir/omarchy-t2-touchid-remove" --package-removal
  restore_pam_stack check
  restore_pam_stack apply
) 2>&1 ) || fail "--package-removal PAM rollback failed: $pkg_rm_err"

grep -Fq "Keeping modified PAM file: $pam_dir/omarchy-lock-fingerprint" <<<"$pkg_rm_err" || fail "missing warning on modified lock PAM"
cmp -s "$pam_dir/sudo" "$scratch/sudo.orig" || fail "--package-removal did not restore sudo"
[[ ! -e $pam_dir/polkit-1 ]] || fail "--package-removal did not remove polkit-1"
grep -Fq "pam_fprintd.so" "$pam_dir/omarchy-lock-fingerprint" || fail "--package-removal overwrote modified lock PAM"
rm -f "$pam_dir/omarchy-lock-fingerprint" "$backup_dir"/omarchy-lock-fingerprint.*

printf 'auth sufficient pam_u2f.so\nauth include system-auth\n' >"$pam_dir/sudo"
if (
  OMARCHY_T2_SOURCE_ONLY=1 \
  OMARCHY_T2_SHARE_DIR="$pam_share" \
  OMARCHY_T2_PAM_DIR="$pam_dir" \
  OMARCHY_T2_BACKUP_DIR="$backup_dir" \
    source "$package_dir/omarchy-t2-touchid-setup"
  preflight_pam_stack
) 2>/dev/null; then
  fail "expected first-install refusal on customized sudo"
fi

echo "ok - omarchy-t2-touchid"
