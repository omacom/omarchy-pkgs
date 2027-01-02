# wf-recorder

Arch Linux ARM's `extra/wf-recorder`, rebuilt on `aarch64` with upstream `#332` and upstream PR `#366` to fix washed-out screen recordings under FFmpeg 8/9. `[omarchy]` comes before `[extra]` in Omarchy's `pacman.conf`, so Apple Silicon (`aarch64`) machines — where `omarchy-capture-screenrecording` falls back from `gpu-screen-recorder` to `wf-recorder` — take this build instead of Arch Linux ARM's `0.6.0-3`, while `x86_64` machines stay on Arch's official `extra/wf-recorder`.

## Why this carry is needed

Arch Linux ARM's `wf-recorder 0.6.0-3` (and earlier `0.6.0-2`) is built from `v0.6.0` (before upstream commit `bf6d9146` / `#332`, still carrying `src_range=1:dst_range=1` and lacking `#366`). With FFmpeg 9.1 (`libavfilter 12`), `buffersink` leaves color range unconstrained, so `auto_scale` ignores `scale_sws_opts`'s `dst_range=1` and outputs limited-range (`16–235`) YUV pixels, while `wf-recorder` still forces `videoCodecCtx->color_range = AVCOL_RANGE_JPEG` and writes `video_full_range_flag = 1` (`yuvj420p` / `color_range=pc`) into the H.264 SPS VUI. Players trust that tag and skip range expansion, lifting black `(0, 0, 0)` to `(16, 16, 16)` and crushing white `(255, 255, 255)` to `(235, 235, 235)`. It also leaves `colour_description_present_flag = 0` (`unknown`) while converting RGB to YUV with BT.601, causing a secondary color shift in players that assume BT.709 for HD/4K video.

## The patches

1. `0001-ffmpeg-9.patch`: Arch Linux's FFmpeg 9 compatibility patch replacing removed `AVCodec::{pix_fmts,sample_fmts,ch_layouts}` with `avcodec_get_supported_config()`.
2. `0002-frame-writer-do-not-set-output-color-range.patch` (merged upstream as `ammen99/wf-recorder#332`, commit `bf6d9146`): removes the hardcoded `videoCodecCtx->color_range = AVCOL_RANGE_JPEG`.
3. `0003-frame-writer-negotiate-bt709-and-color-range.patch` (upstream PR `ammen99/wf-recorder#366`): drops stale `src_range=1:dst_range=1` from `scale_sws_opts`, declares `gbr`/`pc` on the software `buffer` source and incoming software `AVFrame`s (silencing FFmpeg 9 per-frame property-change warnings), probes the filtergraph unconstrained first and constrains `buffersink` to `BT.709` + matching color range only along dimensions left unspecified for software YUV outputs (preserving explicit `-F` filter overrides such as `zscale`, `scale`, `setparams`, `colorspace`, `format`, and `libplacebo`, and leaving RGB and palette/grayscale untouched), and propagates negotiated `colorspace`/`color_range` plus any explicit filter-configured `color_primaries`/`color_trc` to `videoCodecCtx` (defaulting `color_primaries`/`color_trc` to `BT.709` only on the software default-BT.709 path). Note that `0002` drops the forced full-range tag on every path and `0003` copies negotiated link metadata without a hardware guard, while the new `buffersink` constraints skip VAAPI; VAAPI output was not hardware-tested.

## Evidence

Tested on J604 (`Mac16,1`, Apple M4, Arch Linux ARM `aarch64`, FFmpeg `2:9.1-2` / `9.1`, Hyprland):

- Default `omarchy-capture-screenrecording` invocation (`wf-recorder -D -r 60 -R 48000`):
  - `ffprobe`: `codec_name=h264`, `pix_fmt=yuv420p`, `color_range=tv`, `color_space=bt709`, `color_transfer=bt709`, `color_primaries=bt709`.
  - H.264 SPS VUI: `video_full_range_flag = 0`, `colour_description_present_flag = 1`, `colour_primaries = 1`, `transfer_characteristics = 1`, `matrix_coefficients = 1`.
  - Zero `Changing video frame properties on the fly` warnings in `-l` debug output.
  - Pixel-level MAE against simultaneous `grim` screenshot dropped from `15.37 / 255` (`extra/wf-recorder 0.6.0-2`) to `0.77 / 255`.
- Edge cases verified: `-x yuv444p` (`tv` / `bt709`), `-x yuvj420p` (`pc` / `bt709`), `-c libx264rgb` (`gbrp` / `pc` / `gbr`), `-c gif` (`bgra`), `-F "zscale=m=170m:r=full"` (`pc` / `smpte170m`), `-F "scale=out_color_matrix=bt601:out_range=full,fps=60"` (`pc` / `bt470bg`), and `-F` filters setting `bt2020` primaries + `smpte2084` transfer with `bt709` matrix (`setparams`, `zscale`, `scale` — all preserving `bt2020` / `smpte2084`).

## Updates

Upstream release updates are reviewed (`"review": true`): a new upstream release opens a draft PR. FFmpeg-only rebuilds triggered by `"rebuild_on": ["ffmpeg"]` open ready and auto-merge once green, and a green build will not catch a color-negotiation regression, so recheck a short recording with `ffprobe` after any major FFmpeg bump. Before marking an upstream release PR ready:

- Check whether the release includes both `#332` and `#366` (or an equivalent fix, plus FFmpeg 9 support). All patches apply with `--fuzz=0`, so changed surrounding lines fail loudly at `prepare()`.
- `bin/check-shadowed` flags when Arch Linux ARM's version passes this one; treat that as the prompt to either bump `pkgrel` above Arch Linux ARM's build or retire the carry.
- Keep `pkgrel` above Arch Linux ARM's current `pkgrel` (currently `3.1` over ALARM's `3`). Because `[omarchy]` precedes `[extra]` in `pacman.conf`, pacman keeps choosing this package even when `[extra]` ships a newer release — version ordering alone does not switch users back.

## Retiring the carry

Drop this recipe, remove `wf-recorder` from `release/shadowed-packages.txt`, and unpublish the package from each channel once Arch Linux ARM ships an upstream `wf-recorder` release containing `#332` and `#366`, or an equivalent fix.
