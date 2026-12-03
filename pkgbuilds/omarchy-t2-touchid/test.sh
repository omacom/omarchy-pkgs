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

out=$(PATH="$fake_bin:$PATH" OMARCHY_T2_SYS_ROOT="$sys_fixture" bash "$package_dir/omarchy-t2-touchid-setup" --check)
grep -Fq "T2 hardware:     detected" <<<"$out" || fail "T2 hardware check"
grep -Fq "applesmc state:  response-received:1" <<<"$out" || fail "applesmc state check"
grep -Fq "T2 net iface:    enp2s0f1u1" <<<"$out" || fail "T2 interface check"
grep -Fq "macOS storage:   none detected (safe)" <<<"$out" || fail "clean lsblk guard"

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
