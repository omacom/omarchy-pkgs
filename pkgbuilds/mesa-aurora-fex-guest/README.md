# mesa-aurora-fex-guest

Aurora Mesa (`x86_64` and `i686`) packaged as a read-only overlay graphics
provider for FEX on Apple Silicon Macs running `linux-aurora`.

- Built from the exact `omacom/mesa` commit (`3f330c97708a`) and `epoch:pkgver`
  (`1:26.3.0_devel.20261207.235908.3f330c97708`) as host `mesa-aurora` and
  `vulkan-aurora` (allowing independent `pkgrel` rebuilds), with exact runtime
  `epoch:pkgver` pinning.
- Uses the Arch guest root layout (`x86_64` in `/usr/lib`, `i686` in
  `/usr/lib32`, no `usr/lib64`), bundles `libdisplay-info.so.3` for both
  architectures, and ships `graphics_provider.json` (`graphics_provider_v0`)
  so Steam's `pressure-vessel` / FEX compatibility tool and `fex-emu`'s
  `/run/fex-emu/Config.json` runtime provider mount cleanly over
  `/usr/share/guestos/fex-mesa`.
- Neither guest driver links LLVM, SPIRV-Tools, `lm_sensors`, or `libunwind`,
  so it loads independently of the guest root's library versions.
- Validated post-stage by `check-fex-guest-payload.py` (with unit tests in
  `test.sh` / `tests/test_fex_guest_payload.py`).
