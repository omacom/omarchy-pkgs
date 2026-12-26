# mesa-aurora-fex-guest

Aurora Mesa (`x86_64` and `i686`) packaged as an immutable read-only EROFS
overlay graphics provider (`/usr/share/guestos/aurora-fex-mesa-layer.erofs`)
for FEX on Apple Silicon Macs running `linux-aurora`.

- Built from the exact `omacom/mesa` commit (`d3ab9bb2a087`) and `epoch:pkgver`
  (`1:27.0.0_devel.20261220.243657.d3ab9bb2a08`) as host `mesa-aurora` and
  `vulkan-aurora` (allowing independent `pkgrel` rebuilds), with exact runtime
  `epoch:pkgver` pinning.
- Ships the Mesa overlay lower layer as a read-only EROFS image loop-mounted
  at `/usr/share/guestos/aurora-fex-mesa-layer` rather than unpacked files in
  a mutable directory, so `pacman -Syu` / `omarchy update` can replace the
  image atomically while x86 programs and background daemons stay running on
  the unlinked old inode.
- **Releasing old images after busy transactions:** if an upgrade or removal
  runs while x86 programs hold `/run/fex-emu/rootfs` busy, the old bind mount
  stays attached so running processes keep their mounted tree and `FEXServer`
  keeps serving `/run/fex-emu/rootfs` (keeping the unlinked old `.erofs`
  image(s) allocated on disk until released). Once those x86 programs exit:
  - If `aurora-fex-mesa.service` is active:
    `sudo systemctl restart aurora-fex-mesa.service` unmounts the stacked old
    bind(s) and releases the deleted image(s).
  - If the service is stopped or `mesa-aurora-fex-guest` was removed (and
    `fex-emu` is still installed): `sudo /usr/lib/fex-emu/aurora-fex-rootfs`
    releases the remaining bind(s) without starting the service.
  - Otherwise (or as a fallback), reboot to release any lingering old images.
- **Transitioning to/from pre-EROFS directory-based builds:**
  - The first upgrade from an older directory-based build still runs that
    package's PreTransaction guard once, so stop running x86 programs and
    Docker containers before installing the initial EROFS update.
  - Before downgrading from an EROFS build to an older directory-based build,
    stop `aurora-fex-mesa.service` first (`sudo systemctl stop
    aurora-fex-mesa.service`) so pacman's pre-hook file-conflict check sees an
    empty `/usr/share/guestos/aurora-fex-mesa-layer` directory, then start it
    again afterward (`sudo systemctl start aurora-fex-mesa.service`) since a
    manually stopped service is not auto-restarted by the downgrade hook.
- Uses the Arch guest root layout (`x86_64` in `/usr/lib`, `i686` in
  `/usr/lib32`, no `usr/lib64`), bundles the `libdisplay-info` SONAME linked by
  `libvulkan_aurora.so` for both architectures, and ships
  `graphics_provider.json` (`graphics_provider_v0`) so Steam's
  `pressure-vessel` / FEX compatibility tool and `fex-emu`'s
  `/run/fex-emu/Config.json` runtime provider mount cleanly over
  `/usr/share/guestos/fex-mesa`.
- Neither guest driver links LLVM, SPIRV-Tools, `lm_sensors`, or `libunwind`,
  so it loads independently of the guest root's library versions.
- Validated post-stage and post-image by `check-fex-guest-payload.py` (with
  unit tests in `test.sh` / `tests/test_fex_guest_payload.py`).
