# omarchy-googlebook-boot

Standalone Depthcharge boot tooling for Mica, the Dell XPS 13 DX13267 Googlebook. This is not the Windows-firmware XPS 13 9345. It contains no Dell support bundle, audio configuration, fingerprint integration or installer enablement.

## Deployment hold and recovery prerequisite

**Do not deploy this package to a laptop until external rescue and hardware qualification have been separately authorized and completed.** Local fixture tests and package CI do not qualify a boot chain. Before installation, independently prove an external rescue medium boots this exact machine, can unlock and mount its installed root, and can restore known-good boot images. Save a tested partition map and external copies of the original slot images and vbmeta. This preparation does not authorize any laptop access, partition writes, slot switching, firmware modification or reboot.

The image layout derives from historical Mica experiments. This revision has not been hardware-tested; matching earlier golden images is an optional test, not an assumed result. The ordinary upstream USB installer is not claimed to boot or repair this board today.

## What it writes

A Googlebook's coreboot/Depthcharge firmware consumes Android-style images, not UEFI UKIs or Limine. The package builds the following from the installed `linux-omarchy`, its mkinitcpio initramfs, `linux-omarchy-dtbs`, and Limine command-line configuration:

| Partition | Holds |
| --- | --- |
| `boot_a` | Legacy-lz4 kernel, Android boot image v4 |
| `vendor_boot_a` | mkinitcpio initramfs and command line, vendor boot v4 |
| `init_boot_a` | Empty archive required and appended by Depthcharge |
| `dtbo_a` | Board DTB and empty overlay, Android DT table v1 |

Writes go only to slot A. The tool never writes slot B, vbmeta, the GPT or userdata, and it does not switch the active firmware slot. It resolves labels on the running root's single backing disk, requires the root ancestry to include only `userdata`, strips Btrfs subvolume suffixes with `findmnt --nofsroot`, and refuses multi-device Btrfs, multiple backing disks and missing or duplicate partition labels. The installed package database selects exactly one kernel image; retained unowned module trees cannot win selection. Update refuses an initramfs for a different kernel version, and rebuild refuses ambiguous package-owned images rather than guessing. The selected DTB must advertise the running board's compatible string.

Root execution restarts through an empty, allowlisted environment, not a caller-trusted marker: privileged Bash alone would still allow `BASH_ENV`, exported functions, mkinitcpio overrides and Python import overrides to reach ordinary child processes. Fixture overrides are available only to unprivileged callers. Runtime input tracking uses only fixed `/usr/bin` files whose complete ancestry is trusted; a missing, symlinked or writable helper is an error once either runtime helper or digest state exists. A genuinely standalone installation with neither helper nor digest state keeps the direct board-tool path. The tracked integration negotiates `mica-input-tracking-v1` from **both** `omarchy-boot-sync-initcpio --capabilities` and `omarchy-boot-rebuild --initramfs --capabilities`. These are read-only probes; the unusual rebuild query is deliberately an invalid import operand in released runtimes, which reject it before discovery/build/recording. A bare unknown rebuild flag is not safe to probe on old runtimes: they treat it as a kernel name. Missing, mixed, unknown or failing ABI replies are not silently accepted.

Released Omarchy v4.6.3 has no Mica rebuild support and rejects the ABI queries and `--check` with usage status 2 (and no stdout), while `--print-hash` still produces a valid digest. Only that legacy protocol, with no pending modern/unknown tracked build, selects compatibility mode. Here the package runs its own full `rebuild` for every eligible hook and provisioning cleanup/restoration; it neither invokes the old runtime rebuild (which can succeed without building Mica) nor calls its permissive `--record`. A legacy digest is left unchanged and no new digest is invented. Before building, compatibility mode atomically writes `legacy-untracked-v1` to the existing pending marker under the runtime rebuild lock, then acquires the board lock. That exact regular-file marker permits legacy retries, but modern, unknown, unreadable or symlinked markers refuse compatibility; pending is rechecked under the lock, not only at preflight. The old runtime never clears the marker. The modern runtime treats it as pending even if the old digest matches, and only a successful tracked rebuild clears it. Thus a failed legacy build remains untracked, and a runtime-last upgrade cannot mistake an inherited/old-runtime post-hoc record for consumed inputs; a modern tracking/check failure is never a reason to fall back. A pre-contract development build of #23092 implements `--check` but lacks the paired ABI: update that runtime coherently, rather than treating a stale/missing modern record as legacy success.

Either installation order is safe: boot-package-first keeps released-runtime builds working without pretending they have modern records; runtime-first uses the tracked boundary immediately. On installing the modern ABI after legacy builds, pending state must be rebuilt and recorded by the runtime, even when the digest bytes already match. No future release number or README-only dependency is assumed. This is still a companion to unmerged #23092, not evidence of its deployment.

All four images are built and padded in private staging before the first write. Every image must fit its partition. Changes are written in order `dtbo_a`, `init_boot_a`, `vendor_boot_a`, `boot_a`; each is flushed and compared against its complete staged bytes. Slot B and vbmeta are hashed before and after an update; a failed pre-write snapshot aborts before writing, and a failed post-write snapshot is an error, never a successful comparison of empty digests. A readback failure aborts further writes; it does not undo earlier writes.

**The four-partition A-slot update is non-atomic.** A power failure, full disk, write failure or readback failure can leave a mixed or unbootable slot. Filesystem snapshots do not include these raw partitions: snapshot rollback is not boot rollback. B is left untouched but is not validated, selected, or promised to be a fallback. Recovery requires the separately tested external rescue path and known-good images; a failed write cannot promise that rerunning a command will recover it.

## Consequential installation and upgrade hooks

There is no `.install` script that writes boot images. Nevertheless, **installation and normal upgrades are consequential**:

- The mkinitcpio post hook calls `omarchy-googlebook-boot update --hook` after `/boot/initramfs-linux-omarchy.img` is built. Other initramfs paths are ignored.
- A PostTransaction pacman hook calls the same command after a DTB, packaged image/tool input, or `/etc/mkinitcpio.conf.d/*.conf` changes, after `90-mkinitcpio-install`.
- When Omarchy's paired `mica-input-tracking-v1` runtime ABI is installed, `update --hook` first runs its fixed, trusted `/usr/bin/omarchy-boot-sync-initcpio --pacman-hook` and `--check`. Changed or pending inputs rebuild through `omarchy-boot-rebuild`, which captures the pre-build digest, builds and verifies through this board tool, then records only the consumed inputs. This does not depend on a simultaneous settings upgrade. An external kernel/initramfs rebuild without that digest boundary can require one additional runtime rebuild; an unchanged recorded input set does not. Synchronization runs before the board lock, and its inner board rebuild uses `--nopost` and an update without `--hook`, avoiding recursion and lock inversion. The ordinary image repack still runs for DTB/tool changes even when initcpio inputs are unchanged.
- `--hook` skips machines without Google device-tree compatibles, and skips incomplete installs without configured `root=`. An unknown Google board or failed safety check is an error, not a successful skipped update. A qualifying Mica install with `root=` can therefore write slot A as part of installing this package.
- The recipe conflicts with `limine-mkinitcpio-hook` and `omarchy-boot-systemd`: their UKI hooks are not this boot chain, and the latter shadows Arch's mkinitcpio kernel-install hook, which would leave the plain initramfs stale. This changes the package set on installation and needs maintainer review. It adds no provides/replaces ownership approval.
- `rebuild` replaces the linux-omarchy preset with a default initramfs-only preset, copies the selected kernel to `/boot/vmlinuz-linux-omarchy`, runs mkinitcpio with `--nopost`, then updates A. It validates board, disk and kernel before these changes. Updates are serialized by a lock, including the rebuild.

Chroots/offline image builds are not blanket no-ops: device-tree data can be visible through bind mounts, and disk discovery uses the mounted root. Do not install or invoke this tooling in a mounted real system as an image-building shortcut. The architecture-independent `pack` command does not resolve or write partitions.

## Commands

```
omarchy-googlebook-boot status
omarchy-googlebook-boot verify
sudo omarchy-googlebook-boot update
sudo omarchy-googlebook-boot rebuild
omarchy-googlebook-boot pack OUTDIR KERNEL INITRAMFS DTB CMDLINE
omarchy-googlebook-boot boards
```

`build OUTDIR` uses the installed system; `pack` accepts explicit files on any architecture. Output directories must be new so stale images and pre-existing output symlinks cannot be reused. Use ordinary unprivileged commands for offline packing. Installed files are interpreted as root-trusted inputs, never sourced as shell command-line configuration.

The command line reads `KERNEL_CMDLINE[default]` assignments from `/usr/share/limine-entry-tool.d/*.conf`, `/etc/limine-entry-tool.conf`, `/etc/limine-entry-tool.d/*.conf`, then `/etc/default/limine`. It adds `clk_ignore_unused`, `pd_ignore_unused`, `mem_sleep_default=s2idle`, `iommu.passthrough=0` and `console=tty0` unless already configured. It must fit in 2047 bytes. Installed-system builds require `root=`; explicit packing permits installer command lines without it.

## Lifecycle and reset

Entrypoints in `/usr/lib/omarchy/googlebook-boot` serve Omarchy's lifecycle dispatcher: provision prepare/commit/verify, LUKS slot records, update verify/takeover, and setup boot. Provision commit first preflights the board/disk/kernel and any installed runtime helpers, then removes the staged unlock and rebuilds. With the tracked runtime ABI present, both the cleanup rebuild and any restoration rebuild go through `omarchy-boot-rebuild`, so removing the tracked provisioning drop-in cannot leave a stale input digest. No post-hoc recording of an unobserved build is performed. On later failure it attempts to restore staged configuration for a retry. That attempt is **not** atomic boot rollback and may itself fail. Verification remains read-only and fails closed on unreadable boot images or indeterminate staged-unlock state. The separate next-selected-Android-slot gap remains open; input-digest correctness does not establish firmware slot selection.

Factory reset is unsupported: `reset-prepare`, `reset-verify`, and `reset-commit` all fail before attempting reset; `reset-rollback` is a no-op because prepare changes nothing. No snapshot-rollback support is supplied by this package.

## Tests

```
./test.sh
REQUIRE_IMAGE_TESTS=1 ./test.sh
```

The always-run safety/control tests need Bash, coreutils and util-linux. Upstream root CI checks that root ignores fixture overrides, then drops to nobody; production root safety is never weakened for tests. Real pack/unpack and file-backed write integration requires `android-tools`, `mkinitcpio`, `dtc`, `lz4`, `zstd`, `libarchive`, and `cryptsetup`. Missing tools are explicitly reported as **SKIP integration**, while safety/control tests still run. `REQUIRE_IMAGE_TESTS=1` makes missing tools an error. The PKGBUILD's `check()` enforces this mode in every ordinary native package build; the smaller base self-test environment is not the only CI gate. No test installs dependencies, accesses host block devices or uses ARM emulation. All mutable fixtures live in private temporary directories.

The complete suite exercises real boot/vendor/init unpacking and DT-table parsing, reproducible builds, wrong board/DTB, oversized images and command lines, retained/ambiguous kernels, Btrfs and ambiguous disk discovery, preflight preservation, readback abort, idempotent A updates, untouched guards, staged unlock, hook dispatch and reset refusal. Optional `OMARCHY_GOOGLEBOOK_BOOT_GOLDEN` points to separately hardware-proven `Image`, `boot.img`, `vendor_boot.img`, `dtbo.img`, `mica.dtb`, and `overlay.dtbo`; no such result is claimed unless that mode actually ran.
