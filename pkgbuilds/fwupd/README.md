# fwupd (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/fwupd` split package (`fwupd`, `fwupd-docs`, `fwupd-modemmanager`, `2.1.10-2` -> `2.1.10-2.1`) with Host Security ID (`-D hsi=enabled`) enabled on `aarch64` and carrying Aurora's ARM64/Apple Silicon HSI and Btrfs swapfile patches from `aurora-silicon/alarm-aurora`. `x86_64` stays on Arch's official `extra/fwupd`.

Arch Linux ARM builds `extra/fwupd` with `-D hsi=disabled` because upstream `meson.build` restricts HSI to `x86`/`x86_64`, causing `fwupdmgr security` to exit with `Host Security ID (HSI) is not supported` on every `aarch64` installation. All three split packages are shipped together because `fwupd-modemmanager` pins `fwupd=${pkgver}-${pkgrel}`.

## Patches carried

1. `fwupd-arm-hsi.patch` (from `aurora-silicon/alarm-aurora/packages/fwupd`, with additional hardening):
   - Enables `-D hsi=enabled` on `aarch64` while keeping x86-only HSI plugins (`cpu`, `intel-me-pci`, `intel-me-smbios`, `pci-bcr`, and `fu_engine_ensure_security_attrs_supported_cpu()`) gated to `x86`/`x86_64` and reporting `HSI:INVALID:arch[aarch64]` for the aggregate ID while running all individual host security attributes.
   - Adds the `apple-silicon` builtin plugin (`plugins/apple-silicon/`): reports Secure Enclave driver binding (`org.fwupd.hsi.Apple.Sep`), iBoot LocalPolicy Full Security and CTRR policy (`org.fwupd.hsi.Apple.FullSecurity`, `org.fwupd.hsi.Apple.CtrrPolicy`), Aura v1 Stage 1 manifest / Stage 2 signature / enforced boot chain (`org.fwupd.hsi.Apple.Stage1Manifest`, `org.fwupd.hsi.Apple.Stage2`, `org.fwupd.hsi.Apple.BootChain`, reporting `NOT_ENABLED` whenever `state="verified"` is combined with a non-enforcing policy), and direct LUKS root mount status (`org.fwupd.hsi.Linux.RootLuks`, inspecting every member of multi-device Btrfs roots via `BTRFS_IOC_FS_INFO` and `/sys/fs/btrfs/<uuid>/devices/` so mixed LUKS + plaintext roots never pass).
   - Extends `plugins/iommu/` on non-x86 hosts to inspect `/sys/kernel/iommu_groups/*/type` (reporting `DMA`/`DMA-FQ` as enabled, `identity`-only as not enabled, and mixed/missing/unknown as missing data, without registering x86 kernel-cmdline fix/undo hooks), and probes the `iommu` plugin on demand in `fu_engine_ensure_security_attrs()` on non-x86 hosts so sysfs domain `type` changes invalidate cached security attributes without requiring uevents.
   - Hardens `plugins/linux-swap/`: checks `/sys/class/block/zramN/backing_dev` (`none` -> RAM-only zram, absent `backing_dev` on kernels without `CONFIG_ZRAM_WRITEBACK` -> RAM-only when `disksize` exists, non-`none` or missing device -> unknown), parses `/proc/swaps` by whitespace rather than fixed column offset 40, and unescapes Linux `seq_path()` octal escapes (`\040`, `\011`, `\012`, `\134`) before querying swapfile metadata.
   - Fixes `fu_security_attrs_compare()` in `libfwupdplugin/fu-security-attrs.c` to preserve the newer measurement's timestamp and metadata, and fixes `plugins/uefi-capsule/` bootservices variable checks to report `MISSING_DATA` when no EFI variables could be checked or reads were incomplete.
   - Adds meson unit tests: `apple-silicon-self-test` (including multi-device Btrfs root and non-enforcing policy coverage), `iommu-self-test`, `/fwupd/engine/security-attrs-iommu-refresh`, `/linux-swap/mixed`, `/linux-swap/zram-no-writeback`, `/linux-swap/escaped-path`, `/linux-swap/long-path`, `/fwupd/security-attrs/compare`, and `/uefi-capsule/bootservices`.
2. `fwupd-btrfs-swap.patch` (from `aurora-silicon/alarm-aurora/packages/fwupd`, with additional hardening):
   - Resolves single-device Btrfs swapfile backing block devices (`major(devnum) == 0`) via `fstatfs()` (`BTRFS_SUPER_MAGIC`) + `BTRFS_IOC_FS_INFO` and `/sys/fs/btrfs/<fsid>/devices/`, leaving non-Btrfs anonymous swapfiles (such as NFS) to report `NOT_ENCRYPTED` + `ACTION_CONFIG_OS` and refusing multi-device Btrfs filesystems safely as `unknown`.
   - Requires every slave below a stacked block device in `fu_linux_swap_block_has_crypt_below()` to be backed by `CRYPT-` (preventing a RAID1 mirror with a plaintext member from passing as encrypted).
   - Adds `/linux-swap/btrfs`, `/linux-swap/non-btrfs-anonymous`, and `/linux-swap/dm-walker/raid1` unit tests in `plugins/linux-swap/fu-self-test.c`.

## Non-Apple aarch64 impact

- On non-Apple `aarch64` systems (Snapdragon X, Raspberry Pi, generic UEFI ARM64), `plugins/apple-silicon/` checks for `aurora,boot-security-v1` in the device tree and the `apple_sep` platform driver and exits immediately with zero attributes emitted when neither is present.
- All other changes (IOMMU group domain type auditing, zram backing-device verification, long `/proc/swaps` path parsing, Btrfs swapfile dm-crypt resolution, UEFI bootservices read validation, and `fu_security_attrs_compare()` metadata preservation) apply cleanly to all `aarch64` machines.
- Runtime dependencies match Arch Linux ARM `extra/fwupd` plus `tpm2-tss` for the linked `libtss2-esys.so.0` TPM plugin; split-package layout, `provides=(libfwupd.so)`, `backup=()`, sysusers, and polkit rules match Arch Linux ARM `extra/fwupd`.

## Retirement

Retire this shadow once upstream `fwupd` and Arch Linux ARM's `extra/fwupd` ship `aarch64` HSI support and both patch sets:

1. Verify `extra/fwupd` on `edge`, `rc`, and `stable` `aarch64` snapshots carries equivalent upstream `aarch64` HSI, Apple Silicon, IOMMU domain, zram/Btrfs swap, and UEFI bootservices fixes and strictly outranks the highest `fwupd` version published by Omarchy across all channels (`(( $(vercmp "$alarm_ver" "$omarchy_highest_ver") > 0 ))`, accounting for any `sync-rebuilds` bumps).
2. Remove `pkgbuilds/fwupd`, its `docs/upstream-sources.md`, `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `fwupd`, `fwupd-docs`, and `fwupd-modemmanager` from the Omarchy `aarch64` channels.
