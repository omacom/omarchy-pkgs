# ffmpeg (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/ffmpeg` (`2:9.1-4` -> `2:9.1-4.1`, `epoch=2`) carrying Aurora's V4L2 mem2mem codecs and fixes plus H.264 V4L2 colorimetry forwarding and device-probe format reset. `x86_64` stays on Arch's official `extra/ffmpeg`.

## Patches carried

1. `0001-Add-av_stream_get_first_dts-for-Chromium.patch`: Arch/ALARM ABI compatibility for Chromium and Qt WebEngine.
2. `0002-fix-build-with-vulkan-headers-1.4.370.patch`: Upstream FFmpeg `8538c65284` build fix for Vulkan-Headers 1.4.370+.
3. `0003-avcodec-v4l2_buffers-use-the-driver-s-strides-for-si.patch`: Use driver-reported `bytesperline` for single-buffer multi-plane formats, clamp copies to `frame->height`, zero trailing padding, copy planar multi-plane formats (`NV12M`/`YUV420M`/`NV16M`) from `frame->data[i]` instead of `frame->buf[i]`, validate single-buffer capture geometry before populating `frame->buf[0]`, and requeue rejected capture buffers so `CAPTURE` cannot stall.
4. `0004-avcodec-v4l2_context-pick-the-raw-V4L2-format-the-dr.patch`: Reject replaced `VIDIOC_TRY_FMT` pixel formats, enumerate all V4L2 fourccs for a requested `AVPixelFormat`, and keep `ctx->format` untouched on failed `TRY_FMT` attempts.
5. `0005-avcodec-v4l2_m2m-add-ProRes-decoder-and-encoder.patch`: `prores_v4l2m2m` hardware decoder and encoder.
6. `0006-avcodec-v4l2_m2m-pass-ProRes-encoder-colour-tags.patch`: Pass ProRes encoder color tags (exact 1:1 V4L2 primary mappings, leaving Display P3 `AVCOL_PRI_SMPTE432` unmapped rather than mislabeling its white point as `V4L2_COLORSPACE_DCI_P3`) to V4L2 `S_FMT`.
7. `0007-ffmpeg-first-packet-headers.patch`: Defer global-header stream initialization for H.264/HEVC encoders that emit SPS/PPS/VPS with the first packet (fixes MP4/MKV muxing with `h264_v4l2m2m`/`hevc_v4l2m2m`).
8. `0008-ffmpeg-v4l2-early-eof.patch`: Avoid draining a V4L2 M2M encoder whose output queue never started.
9. `0009-ffmpeg-v4l2-output-color.patch`: Forward encoder output colorimetry and full/limited quantization range for HEVC/ProRes, map explicit unmapped primaries (such as Display P3 `AVCOL_PRI_SMPTE432`) paired with explicit transfer and matrix tags to `V4L2_COLORSPACE_RAW` (emitting unspecified primaries code `2` instead of wrong DCI-P3 `11` or BT.709 `1`), otherwise preserve driver-negotiated colorspace for partial tags (including unmapped primaries like `AVCOL_PRI_FILM` + full range without transfer/matrix), handle single-planar `V4L2_CAP_EXT_PIX_FORMAT`, and verify full-range `S_FMT` readback.
10. `0010-ffmpeg-v4l2-mjpeg-decoder.patch`, `0011-ffmpeg-v4l2-mjpeg-encoder.patch`, `0012-ffmpeg-v4l2-mjpeg-size-change.patch`: `mjpeg_v4l2m2m` hardware decoder/encoder:
    - Preserves `AVCOL_SPC_RGB` for RGB capture frames on `V4L2_COLORSPACE_SRGB` + `YCBCR_ENC_601`.
    - Keeps `V4L2_EVENT_EOS` subscribed for all MJPEG drivers while deferring `capture->done` until in-flight MJPEG frames finish (preventing early EOF on both `apple-jpeg` and NXP `mxc-jpeg` when `POLLPRI` precedes `POLLIN`, while preserving EOS-only stream termination).
    - Fixes `poll()` `EINTR` handling (`ret < 0 && errno == EINTR`), handles empty `CAPTURE` `V4L2_BUF_FLAG_ERROR` buffers without prematurely ending drains or double-decrementing `mjpeg_in_flight`, maps both `-q:v` qscale and `-global_quality` 1–100, validates size-change dimensions before tearing down the live context, and uses a dedicated `capture_only_poll` flag (without hijacking `s->draining`) when draining after `VIDIOC_DECODER_CMD(STOP)` failure.
11. `0013-ffmpeg-v4l2-hevc-p010.patch`: 10-bit `p010le` input and HEVC Main 10 profile selection for `hevc_v4l2m2m`.
12. `0014-ffmpeg-v4l2-h264-color-and-probe-reset.patch`:
    - Reset `s->output.format`, `s->capture.format`, and queue types between `/dev/video*` probes in `v4l2_probe_driver()` so an earlier device (such as `apple-jpeg` returning `V4L2_COLORSPACE_SRGB` / `YCBCR_ENC_601` / `FULL_RANGE` / `XFER_FUNC_SRGB` on `TRY_FMT(NV12)`) never leaks colorimetry or layout fields into the next probed encoder or decoder.
    - For encoders, probe and select coded `CAPTURE` before `OUTPUT`, verify the driver accepts the requested pixel format (so `hevc_v4l2m2m` with `p010le` skips NV12-only encoders), and verify full-range acceptance during probing when `hevc_v4l2m2m` requests `AVCOL_RANGE_JPEG` (so multi-encoder setups skip limited-only encoders).
    - Wire `AV_CODEC_ID_H264` into `v4l2_set_encoder_output_color()` strictly for non-full-range inputs (`AVCOL_RANGE_MPEG` and `AVCOL_RANGE_UNSPECIFIED`). Keep `h264_v4l2m2m` `.color_ranges = AVCOL_RANGE_MPEG` and leave `AVCOL_RANGE_JPEG` H.264 behavior identical to upstream FFmpeg 9.1 so neither `apple-ave` on `linux-aurora 7.3.0.aurora24-1` nor affected Pi 4 `bcm2835-codec` firmware enters a new unverified full-range H.264 path, while non-Apple callers are not newly rejected. Full-range H.264 can be enabled in a coordinated follow-up once kernel H.264 SPS VUI support is paired.

## Non-Apple aarch64 impact

- `0003`, `0004`, `0007`, `0008`, `0014` probe-reset and multi-encoder selection fix general V4L2 M2M and muxing bugs across all `aarch64` boards.
- `0005`/`0010`/`0011` only activate when a V4L2 driver exposes `V4L2_PIX_FMT_PRORES` or `V4L2_PIX_FMT_JPEG`/`MJPEG`; `0010` keeps `AVCOL_SPC_RGB` for RGB capture formats such as Raspberry Pi `bcm2835-codec`.
- `0009`/`0014` keep untagged H.264/HEVC encodes on `V4L2_*_DEFAULT` and keep `h264_v4l2m2m` auto-negotiating limited range for full-range inputs so existing transcodes on limited-only drivers do not regress.
- `provides=()` matches Arch Linux ARM `extra/ffmpeg` (`libavcodec.so`, `libavdevice.so`, `libavfilter.so`, `libavformat.so`, `libavutil.so`, `libswresample.so`, `libswscale.so`); `replaces=()` and `conflicts=()` are empty.

## Retirement

Retire this shadow once upstream FFmpeg and Arch Linux ARM's `extra/ffmpeg` ship the V4L2 M2M ProRes/MJPEG/HEVC-P010 codecs, H.264/HEVC colorimetry forwarding, and probe-time format reset:

1. Verify `extra/ffmpeg` on `edge`, `rc`, and `stable` `aarch64` snapshots carries all fixes above and strictly outranks the highest `ffmpeg` version published by Omarchy across all channels (`vercmp "$alarm_ver" "$omarchy_highest_ver" > 0`, accounting for any `sync-rebuilds` bumps such as `2:9.1-5.1`). If Omarchy's version is still equal or newer, wait for the next Arch Linux ARM `extra/ffmpeg` release/rebuild before retiring so `pacman -Syu` upgrades users back onto official `extra/ffmpeg` rather than leaving the unpublished Omarchy build and its SONAME pins installed.
2. Remove `pkgbuilds/ffmpeg`, its `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `ffmpeg` from the Omarchy `aarch64` channels.
