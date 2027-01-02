#!/bin/bash
# Offline regression checks for pkgbuilds/fwupd recipe and Aurora aarch64 HSI patches.
set -euo pipefail

DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; exit 1; }

# 1. Verify PKGBUILD split-package metadata and aarch64-only scope
(
  # shellcheck disable=SC1091
  source "$DIR/PKGBUILD"
  [[ "${pkgbase}" == "fwupd" ]] || fail "unexpected pkgbase: ${pkgbase}"
  [[ "${arch[*]}" == "aarch64" ]] || fail "fwupd shadow must be aarch64-only, got: ${arch[*]}"
  [[ "${pkgname[*]}" == "fwupd fwupd-docs fwupd-modemmanager" ]] ||
    fail "expected split packages (fwupd fwupd-docs fwupd-modemmanager), got: ${pkgname[*]}"
  [[ "${#validpgpkeys[@]}" -eq 1 && "${validpgpkeys[0]}" == "163EB50119225DB3DF8F49EA17ACBA8DFA970E17" ]] ||
    fail "unexpected validpgpkeys: ${validpgpkeys[*]}"
  [[ -f "$DIR/keys/pgp/163EB50119225DB3DF8F49EA17ACBA8DFA970E17.asc" ]] ||
    fail "vendored PGP key missing"
  for dep in "${depends[@]}"; do
    [[ "$dep" != "fwupd-efi" ]] ||
      fail "ALARM aarch64 depends must not pull x86-only/missing $dep"
  done
  printf '%s\n' "${depends[@]}" | grep -qxF 'tpm2-tss' ||
    fail "depends must include tpm2-tss (linked via libtss2-esys.so.0)"
  for mdep in "${makedepends[@]}"; do
    [[ "$mdep" != "pandoc" && "$mdep" != "gnu-efi-libs" ]] ||
      fail "ALARM aarch64 makedepends must not pull unavailable $mdep"
  done
)
pass "PKGBUILD split-package metadata, PGP key, and ALARM aarch64 deps"

# 2. Verify sysusers and polkit rules match Arch Linux ARM expectations
grep -qxF 'u! fwupd - "Firmware update daemon" /var/lib/fwupd' "$DIR/fwupd.sysusers" ||
  fail "fwupd.sysusers mismatch"
grep -qF 'org.freedesktop.fwupd.get-remotes' "$DIR/fwupd-refresh.rules" &&
  grep -qF 'org.freedesktop.fwupd.refresh-remote' "$DIR/fwupd-refresh.rules" &&
  grep -qF 'subject.user == "fwupd"' "$DIR/fwupd-refresh.rules" ||
  fail "fwupd-refresh.rules mismatch"
pass "fwupd.sysusers and fwupd-refresh.rules"

# 3. Verify key safety invariants in carried patches
grep -qF "host_cpu in ['x86', 'x86_64', 'aarch64']" "$DIR/fwupd-arm-hsi.patch" ||
  fail "fwupd-arm-hsi.patch missing aarch64 meson hsi enablement"
grep -qF "if (!record && !sep)" "$DIR/fwupd-arm-hsi.patch" ||
  fail "apple-silicon plugin missing non-Apple early exit guard"
grep -qF 'HSI:INVALID:arch[%s]' "$DIR/fwupd-arm-hsi.patch" ||
  fail "fwupd-arm-hsi.patch missing aarch64 aggregate HSI profile marker"
grep -qF 'fu_iommu_plugin_get_domain_result' "$DIR/fwupd-arm-hsi.patch" ||
  fail "fwupd-arm-hsi.patch missing non-x86 IOMMU domain check"
grep -qF 'fu_security_attrs_remove_all(self->host_security_attrs)' "$DIR/fwupd-arm-hsi.patch" ||
  fail "fwupd-arm-hsi.patch missing on-demand IOMMU cache invalidation"
grep -qF 'fu_apple_silicon_plugin_btrfs_root_luks' "$DIR/fwupd-arm-hsi.patch" ||
  fail "fwupd-arm-hsi.patch missing multi-device Btrfs root LUKS verification"
grep -qF 'fu_linux_swap_unescape_path' "$DIR/fwupd-arm-hsi.patch" ||
  fail "fwupd-arm-hsi.patch missing /proc/swaps octal unescaping"
grep -qF 'BTRFS_IOC_FS_INFO' "$DIR/fwupd-btrfs-swap.patch" &&
  grep -qF 'BTRFS_SUPER_MAGIC' "$DIR/fwupd-btrfs-swap.patch" &&
  grep -qF 'saw_slave && all_encrypted' "$DIR/fwupd-btrfs-swap.patch" &&
  grep -qF 'if (num_devices != 1)' "$DIR/fwupd-btrfs-swap.patch" ||
  fail "fwupd-btrfs-swap.patch missing Btrfs magic / single-device / all-slaves guards"
pass "carried patch safety invariants"

# 4. Verify build() enables HSI and meson self-tests while keeping ALARM flags
grep -qF -- '-D hsi=enabled' "$DIR/PKGBUILD" || fail "PKGBUILD must pass -D hsi=enabled"
grep -qF -- '-D efi_binary=false' "$DIR/PKGBUILD" || fail "PKGBUILD must pass -D efi_binary=false"
grep -qF -- '-D man=false' "$DIR/PKGBUILD" || fail "PKGBUILD must pass -D man=false"
grep -qF -- '-D tests=true' "$DIR/PKGBUILD" || fail "PKGBUILD must enable meson unit tests"
grep -qF -- '-D umockdev_tests=disabled' "$DIR/PKGBUILD" || fail "PKGBUILD must disable umockdev tests"
grep -qF -- '--fuzz=0' "$DIR/PKGBUILD" || fail "PKGBUILD prepare() must use patch --fuzz=0"
pass "PKGBUILD meson options and strict patch flags"
