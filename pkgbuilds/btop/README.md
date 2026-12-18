# btop

Arch Linux ARM's `extra/btop`, rebuilt on `aarch64` with three upstream-bound patches enabling Linux `aarch64` GPU support, native Apple Silicon AGX GPU monitoring, and guarding Linux battery remaining-time calculation against `"Not charging"` / zero-rate division overflow on `aarch64`. `[omarchy]` comes before `[extra]` in Omarchy's `pacman.conf`, so `aarch64` machines take this build instead of Arch Linux ARM's (`GPU_SUPPORT=false`), while `x86_64` machines stay on Arch's official `extra/btop`.

## The patches

1. `0001-linux-aarch64-gpu-support-intel-guard.patch` (fixes `aristocratos/btop#1857`): guards `Gpu::Intel` behind `INTEL_GPU_SUPPORT` (x86/x86_64 only) and defaults `GPU_SUPPORT=true` on Linux `aarch64` in both `Makefile` and `CMakeLists.txt`. Without it, `make` on `aarch64` fails to compile Intel's `intel_gpu_top` C sources or disables GPU support altogether.
2. `0002-linux-agx-gpu-collector.patch` (evolves `aristocratos/btop#1984`, crediting `@joshuaswarren`): adds the `Gpu::Agx` Linux collector reading unprivileged `drm/asahi` sysfs (`agx_stats` and `gpu_memory`) and `macsmc_hwmon` / `macsmc_soc_die` temperatures. Supports both `linux-aurora` 7.3 schemas:
   - Legacy G13/G14 (`M1`, `M2`): `busy_ns` delta utilization, `requested_frequency_hz`, `gpu_memory` (`user_resident + kernel_resident` / `limit`), `power_mw` with auto-expanding ceiling, and `macsmc_hwmon` GPU die peak temperature with `SoC Die Temperature` idle fallback.
   - Qualified G17/M3 (`MacBook Neo`, `M3`, `M4`, `M5`, `M6`): `busy_ns` delta or `util_device_percent`, `achieved_frequency_hz`, `gpu_memory` (handling `limit == 0` safely by hiding `mem_total` while retaining `mem_used`), `macsmc_hwmon` GPU / `SoC die Tg*` peak temperature (ignoring power-gated sentinels / `ENODATA`) with curated SoC die fallbacks (`SoC Die Temperature`, `CPU Die Max`, `macsmc_soc_die`, `SoC Die TCMb`, `SMC TCMb`, `CPU TCMb`) and disabling `temp_info` at init if no sensor produces a valid reading.
3. `0003-linux-battery-zero-power-guard.patch`: fixes a Linux battery remaining-time overflow that manifests visibly on `aarch64` as `106751991167300d 15:30` (`INT64_MAX` seconds) whenever a battery reports `status: Not charging` (e.g. plugged in at a charge-control limit) or `power_now`/`current_now == 0`. Excludes `"not charging"` from the time-to-empty path, routes all four energy/charge rate calculations through `Cpu::compute_battery_seconds()` with zero-rate, finiteness, and `numeric_limits<long>::max()` bounds checks (changing unreadable rate fallbacks from `"1"` to `"0"`), and adds `battery.*` GoogleTest coverage.

All interfaces read by `Gpu::Agx` are world-readable (`0444`), so no `setcap` capabilities are required on Apple Silicon.

## Evidence

- `m1-pro` (`Apple M1 Pro`, `linux-aurora 7.3.0-0testedgeC-1-ARCH`): `make` and `cmake` built with zero warnings under GCC 16.1.1 (`-Wall -Wextra -pedantic`); all 238 CTest unit tests (including 9 `agx_gpu.*` suites) passed; unprivileged `btop` displayed `Apple M1 Pro GPU` with live utilization, frequency (`389 MHz` idle -> `1296 MHz` under GLES3 load), VRAM, power, and die temperature, and survived repeated `SIGUSR2` theme reloads cleanly.
- `neo` (`MacBook Neo` / `A18 Pro`, `linux-aurora 7.3.0-0testedgeC-1-ARCH`): verified qualified `agx_stats`, `gpu_memory`, and `macsmc_hwmon` schema handling.
- `box` (`x86_64`, GCC 16.2.1): verified both patches compile cleanly with `-DGPU_SUPPORT -DINTEL_GPU_SUPPORT` and zero warnings.
- `hp-omnibook-5` (`Qualcomm Snapdragon X Plus X1P-42-100`, `7.3.8-23-omarchy`, `qcom-battmgr-bat` at 79% / `status: Not charging` / `power_now: 0`): `0001`, `0002`, and `0003` applied cleanly at `--fuzz=0`; `make` and `cmake` built with zero warnings under GCC 16.1.1 (`-Wall -Wextra -pedantic`); all 18 CTest unit tests (including 12 `agx_gpu.*` and 3 `battery.*` suites) passed; live `btop` header changed from `BAT○ 79% ... 106751991167300d 15:30 0.00W` to `BAT○ 79% ... 0.00W`.

## Updates

Updates are reviewed (`"review": true`): a new upstream release opens a draft PR. Before marking one ready:

- Check whether the release includes all carried upstream patches (Linux `aarch64` `GPU_SUPPORT` gating, the Linux `Gpu::Agx` collector, and the Linux battery zero-power guard). All patches are applied with `--fuzz=0`, so changed surrounding lines fail loudly at `prepare()`. If all patches have merged into the release, retire the carry instead.
- `bin/check-shadowed` goes red when Arch Linux ARM's version passes this one; treat that as the prompt to update the carry or retire it.
- Compare Arch's [PKGBUILD](https://gitlab.archlinux.org/archlinux/packaging/packages/btop) for new options, dependencies, or patches.
- Set `pkgrel` to Arch Linux ARM's current `pkgrel` with `.1` after it (`1.1`), so this build outranks the Arch build it replaces and yields cleanly to Arch's next build.

## Retiring the carry

Drop this recipe once Arch Linux ARM ships an upstream `btop` release containing both patches with `GPU_SUPPORT=true` on `aarch64`. Deleting the directory is not enough: the published package keeps shadowing Arch Linux ARM's until a maintainer unpublishes it from each channel (see *Retire a package* in the repository README).
