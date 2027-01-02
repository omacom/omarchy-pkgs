# gst-plugins-bad-libs (aarch64 shadow)

`aarch64`-only shadow of Arch Linux ARM's `extra/gst-plugins-bad-libs` (`1.28.10-3` -> `1.28.10-3.1`) and the five sibling split packages that pin `gst-plugins-bad-libs=$pkgver-$pkgrel` (`gst-plugins-bad`, `gst-plugin-gtk`, `gst-plugin-hip`, `gst-plugin-va`, and `gst-devtools`), carrying the VP9 inter-frame resize error patch from [`aurora-silicon/alarm-aurora/packages/gst-plugins-bad-libs`](https://github.com/aurora-silicon/alarm-aurora/tree/main/packages/gst-plugins-bad-libs). `x86_64` remains on Arch's official `extra/gstreamer` split packages.

## Patches carried

1. `0001-HACK-meson-Disable-broken-tests.patch`:
   - Upstream Arch Linux `extra/gstreamer` test patch disabling known chroot-flaky GStreamer tests.
2. `0001-codecs-vp9-error-on-unsupported-inter-frame-resize.patch`:
   - Modifies `subprojects/gst-plugins-bad/gst-libs/gst/codecs/gstvp9decoder.c` (`gst_vp9_decoder_handle_frame()`).
   - When a stateless hardware decoder reports `!priv->support_non_kf_change` (for example Apple Silicon AVD via `v4l2slvp9dec` / `libva-v4l2-request-avd`) and encounters a non-keyframe VP9 format/resolution change (`!frame_hdr.show_existing_frame && gst_vp9_decoder_is_format_change()`), drains valid buffered frames, propagates non-`GST_FLOW_OK` drain status, posts `GST_ELEMENT_ERROR (STREAM, FORMAT, "VP9 format change requires a keyframe")`, and returns `GST_FLOW_ERROR`.
   - Without this patch, stock `gstvp9decoder` silently drops frames and returns `GST_FLOW_OK`, resuming only if a subsequent keyframe arrives or completing with a truncated `EOS` (`exit 0`) when no later keyframe exists. With this patch, ordinary `playbin`/`decodebin` pipelines that abort on `GST_MESSAGE_ERROR` stop playback at an unsupported inter-frame resize instead of silently dropping frames until a later keyframe, while pipeline owners and applications that handle `GST_STREAM_ERROR_FORMAT` can explicitly react (for example by retrying with a software decoder) instead of seeing silent truncation.

## Split package scope and dependencies

- Arch Linux ARM's `gst-plugins-bad`, `gst-plugin-gtk`, `gst-plugin-hip`, `gst-plugin-va`, and `gst-devtools` all declare an exact `gst-plugins-bad-libs=$pkgver-$pkgrel` dependency, so all six split packages are shadowed together with `gst-plugins-bad-libs=$pkgver-$pkgrel`.
- Unmodified GStreamer sibling packages (`gstreamer`, `gst-plugins-base-libs`, `gst-devtools-libs`, `gst-rtsp-server`) stay on stock Arch Linux ARM (`>=$pkgver` dependencies and listed in `.omarchy/package.json` `rebuild_on` alongside `python`, since `gst-devtools` installs `usr/lib/python*/site-packages/GstDebugViewer`, so `sync-rebuilds` rebuilds this recipe in step with ALARM GStreamer and Python minor-version updates).
- `gst-plugin-va` retains upstream Arch Linux ARM's `replaces=('gstreamer-vaapi<=1.26.10-5')` and `conflicts=('gstreamer-vaapi<=1.26.10-5')` metadata (approved in `release/owners.json`). On `pacman -Syu`, any system still holding legacy `gstreamer-vaapi<=1.26.10-5` will be prompted to replace it with `gst-plugin-va` (defaulting to yes); `gst-plugin-va` ships the modern `va*` elements and does not ship legacy `vaapi*` elements, matching Arch Linux ARM's `extra/gst-plugin-va 1.28.10-3`.
- Unused monorepo subprojects not packaged here (`ugly`, `libav`, `ges`, `python`, `qt5`, `qt6`, `opencv`, `wpe`) are disabled in `meson_options`.

## Non-Apple aarch64 impact

- Stateless VP9 decoders that advertise `support_non_kf_change == TRUE`, keyframe resolution changes, `show_existing_frame` frames, and constant-format inter-frames follow the unmodified path.
- Stateless VP9 decoders on `aarch64` with `support_non_kf_change == FALSE` report `GST_ELEMENT_ERROR (STREAM, FORMAT)` and `GST_FLOW_ERROR` on unsupported inter-frame resizes after draining valid prefix frames; ordinary `playbin` pipelines halt on that error rather than silently dropping frames until a later keyframe, while applications handling `GST_STREAM_ERROR_FORMAT` receive an explicit signal instead of silent truncation.
- Installed libraries, plugins, GIR/typelib metadata, pkg-config files, and tools match Arch Linux ARM's split manifests for all six packages.

## Retirement

Retire this shadow once upstream GStreamer and Arch Linux ARM's `extra/gstreamer` split packages ship the VP9 inter-frame resize error fix:

1. Verify Arch Linux ARM `extra/gst-plugins-bad-libs` on `edge`, `rc`, and `stable` `aarch64` snapshots includes `0001-codecs-vp9-error-on-unsupported-inter-frame-resize.patch` (or upstream equivalent) and strictly outranks the highest `gst-plugins-bad-libs` version published by Omarchy across all channels (`(( $(vercmp "$alarm_ver" "$omarchy_highest_ver") > 0 ))`).
2. Remove `pkgbuilds/gst-plugins-bad-libs`, its `release/shadowed-packages.txt`, `release/owners.json`, `.greptile/files.json`, and `docs/upstream-sources.md` entries, and unpublish all six split packages from the Omarchy `aarch64` channels.
