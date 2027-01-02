#!/usr/bin/env bash
set -euo pipefail

pkg_dir="$(cd "$(dirname "$0")" && pwd)"
scratch="$(mktemp -d "${TMPDIR:-/var/tmp}/gst-plugins-bad-libs-test.XXXXXX")"
trap 'rm -rf "$scratch"' EXIT

# 1. Verify PKGBUILD syntax, split package pins, and strict --fuzz=0 patching.
bash -n "$pkg_dir/PKGBUILD"

(
  pkgbase=""
  pkgver=""
  pkgrel=""
  arch=()
  pkgname=()
  # shellcheck disable=SC1091
  source "$pkg_dir/PKGBUILD"
  [[ "$pkgbase" == "gst-plugins-bad-libs" ]]
  [[ "${arch[*]}" == "aarch64" ]]
  [[ "${#pkgname[@]}" -eq 6 ]]
  for p in gst-plugins-bad-libs gst-plugins-bad gst-plugin-gtk gst-plugin-hip gst-plugin-va gst-devtools; do
    grep -Fxq "$p" < <(printf '%s\n' "${pkgname[@]}")
  done
  mkdir -p "$scratch/root"
  for p in gst-plugins-bad gst-plugin-gtk gst-plugin-hip gst-plugin-va gst-devtools; do
    (
      cd "$scratch"
      # shellcheck disable=SC2329
      _install() { :; }
      depends=()
      "package_$p"
      grep -Fxq "gst-plugins-bad-libs=$pkgver-$pkgrel" < <(printf '%s\n' "${depends[@]}")
    )
  done
  grep -Fq 'patch -Np1 --fuzz=0' "$pkg_dir/PKGBUILD"
  ! grep -Eq 'meson compile -C build -j[0-9]+' "$pkg_dir/PKGBUILD"
)
echo "PASS: PKGBUILD split-package metadata and strict patch flags"

# 2. Apply 0001-codecs-vp9-error-on-unsupported-inter-frame-resize.patch with
#    --fuzz=0 onto the exact gstvp9decoder.c hunk and run behavioral C tests
#    under -Wall -Wextra -Werror.
mkdir -p "$scratch/subprojects/gst-plugins-bad/gst-libs/gst/codecs"
cat >"$scratch/subprojects/gst-plugins-bad/gst-libs/gst/codecs/gstvp9decoder.c" <<'__VP9_STUB__'
/* Harness mirroring gst_vp9_decoder_handle_frame() lines 445-464 */
static GstFlowReturn
handle_frame_branch (GstVp9Decoder * self, GstVideoDecoder * decoder,
    GstVideoCodecFrame * frame, GstBuffer * in_buf, GstMapInfo * map_ptr,
    GstVp9FrameHeader frame_hdr, gboolean check_codec_change)
{
  GstVp9DecoderPrivate *priv = self->priv;
  GstMapInfo map = *map_ptr;
  GstFlowReturn ret = GST_FLOW_OK;

  if (check_codec_change) {
    ret = gst_vp9_decoder_check_codec_change (self, &frame_hdr);
    if (ret != GST_FLOW_OK) {
      return GST_FLOW_ERROR;
    }
  } else if (!frame_hdr.show_existing_frame && !priv->support_non_kf_change &&
      gst_vp9_decoder_is_format_change (self, &frame_hdr)) {
    GST_DEBUG_OBJECT (self, "Drop frame on non-keyframe format change");

    gst_buffer_unmap (in_buf, &map);
    gst_video_decoder_release_frame (decoder, frame);

    /* Drains frames if any and waits for keyframe again */
    return gst_vp9_decoder_drain_internal (self, TRUE);
  }

  if (!priv->had_sequence) {
    return GST_FLOW_CUSTOM_SUCCESS;
  }

  return GST_FLOW_OK;
}
__VP9_STUB__

patch -d "$scratch" -Np1 --fuzz=0 --no-backup-if-mismatch \
  -i "$pkg_dir/0001-codecs-vp9-error-on-unsupported-inter-frame-resize.patch" >/dev/null

cat >"$scratch/test_vp9_resize.c" <<'__TEST_C__'
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>

typedef int gboolean;
#define TRUE 1
#define FALSE 0

typedef enum {
  GST_FLOW_OK = 0,
  GST_FLOW_FLUSHING = -2,
  GST_FLOW_EOS = -3,
  GST_FLOW_ERROR = -5,
  GST_FLOW_CUSTOM_SUCCESS = 100
} GstFlowReturn;

typedef struct { int dummy; } GstVideoDecoder;
typedef struct { int dummy; } GstVideoCodecFrame;
typedef struct { int dummy; } GstBuffer;
typedef struct { int dummy; } GstMapInfo;

typedef struct {
  gboolean show_existing_frame;
  gboolean format_changed;
} GstVp9FrameHeader;

typedef struct {
  gboolean support_non_kf_change;
  gboolean had_sequence;
} GstVp9DecoderPrivate;

typedef struct {
  GstVp9DecoderPrivate *priv;
  int unmapped;
  int released;
  int drained;
  int drain_reset_wait_kf;
  int codec_change_checked;
  int element_errors;
  const char *last_error_domain;
  const char *last_error_code;
  const char *last_error_msg;
  GstFlowReturn drain_ret;
} GstVp9Decoder;

static void gst_buffer_unmap (GstBuffer * buf, GstMapInfo * map) {
  (void) buf;
  (void) map;
}

static GstVp9Decoder *g_cur;
static void gst_video_decoder_release_frame (GstVideoDecoder * dec, GstVideoCodecFrame * frame) {
  (void) dec;
  (void) frame;
  g_cur->released++;
}

static GstFlowReturn gst_vp9_decoder_check_codec_change (GstVp9Decoder * self, const GstVp9FrameHeader * hdr) {
  (void) hdr;
  self->codec_change_checked++;
  return GST_FLOW_OK;
}

static gboolean gst_vp9_decoder_is_format_change (GstVp9Decoder * self, const GstVp9FrameHeader * hdr) {
  (void) self;
  return hdr->format_changed;
}

static GstFlowReturn gst_vp9_decoder_drain_internal (GstVp9Decoder * self, gboolean reset_wait_kf) {
  self->drained++;
  self->drain_reset_wait_kf = reset_wait_kf;
  return self->drain_ret;
}

#define GST_DEBUG_OBJECT(self, msg) do { (void)(self); (void)(msg); } while (0)
#define GST_ELEMENT_ERROR(self, dom, code, text_tuple, dbg_tuple) do { \
  (void)dbg_tuple; \
  (self)->element_errors++; \
  (self)->last_error_domain = #dom; \
  (self)->last_error_code = #code; \
  (self)->last_error_msg = (const char *) text_tuple; \
} while (0)

#include "subprojects/gst-plugins-bad/gst-libs/gst/codecs/gstvp9decoder.c"

int main (void) {
  GstVideoDecoder dec = {0};
  GstVideoCodecFrame frame = {0};
  GstBuffer buf = {0};
  GstMapInfo map = {0};

  /* 1. Unsupported non-keyframe format change -> drain + GST_ELEMENT_ERROR + GST_FLOW_ERROR */
  GstVp9DecoderPrivate priv = { .support_non_kf_change = FALSE, .had_sequence = TRUE };
  GstVp9Decoder self = { .priv = &priv, .drain_ret = GST_FLOW_OK };
  g_cur = &self;
  GstVp9FrameHeader hdr = { .show_existing_frame = FALSE, .format_changed = TRUE };
  GstFlowReturn ret = handle_frame_branch (&self, &dec, &frame, &buf, &map, hdr, FALSE);
  assert (ret == GST_FLOW_ERROR);
  assert (self.released == 1);
  assert (self.drained == 1 && self.drain_reset_wait_kf == TRUE);
  assert (self.element_errors == 1);
  assert (strcmp (self.last_error_domain, "STREAM") == 0);
  assert (strcmp (self.last_error_code, "FORMAT") == 0);
  assert (strcmp (self.last_error_msg, "VP9 format change requires a keyframe") == 0);

  /* 2. Drain returning GST_FLOW_FLUSHING propagates immediately without spurious element error */
  self = (GstVp9Decoder){ .priv = &priv, .drain_ret = GST_FLOW_FLUSHING };
  g_cur = &self;
  ret = handle_frame_branch (&self, &dec, &frame, &buf, &map, hdr, FALSE);
  assert (ret == GST_FLOW_FLUSHING);
  assert (self.released == 1 && self.drained == 1);
  assert (self.element_errors == 0);

  /* 3. Decoder supporting non-keyframe changes proceeds normally */
  priv.support_non_kf_change = TRUE;
  self = (GstVp9Decoder){ .priv = &priv, .drain_ret = GST_FLOW_OK };
  g_cur = &self;
  ret = handle_frame_branch (&self, &dec, &frame, &buf, &map, hdr, FALSE);
  assert (ret == GST_FLOW_OK);
  assert (self.drained == 0 && self.element_errors == 0);

  /* 4. show_existing_frame or unchanged format or keyframe proceeds normally */
  priv.support_non_kf_change = FALSE;
  self = (GstVp9Decoder){ .priv = &priv, .drain_ret = GST_FLOW_OK };
  g_cur = &self;
  ret = handle_frame_branch (&self, &dec, &frame, &buf, &map,
      (GstVp9FrameHeader){ .show_existing_frame = TRUE, .format_changed = TRUE }, FALSE);
  assert (ret == GST_FLOW_OK && self.element_errors == 0);

  ret = handle_frame_branch (&self, &dec, &frame, &buf, &map,
      (GstVp9FrameHeader){ .show_existing_frame = FALSE, .format_changed = FALSE }, FALSE);
  assert (ret == GST_FLOW_OK && self.element_errors == 0);

  ret = handle_frame_branch (&self, &dec, &frame, &buf, &map, hdr, TRUE);
  assert (ret == GST_FLOW_OK && self.codec_change_checked == 1 && self.element_errors == 0);

  puts ("PASS: 0001 VP9 inter-frame resize emits GST_ELEMENT_ERROR and propagates drain flow");
  return 0;
}
__TEST_C__

gcc -O2 -Wall -Wextra -Werror -I"$scratch" "$scratch/test_vp9_resize.c" -o "$scratch/test_vp9_resize"
"$scratch/test_vp9_resize"
