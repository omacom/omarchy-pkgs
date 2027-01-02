# gst-plugins-good (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/gst-plugins-good` (`1.28.10-3` -> `1.28.10-3.1`) built directly from the upstream GStreamer `1.28.10` tag (`subprojects/gst-plugins-good`, verified via `b2sums`) with the five Aurora V4L2 codec patches for Apple Silicon hardware video engines (AVE, ProRes, JPEG, and scaler). `x86_64` remains on Arch's official `extra/gst-plugins-good`.

Only `gst-plugins-good` is shadowed: no package in Arch Linux ARM's repositories pins `gst-plugins-good` to an exact `pkgver-pkgrel`, and this package depends on `gstreamer>=$pkgver` and `gst-plugins-base-libs>=$pkgver` while disabling `gtk3`, `qt5`, `qt6`, and `rpicamsrc` to match Arch Linux ARM's split layout.

## Patches carried

1. `0001-v4l2-add-ProRes-decoder-and-encoder.patch`:
   - Adds `V4L2_PIX_FMT_PRORES` (`'PRES'`) and `V4L2_CID_MPEG_VIDEO_PRORES_PROFILE` (`V4L2_CID_CODEC_BASE + 658`, variants `proxy`/`lt`/`standard`/`hq`/`4444`/`4444xq`, matching `linux-aurora` uAPI) and registers `v4l2proresdec` and `v4l2proresenc`.
   - Adds an optional `profile_field` on `GstV4l2Codec` (`"variant"` for ProRes, defaulting to `"profile"` for existing codecs).
2. `0002-v4l2videodec-switch-to-a-supported-capture-format-be.patch`:
   - When a stateful decoder reports a preferred CAPTURE pixel format with no GStreamer mapping (such as 16-bit semi-planar 4:2:2 `P216`), switches to the first enumerated CAPTURE format GStreamer supports (such as `NV16`) before `gst_v4l2_object_acquire_format()`.
   - Zeroes `v4l2_fmtdesc` on every `VIDIOC_ENUM_FMT` iteration, resets `pix_mp.num_planes = 0` alongside `plane_fmt` for multi-planar queues, and keeps `gst_v4l2_object_acquire_format()` as the error-reporting path.
3. `0003-v4l2videoenc-offset-DTS-and-set-min-pts-when-B-frames.patch`:
   - Probes `V4L2_CID_MPEG_VIDEO_B_FRAMES` at `start()` and sets `min_pts` to 1000 hours once when B-frames are supported so reordered B-frame encoding (Apple AVE H.264 High / HEVC Main) produces strictly monotonic `DTS <= PTS`, preserves `last_dts` across mid-segment caps changes, drains and resets cleanly on new TIME `GST_EVENT_SEGMENT` boundaries only when B-frame reordering is active and `V4L2_ENC_CMD_STOP` is supported (leaving non-reordering encoders and `ENOTTY` drivers untouched so queued frames are never dropped), and shifts serialized `GST_EVENT_GAP` timestamps (preserving event seqnum with overflow protection).
   - Guards `dts_diff * i` against `guint64` overflow and protects `min_pts_set` / `max_reorder_frames` under `GST_OBJECT_LOCK`.
4. `0004-v4l2-preserve-mplane-output-plane-offsets.patch`:
   - Preserves multi-planar V4L2 OUTPUT plane memory boundaries (`MAX(plane_size[i], pix_mp.plane_fmt[i].sizeimage)`) in `gst_v4l2_object_save_format()` when macroblock-row padding makes `sizeimage` exceed `stride * visible_height` (such as 640x360 or 1920x1080 `NV12M`/`P010M` on Apple AVE), preventing plane 1 from mapping into plane 0's `GstMemory`.
5. `0005-v4l2bufferpool-block-group-released-during-streamoff.patch`:
   - Blocks `group_released_handler` around buffer release in `gst_v4l2_buffer_pool_streamoff()` and the `VIDIOC_STREAMON` rollback loop so synchronously discarded CAPTURE buffers cannot re-enter `gst_v4l2_buffer_pool_qbuf()` and self-deadlock on `GST_OBJECT_LOCK (pool)` during seeking or orphaning.

## Non-Apple aarch64 impact

- Standard V4L2 drivers whose preferred CAPTURE format already has a GStreamer mapping skip `VIDIOC_ENUM_FMT` / `VIDIOC_S_FMT` in patch 0002; encoders without `V4L2_CID_MPEG_VIDEO_B_FRAMES > 0` keep `min_pts = GST_CLOCK_TIME_NONE` and zero DTS-queue overhead in patch 0003; unpadded multi-planar OUTPUT drivers keep identical plane offsets in patch 0004; patch 0005 also prevents the `GST_OBJECT_LOCK` STREAMOFF self-deadlock on any padded V4L2 CAPTURE driver.
- Installed plugin, preset, and locale file list matches Arch Linux ARM `extra/gst-plugins-good`.
- `provides=()`, `conflicts=()`, and `replaces=()` match Arch Linux ARM `extra/gst-plugins-good` (all empty).

## Retirement

Retire this shadow once upstream GStreamer and Arch Linux ARM's `extra/gst-plugins-good` carry all five V4L2 fixes:

1. Verify `extra/gst-plugins-good` on `edge`, `rc`, and `stable` `aarch64` snapshots includes all five V4L2 changes and strictly outranks the highest `gst-plugins-good` version published by Omarchy across all channels (`(( $(vercmp "$alarm_ver" "$omarchy_highest_ver") > 0 ))`, accounting for any `sync-rebuilds` bumps). If Omarchy's version is still equal or newer, wait for the next Arch Linux ARM `extra/gst-plugins-good` release/rebuild before retiring so `pacman -Syu` migrates users back cleanly.
2. Remove `pkgbuilds/gst-plugins-good`, its `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `gst-plugins-good` from the Omarchy `aarch64` channels.
