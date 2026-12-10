# btop

Arch Linux ARM's `extra/btop`, rebuilt on `aarch64` with three patches enabling Linux `aarch64` GPU support, native Apple Silicon AGX GPU monitoring, and native Qualcomm Adreno (`msm`) GPU + Hexagon HTP NPU monitoring. `[omarchy]` comes before `[extra]` in Omarchy's `pacman.conf`, so `aarch64` machines take this build instead of Arch Linux ARM's (`GPU_SUPPORT=false`), while `x86_64` machines stay on Arch's official `extra/btop`.

## The patches

1. `0001-linux-aarch64-gpu-support-intel-guard.patch` (fixes `aristocratos/btop#1857`): guards `Gpu::Intel` behind `INTEL_GPU_SUPPORT` (x86/x86_64 only) and defaults `GPU_SUPPORT=true` on Linux `aarch64` in both `Makefile` and `CMakeLists.txt`. Without it, `make` on `aarch64` fails to compile Intel's `intel_gpu_top` C sources or disables GPU support altogether.
2. `0002-linux-agx-gpu-collector.patch` (evolves `aristocratos/btop#1984`, crediting `@joshuaswarren`): adds the `Gpu::Agx` Linux collector reading unprivileged `drm/asahi` sysfs (`agx_stats` and `gpu_memory`) and `macsmc_hwmon` / `macsmc_soc_die` temperatures. Supports both `linux-aurora` 7.3 schemas:
   - Legacy G13/G14 (`M1`, `M2`): `busy_ns` delta utilization, `requested_frequency_hz`, `gpu_memory` (`user_resident + kernel_resident` / `limit`), `power_mw` with auto-expanding ceiling, and `macsmc_hwmon` GPU die peak temperature with `SoC Die Temperature` idle fallback.
   - Qualified G17/M3 (`MacBook Neo`, `M3`, `M4`, `M5`, `M6`): `busy_ns` delta or `util_device_percent`, `achieved_frequency_hz`, `gpu_memory` (handling `limit == 0` safely by hiding `mem_total` while retaining `mem_used`), `macsmc_hwmon` GPU / `SoC die Tg*` peak temperature (ignoring power-gated sentinels / `ENODATA`) with curated SoC die fallbacks (`SoC Die Temperature`, `CPU Die Max`, `macsmc_soc_die`, `SoC Die TCMb`, `SMC TCMb`, `CPU TCMb`) and disabling `temp_info` at init if no sensor produces a valid reading.
3. `0003-linux-qualcomm-adreno-hexagon-collectors.patch`: adds `Gpu::Adreno` and `Gpu::Hexagon` Linux collectors, `qualcomm` (plus `adreno`/`hexagon`/`npu` aliases) to `shown_gpus`, and clean `NPU`/`npu` UI labels so NPU devices render as `npu`/`NPU` (with `HVX`/`HMX` engine meters) rather than `gpu1`/`GPU1`:
   - `Gpu::Adreno`: probes `/dev/dri/renderD*`/`card*` via Linux DRM UAPI (`DRM_IOCTL_VERSION` + `DRM_IOCTL_MSM_GET_PARAM`) and `/sys/class/devfreq` (`cur_freq` and `qcom,adreno-*` fallback), computes interval GPU utilization and resident memory from `/proc/*/fdinfo/*` (`drm-driver: msm`, deduplicated by `drm-client-id`), reads peak `gpu*` thermal zone temperatures with critical trip-point scaling, and reports unified system memory via `sysinfo()`. Zero extra library dependencies.
   - `Gpu::Hexagon`: detects running `cdsp` remoteproc / `/dev/fastrpc-cdsp`, dynamically resolves the Hexagon HTP generation (`v68`/`v69`/`v73`/`v75`/`v79`/`v81`, fallback `"Qualcomm Hexagon NPU"`) from `/sys/devices/soc0/soc_id` and `/sys/firmware/devicetree/base/compatible`, reads `nsp*`/`cdsp*` thermal zones, and dynamically loads `libcdsprpc.so.1` via `dlopen()` to query live NPU%, CDSP MHz, HVX%, and HMX% through FastRPC `sysmonquery` (using a brief slot-0 dodge on open so inference workloads keep FastRPC slot 0, and falling back cleanly to thermal-only mode when `libcdsprpc` or exclusive `sysmonquery` access is unavailable).

All interfaces read by `Gpu::Agx` and `Gpu::Adreno` are unprivileged (`drm/asahi` sysfs is `0444`; Adreno uses standard render-node DRM ioctls, sysfs, and `/proc` fdinfo), and `Gpu::Hexagon` requires only normal access to `/dev/fastrpc-cdsp` when present — no `setcap` capabilities are required.

## Evidence

- `m1-pro` (`Apple M1 Pro`, `linux-aurora 7.3.0-0testedgeC-1-ARCH`): `make` and `cmake` built with zero warnings under GCC 16.1.1 (`-Wall -Wextra -pedantic`); all 238 CTest unit tests (including 9 `agx_gpu.*` suites) passed; unprivileged `btop` displayed `Apple M1 Pro GPU` with live utilization, frequency (`389 MHz` idle -> `1296 MHz` under GLES3 load), VRAM, power, and die temperature, and survived repeated `SIGUSR2` theme reloads cleanly.
- `neo` (`MacBook Neo` / `A18 Pro`, `linux-aurora 7.3.0-0testedgeC-1-ARCH`): verified qualified `agx_stats`, `gpu_memory`, and `macsmc_hwmon` schema handling.
- `box` (`x86_64`, GCC 16.2.1): verified both patches compile cleanly with `-DGPU_SUPPORT -DINTEL_GPU_SUPPORT` and zero warnings.
- `hp-omnibook-5` (`Qualcomm Snapdragon X Plus X1P-42-100`, `7.3.6-51-omarchy`): `0001`, `0002`, and `0003` all applied cleanly at `--fuzz=0`; `make` and `cmake` built with zero warnings under GCC 16.1.1 (`-Wall -Wextra -pedantic`); all 22 CTest unit test cases (including 12 `agx_gpu.*` and 7 `qualcomm_gpu_npu.*` suites) passed; unprivileged `btop` detected `Adreno X1-45` (`gpu0`) and `Hexagon HTP v73 NPU` (`npu`) with clean `GPU`/`NPU` labels, verified live `sysmonquery` (NPU%/MHz/HVX%/HMX%) as well as graceful thermal-only fallback when another `sysmonquery` client is active, and survived repeated `SIGUSR2` theme reloads cleanly.

## Updates

Updates are reviewed (`"review": true`): a new upstream release opens a draft PR. Before marking one ready:

- Check whether the release includes these patches (Linux `aarch64` `GPU_SUPPORT` gating, the Linux `Gpu::Agx` collector, and the Qualcomm Adreno/Hexagon collectors). All patches are applied with `--fuzz=0`, so changed surrounding lines fail loudly at `prepare()`. If all carried patches have merged into the release, retire the carry instead.
- `bin/check-shadowed` goes red when Arch Linux ARM's version passes this one; treat that as the prompt to update the carry or retire it.
- Compare Arch's [PKGBUILD](https://gitlab.archlinux.org/archlinux/packaging/packages/btop) for new options, dependencies, or patches.
- Set `pkgrel` to Arch Linux ARM's current `pkgrel` with `.1` after it (`1.1`), so this build outranks the Arch build it replaces and yields cleanly to Arch's next build.

## Retiring the carry

Drop this recipe once Arch Linux ARM ships an upstream `btop` release containing these patches with `GPU_SUPPORT=true` on `aarch64`. Deleting the directory is not enough: the published package keeps shadowing Arch Linux ARM's until a maintainer unpublishes it from each channel (see *Retire a package* in the repository README).
