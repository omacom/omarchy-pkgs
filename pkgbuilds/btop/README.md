# btop

Arch Linux ARM's `extra/btop`, rebuilt on `aarch64` with two upstream-bound patches enabling Linux `aarch64` GPU support and native Apple Silicon AGX GPU monitoring. `[omarchy]` comes before `[extra]` in Omarchy's `pacman.conf`, so `aarch64` machines take this build instead of Arch Linux ARM's (`GPU_SUPPORT=false`), while `x86_64` machines stay on Arch's official `extra/btop`.

## The patches

1. `0001-linux-aarch64-gpu-support-intel-guard.patch` (fixes `aristocratos/btop#1857`): guards `Gpu::Intel` behind `INTEL_GPU_SUPPORT` (x86/x86_64 only) and defaults `GPU_SUPPORT=true` on Linux `aarch64` in both `Makefile` and `CMakeLists.txt`. Without it, `make` on `aarch64` fails to compile Intel's `intel_gpu_top` C sources or disables GPU support altogether.
2. `0002-linux-agx-gpu-collector.patch` (evolves `aristocratos/btop#1984`, crediting `@joshuaswarren`): adds the `Gpu::Agx` Linux collector reading unprivileged `drm/asahi` sysfs (`agx_stats` and `gpu_memory`) and `macsmc_hwmon` / `apple_pmp` / `macsmc_soc_die` temperatures. Supports both `linux-aurora` 7.3 schemas:
   - Legacy G13/G14 (`M1`, `M2`): `busy_ns` delta utilization, `requested_frequency_hz`, `gpu_memory` (`user_resident + kernel_resident` / `limit`), `power_mw` with auto-expanding ceiling, and `macsmc_hwmon` GPU die peak temperature with `SoC Die Temperature` idle fallback.
   - Qualified G17/M3 (`MacBook Neo`, `M3`, `M4`, `M5`, `M6`): `busy_ns` delta or `util_device_percent`, `achieved_frequency_hz`, `gpu_memory` (handling `limit == 0` safely by hiding `mem_total` while retaining `mem_used`), `macsmc_hwmon` GPU / `SoC die Tg*` peak temperature (ignoring power-gated sentinels / `ENODATA`) with curated SoC die fallbacks (`SoC Die Temperature`, `apple_pmp` `PMP aggregate die hotspot`, `CPU Die Max`, `CPU Die Hottest`, `macsmc_soc_die`, `SoC Die TCMb`, `SMC TCMb`, `CPU TCMb`, then max across per-sensor `SoC die Te*`/`Tp*`) and disabling `temp_info` at init if no sensor produces a valid reading. On models without readable dedicated GPU temperature sensors (such as M4 J604, where `GPU Tg0*` returns `-ENODATA`, and M4 Air J713, which exposes no dedicated GPU hwmon inputs), `btop`'s GPU temperature field reports this SoC die temperature instead of a dedicated GPU die channel.

All interfaces read by `Gpu::Agx` are world-readable (`0444`), so no `setcap` capabilities are required on Apple Silicon.

## Evidence

- `m1-pro` (`Apple M1 Pro`, `linux-aurora 7.3.0-0testedgeC-1-ARCH`): `make` and `cmake` built with zero warnings under GCC 16.1.1 (`-Wall -Wextra -pedantic`); all 238 CTest unit tests (including 9 `agx_gpu.*` suites) passed; unprivileged `btop` displayed `Apple M1 Pro GPU` with live utilization, frequency (`389 MHz` idle -> `1296 MHz` under GLES3 load), VRAM, power, and die temperature, and survived repeated `SIGUSR2` theme reloads cleanly.
- `neo` (`MacBook Neo` / `A18 Pro`, `linux-aurora 7.3.0-0testedgeC-1-ARCH`): verified qualified `agx_stats`, `gpu_memory`, and `macsmc_hwmon` schema handling.
- `m4` (`Apple M4`, J604 / T8132 and J713 / Mac16,12, `linux-aurora 7.3.0`): on J604 all 18 `macsmc_hwmon` `GPU Tg0*` keys return `-ENODATA` (holding `-4.5°C` placeholders even under GPU load), while `apple_pmp` (`PMP aggregate die hotspot`) and `macsmc_hwmon` (`CPU Die Hottest`) expose live SoC die temperatures; on J713 (`Mac16,12`, Aurora 11) live hwmon has no dedicated GPU inputs and falls through `apple_pmp` -> `macsmc_soc_die/temp1_input` -> `max(SoC die Te*/Tp*)` (15 sensors), so `btop`'s GPU temperature field reports SoC die temperature on both models. All 19/19 CTest tests (including 16/16 `agx_gpu.*` GoogleTest suites) pass under GCC 16.1.1 with zero warnings.
- `box` (`x86_64`, GCC 16.2.1): verified both patches compile cleanly with `-DGPU_SUPPORT -DINTEL_GPU_SUPPORT` and zero warnings.

## Updates

Updates are reviewed (`"review": true`): a new upstream release opens a draft PR. Before marking one ready:

- Check whether the release includes both upstream PRs (Linux `aarch64` `GPU_SUPPORT` gating and the Linux `Gpu::Agx` collector). Both patches are applied with `--fuzz=0`, so changed surrounding lines fail loudly at `prepare()`. If both PRs have merged into the release, retire the carry instead.
- `bin/check-shadowed` goes red when Arch Linux ARM's version passes this one; treat that as the prompt to update the carry or retire it.
- Compare Arch's [PKGBUILD](https://gitlab.archlinux.org/archlinux/packaging/packages/btop) for new options, dependencies, or patches.
- Set `pkgrel` to Arch Linux ARM's current `pkgrel` with `.1` after it (`1.1`), so this build outranks the Arch build it replaces and yields cleanly to Arch's next build.

## Retiring the carry

Drop this recipe once Arch Linux ARM ships an upstream `btop` release containing both patches with `GPU_SUPPORT=true` on `aarch64`. Deleting the directory is not enough: the published package keeps shadowing Arch Linux ARM's until a maintainer unpublishes it from each channel (see *Retire a package* in the repository README).
