# vmaf (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/vmaf` (`3.2.1-1` -> `3.2.1-1.1`) matching [`aurora-silicon/alarm-aurora/packages/vmaf`](https://github.com/aurora-silicon/alarm-aurora/tree/main/packages/vmaf). `x86_64` remains on Arch's official `extra/vmaf`.

## What this fixes

- Arch Linux ARM's `extra/vmaf 3.2.1-1` is built without `xxd` in `makedepends`, causing Meson to silently compile `libvmaf.so` without its built-in models.
- On stock `aarch64`, calling `vmaf_model_load(..., "vmaf_v0.6.1")` fails with `-22` (`libvmaf WARNING no such built-in model: "vmaf_v0.6.1"`), breaking default VMAF model loading in GStreamer (`gst-plugins-bad` `vmaf` element / `elements_vmaf`) and `ffmpeg -lavfi libvmaf`.
- Adding `xxd` to `makedepends`, passing `-Dbuilt_in_models='true'`, and running `check-default-model.c` in `check()` guarantees the default `vmaf_v0.6.1` model is embedded in `libvmaf.so.3` on `aarch64`.

## Non-Apple aarch64 impact

- Benefits all `aarch64` systems equally: identical `depends=()`, `license=()`, and installed file layout as Arch Linux ARM's `extra/vmaf 3.2.1-1`, with built-in VMAF models present.

## Retirement

Retire this shadow once Arch Linux ARM's `extra/vmaf` embeds built-in models on all `aarch64` channels:

1. Verify `extra/vmaf` on `edge`, `rc`, and `stable` `aarch64` snapshots loads `vmaf_v0.6.1` via `vmaf_model_load()` without a JSON path and strictly outranks the highest `vmaf` version published by Omarchy across all channels (`(( $(vercmp "$alarm_ver" "$omarchy_highest_ver") > 0 ))`).
2. Remove `pkgbuilds/vmaf`, its `release/shadowed-packages.txt`, `release/owners.json`, `.greptile/files.json`, and `docs/upstream-sources.md` entries, and unpublish `vmaf` from the Omarchy `aarch64` channels.
