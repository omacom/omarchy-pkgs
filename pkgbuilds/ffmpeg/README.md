# ffmpeg (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/ffmpeg` (`2:9.1-4` -> `2:9.1-4.1`, `epoch=2`) carrying Aurora's V4L2 mem2mem codecs and fixes plus H.264 V4L2 colorimetry forwarding and device-probe format reset. `x86_64` stays on Arch's official `extra/ffmpeg`.

## Patches carried

1. `0001-Add-av_stream_get_first_dts-for-Chromium.patch`: Arch/ALARM ABI compatibility for Chromium and Qt WebEngine.
2. `0002-fix-build-with-vulkan-headers-1.4.370.patch`: Upstream FFmpeg `8538c65284` build fix for Vulkan-Headers 1.4.370+.
3. `0003-avcodec-v4l2_buffers-use-the-driver-s-strides-for-si.patch`: Use driver-reported `bytesperline` for single-buffer multi-plane formats, clamp copies to `frame->height`, zero trailing padding, and guard descriptor/buffer bounds.
4. `0004-avcodec-v4l2_context-pick-the-raw-V4L2-format-the-dr.patch`: Reject replaced `VIDIOC_TRY_FMT` pixel formats, enumerate all V4L2 fourccs for a requested `AVPixelFormat`, and keep `ctx->format` untouched on failed `TRY_FMT` attempts.
5. `0005-avcodec-v4l2_m2m-add-ProRes-decoder-and-encoder.patch`: `prores_v4l2m2m` hardware decoder and encoder.
6. `0006-avcodec-v4l2_m2m-pass-ProRes-encoder-colour-tags.patch`: Pass ProRes encoder color tags to V4L2 `S_FMT`.
7. `0007-ffmpeg-first-packet-headers.patch`: Defer global-header stream initialization for H.264/HEVC encoders that emit SPS/PPS/VPS with the first packet (fixes MP4/MKV muxing with `h264_v4l2m2m`/`hevc_v4l2m2m`).
8. `0008-ffmpeg-v4l2-early-eof.patch`: Avoid draining a V4L2 M2M encoder whose output queue never started.
9. `0009-ffmpeg-v4l2-output-color.patch`: Forward encoder output colorimetry and full/limited quantization range for HEVC/ProRes, with single-planar `V4L2_CAP_EXT_PIX_FORMAT` handling and full-range readback check.
10. `0010-ffmpeg-v4l2-mjpeg-decoder.patch`, `0011-ffmpeg-v4l2-mjpeg-encoder.patch`, `0012-ffmpeg-v4l2-mjpeg-size-change.patch`: `mjpeg_v4l2m2m` hardware decoder/encoder with safe per-frame size-change restart.
11. `0013-ffmpeg-v4l2-hevc-p010.patch`: 10-bit `p010le` input and HEVC Main 10 profile selection for `hevc_v4l2m2m`.
12. `0014-ffmpeg-v4l2-h264-color-and-probe-reset.patch`:
    - Reset `s->output.format`, `s->capture.format`, and queue types between `/dev/video*` probes in `v4l2_probe_driver()` so an earlier device (such as `apple-jpeg` returning `V4L2_COLORSPACE_SRGB` / `YCBCR_ENC_601` / `FULL_RANGE` / `XFER_FUNC_SRGB` on `TRY_FMT(NV12)`) never leaks colorimetry or layout fields into the next probed encoder or decoder.
    - Wire `AV_CODEC_ID_H264` into `v4l2_set_encoder_output_color()`, partial-tag `colorspace` preservation, `.color_ranges` (`AVCOL_RANGE_MPEG | AVCOL_RANGE_JPEG`), and full-range `S_FMT` verification, matching Apple AVE H.264 VUI colorimetry support (`aurora-silicon/linux#9316`).

## Non-Apple aarch64 impact

- `0003`, `0004`, `0007`, `0008`, `0014` probe-reset fix general V4L2 M2M and muxing bugs across all `aarch64` boards.
- `0005`/`0010`/`0011` only activate when a V4L2 driver exposes `V4L2_PIX_FMT_PRORES` or `V4L2_PIX_FMT_JPEG`/`MJPEG`.
- `0009`/`0014` keep untagged H.264/HEVC encodes on `V4L2_*_DEFAULT` and fail explicitly with `EINVAL` if a caller requests `AVCOL_RANGE_JPEG` on a driver that clamps quantization back to limited range.
- `provides=()` matches Arch Linux ARM `extra/ffmpeg` (`libavcodec.so`, `libavdevice.so`, `libavfilter.so`, `libavformat.so`, `libavutil.so`, `libswresample.so`, `libswscale.so`); `replaces=()` and `conflicts=()` are empty.

## Retirement

Retire this shadow once upstream FFmpeg and Arch Linux ARM's `extra/ffmpeg` ship the V4L2 M2M ProRes/MJPEG/HEVC-P010 codecs, H.264/HEVC colorimetry forwarding, and probe-time format reset:

1. Verify `extra/ffmpeg` on `edge`, `rc`, and `stable` `aarch64` snapshots carries all fixes above and satisfies `vercmp >= 2:9.1-4.1`.
2. Remove `pkgbuilds/ffmpeg`, its `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `ffmpeg` from the Omarchy `aarch64` channels so `pacman -Syu` returns to Arch Linux ARM's `extra/ffmpeg`.
