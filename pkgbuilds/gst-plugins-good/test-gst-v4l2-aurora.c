#define HAVE_CONFIG_H 1

#include <errno.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>

#include <gst/gst.h>
#include <gst/video/video.h>
#include <gst/allocators/allocators.h>

/* Include the real patched gstv4l2videoenc.c so our regression test exercises
 * the exact static B-frame DTS/GAP helper functions without exporting test-only
 * symbols in libgstvideo4linux2.so. */
#include "gstv4l2videoenc.c"

#include "gstv4l2prorescodec.h"
#include "gstv4l2bufferpool.h"

#ifndef V4L2_PIX_FMT_PRORES
#define V4L2_PIX_FMT_PRORES v4l2_fourcc ('P', 'R', 'E', 'S')
#endif

#ifndef V4L2_CID_MPEG_VIDEO_PRORES_PROFILE
#define V4L2_CID_MPEG_VIDEO_PRORES_PROFILE (V4L2_CID_CODEC_BASE + 658)
#endif

#ifndef V4L2_PIX_FMT_P216
#define V4L2_PIX_FMT_P216 v4l2_fourcc ('P', '2', '1', '6')
#endif

#define ASSERT_TRUE(cond) do { \
  if (!(cond)) { \
    fprintf (stderr, "FAIL (%s:%d): %s\n", __FILE__, __LINE__, #cond); \
    return 1; \
  } \
} while (0)

#define ASSERT_EQ_U64(a, b) do { \
  guint64 _a = (guint64) (a); \
  guint64 _b = (guint64) (b); \
  if (_a != _b) { \
    fprintf (stderr, "FAIL (%s:%d): %s (%" G_GUINT64_FORMAT ") != %s (%" G_GUINT64_FORMAT ")\n", \
        __FILE__, __LINE__, #a, _a, #b, _b); \
    return 1; \
  } \
} while (0)

#define ASSERT_EQ_INT(a, b) do { \
  gint _a = (gint) (a); \
  gint _b = (gint) (b); \
  if (_a != _b) { \
    fprintf (stderr, "FAIL (%s:%d): %s (%d) != %s (%d)\n", \
        __FILE__, __LINE__, #a, _a, #b, _b); \
    return 1; \
  } \
} while (0)

/* -------------------------------------------------------------------------
 * 1. Patch 0001: ProRes V4L2 codec descriptor, profile_field, caps mapping
 * ------------------------------------------------------------------------- */
static guint32 g_prores_try_fourcc;

static gint
mock_prores_try_fmt_ioctl (gint fd, ioctl_req_t req, ...)
{
  va_list ap;
  void *arg;

  (void) fd;
  va_start (ap, req);
  arg = va_arg (ap, void *);
  va_end (ap);

  if (req == VIDIOC_TRY_FMT) {
    struct v4l2_format *fmt = (struct v4l2_format *) arg;
    g_prores_try_fourcc = fmt->fmt.pix_mp.pixelformat;
    fmt->fmt.pix_mp.num_planes = 1;
    fmt->fmt.pix_mp.plane_fmt[0].sizeimage = 1024 * 1024;
    return 0;
  }

  errno = ENOTTY;
  return -1;
}

static int
test_prores_codec_and_caps (void)
{
  const GstV4l2Codec *codec = gst_v4l2_prores_get_codec ();
  GstV4l2Codec default_codec = { 0, };
  const char *variants[] = {
    "proxy", "lt", "standard", "hq", "4444", "4444xq"
  };
  GstCaps *codec_caps;
  GstCaps *prores_filter;
  GstCaps *matched_caps;
  GstStructure *s;
  GstCaps *caps;
  GstElement *elem = gst_bin_new ("mock-prores");
  GstV4l2Object obj = { 0, };
  struct v4l2_fmtdesc fdesc = { 0, };
  GstV4l2Error err = GST_V4L2_ERROR_INIT;
  guint i;

  ASSERT_TRUE (codec != NULL);
  ASSERT_EQ_U64 (codec->profile_cid, V4L2_CID_MPEG_VIDEO_PRORES_PROFILE);
  ASSERT_TRUE (g_strcmp0 (gst_v4l2_codec_get_profile_field (codec),
          "variant") == 0);
  ASSERT_TRUE (g_strcmp0 (gst_v4l2_codec_get_profile_field (&default_codec),
          "profile") == 0);

  for (i = 0; i < G_N_ELEMENTS (variants); i++) {
    ASSERT_EQ_INT (codec->profile_from_string (variants[i]), (gint) i);
    ASSERT_TRUE (g_strcmp0 (codec->profile_to_string ((gint) i),
            variants[i]) == 0);
  }
  ASSERT_EQ_INT (codec->profile_from_string ("invalid-variant"), -1);
  ASSERT_TRUE (codec->profile_to_string (-1) == NULL);
  ASSERT_TRUE (codec->profile_to_string (6) == NULL);

  codec_caps = gst_v4l2_object_get_codec_caps ();
  ASSERT_TRUE (codec_caps != NULL);
  prores_filter = gst_caps_from_string ("video/x-prores");
  matched_caps = gst_caps_intersect (codec_caps, prores_filter);
  ASSERT_TRUE (!gst_caps_is_empty (matched_caps));
  s = gst_caps_get_structure (matched_caps, 0);
  ASSERT_TRUE (gst_structure_has_name (s, "video/x-prores"));
  ASSERT_TRUE (gst_structure_has_field (s, "variant"));
  gst_caps_unref (matched_caps);
  gst_caps_unref (prores_filter);
  gst_caps_unref (codec_caps);

  g_prores_try_fourcc = 0;
  obj.element = elem;
  obj.dbg_obj = GST_OBJECT (elem);
  obj.type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
  obj.video_fd = 9;
  obj.ioctl = mock_prores_try_fmt_ioctl;
  obj.never_interlaced = TRUE;
  fdesc.pixelformat = V4L2_PIX_FMT_PRORES;
  obj.formats = g_slist_append (NULL, &fdesc);
  caps = gst_caps_from_string ("video/x-prores, variant=(string)hq, "
      "width=(int)1920, height=(int)1080, framerate=(fraction)30/1");
  ASSERT_TRUE (gst_v4l2_object_try_format (&obj, caps, &err));
  ASSERT_EQ_U64 (g_prores_try_fourcc, V4L2_PIX_FMT_PRORES);
  gst_v4l2_clear_error (&err);
  gst_caps_unref (caps);
  g_slist_free (obj.formats);
  gst_object_unref (elem);

  printf ("PASS: test_prores_codec_and_caps\n");
  return 0;
}

/* -------------------------------------------------------------------------
 * 2. Patch 0002: v4l2videodec capture format selection (P216 -> NV16)
 * ------------------------------------------------------------------------- */
typedef struct
{
  guint32 current_fourcc;
  guint8 current_num_planes;
  guint32 enum_fourccs[4];
  guint n_enum;
  guint enum_calls;
  guint s_fmt_calls;
  gboolean saw_stale_enum_fields;
  gboolean saw_nonzero_num_planes_on_sfmt;
  gboolean saw_nonzero_plane_fmt_on_sfmt;
  guint32 sfmt_pixelformat;
} MockCaptureSelect;

static MockCaptureSelect g_cap_sel;

static gint
mock_capture_select_ioctl (gint fd, ioctl_req_t req, ...)
{
  va_list ap;
  void *arg;
  (void) fd;

  va_start (ap, req);
  arg = va_arg (ap, void *);
  va_end (ap);

  if (req == VIDIOC_G_FMT) {
    struct v4l2_format *fmt = arg;
    fmt->fmt.pix_mp.width = 1920;
    fmt->fmt.pix_mp.height = 1080;
    fmt->fmt.pix_mp.pixelformat = g_cap_sel.current_fourcc;
    fmt->fmt.pix_mp.num_planes = g_cap_sel.current_num_planes;
    fmt->fmt.pix_mp.plane_fmt[0].bytesperline = 3840;
    fmt->fmt.pix_mp.plane_fmt[0].sizeimage = 3840 * 1088;
    return 0;
  }

  if (req == VIDIOC_ENUM_FMT) {
    struct v4l2_fmtdesc *fdesc = arg;
    g_cap_sel.enum_calls++;
    if (fdesc->index > 0 && (fdesc->mbus_code != 0 || fdesc->flags != 0))
      g_cap_sel.saw_stale_enum_fields = TRUE;
    if (fdesc->index >= g_cap_sel.n_enum) {
      errno = EINVAL;
      return -1;
    }
    fdesc->pixelformat = g_cap_sel.enum_fourccs[fdesc->index];
    /* Populate output fields to verify the next iteration clears fdesc */
    fdesc->mbus_code = 0x2008;
    fdesc->flags = V4L2_FMT_FLAG_COMPRESSED;
    return 0;
  }

  if (req == VIDIOC_S_FMT) {
    struct v4l2_format *fmt = arg;
    g_cap_sel.s_fmt_calls++;
    if (V4L2_TYPE_IS_MULTIPLANAR (fmt->type)) {
      if (fmt->fmt.pix_mp.num_planes != 0)
        g_cap_sel.saw_nonzero_num_planes_on_sfmt = TRUE;
      if (fmt->fmt.pix_mp.plane_fmt[0].bytesperline != 0 ||
          fmt->fmt.pix_mp.plane_fmt[0].sizeimage != 0)
        g_cap_sel.saw_nonzero_plane_fmt_on_sfmt = TRUE;
      fmt->fmt.pix_mp.num_planes = 1;
      fmt->fmt.pix_mp.plane_fmt[0].bytesperline = 1920;
      fmt->fmt.pix_mp.plane_fmt[0].sizeimage = 1920 * 1088 * 2;
    }
    g_cap_sel.sfmt_pixelformat = fmt->fmt.pix.pixelformat;
    g_cap_sel.current_fourcc = fmt->fmt.pix.pixelformat;
    return 0;
  }

  errno = ENOTTY;
  return -1;
}

static int
test_select_supported_capture_format (void)
{
  GstElement *elem = gst_bin_new ("mock-dec");
  GstV4l2Object obj = { 0, };

  obj.element = elem;
  obj.dbg_obj = GST_OBJECT (elem);
  obj.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
  obj.video_fd = 42;
  obj.ioctl = mock_capture_select_ioctl;

  /* Case A: non-Apple driver already defaults to NV12 -> zero ENUM/S_FMT */
  memset (&g_cap_sel, 0, sizeof (g_cap_sel));
  g_cap_sel.current_fourcc = V4L2_PIX_FMT_NV12;
  g_cap_sel.current_num_planes = 1;
  ASSERT_TRUE (gst_v4l2_object_select_supported_format (&obj));
  ASSERT_EQ_U64 (g_cap_sel.enum_calls, 0);
  ASSERT_EQ_U64 (g_cap_sel.s_fmt_calls, 0);

  /* Case B: Apple ProRes decoder defaults to P216 (unsupported), enumerates
   * P216 then NV16 -> switches to NV16 with clean fdesc, num_planes=0, zeroed plane_fmt */
  memset (&g_cap_sel, 0, sizeof (g_cap_sel));
  g_cap_sel.current_fourcc = V4L2_PIX_FMT_P216;
  g_cap_sel.current_num_planes = 2;
  g_cap_sel.enum_fourccs[0] = V4L2_PIX_FMT_P216;
  g_cap_sel.enum_fourccs[1] = V4L2_PIX_FMT_NV16;
  g_cap_sel.n_enum = 2;
  ASSERT_TRUE (gst_v4l2_object_select_supported_format (&obj));
  ASSERT_EQ_U64 (g_cap_sel.s_fmt_calls, 1);
  ASSERT_EQ_U64 (g_cap_sel.sfmt_pixelformat, V4L2_PIX_FMT_NV16);
  ASSERT_TRUE (!g_cap_sel.saw_stale_enum_fields);
  ASSERT_TRUE (!g_cap_sel.saw_nonzero_num_planes_on_sfmt);
  ASSERT_TRUE (!g_cap_sel.saw_nonzero_plane_fmt_on_sfmt);

  /* Case C: only unsupported formats enumerated -> returns FALSE cleanly */
  memset (&g_cap_sel, 0, sizeof (g_cap_sel));
  g_cap_sel.current_fourcc = V4L2_PIX_FMT_P216;
  g_cap_sel.current_num_planes = 2;
  g_cap_sel.enum_fourccs[0] = V4L2_PIX_FMT_P216;
  g_cap_sel.n_enum = 1;
  ASSERT_TRUE (!gst_v4l2_object_select_supported_format (&obj));
  ASSERT_EQ_U64 (g_cap_sel.s_fmt_calls, 0);

  gst_object_unref (elem);
  printf ("PASS: test_select_supported_capture_format\n");
  return 0;
}

/* -------------------------------------------------------------------------
 * 3. Patch 0003: B-frame DTS queue, mid-segment clamping, segment reset,
 *    overflow safety, and GAP event shifting
 * ------------------------------------------------------------------------- */
typedef struct
{
  gboolean queryctrl_ok;
  gint32 queryctrl_max;
  guint32 queryctrl_flags;
} MockEncCtrl;

static MockEncCtrl g_enc_ctrl;

static gint
mock_enc_ctrl_ioctl (gint fd, ioctl_req_t req, ...)
{
  va_list ap;
  void *arg;
  (void) fd;

  va_start (ap, req);
  arg = va_arg (ap, void *);
  va_end (ap);

  if (req == VIDIOC_QUERYCTRL) {
    struct v4l2_queryctrl *q = arg;
    if (!g_enc_ctrl.queryctrl_ok || q->id != V4L2_CID_MPEG_VIDEO_B_FRAMES) {
      errno = ENOTTY;
      return -1;
    }
    q->maximum = g_enc_ctrl.queryctrl_max;
    q->flags = g_enc_ctrl.queryctrl_flags;
    return 0;
  }

  errno = ENOTTY;
  return -1;
}

typedef struct _TestV4l2VideoEnc
{
  GstV4l2VideoEnc parent;
} TestV4l2VideoEnc;

typedef struct _TestV4l2VideoEncClass
{
  GstV4l2VideoEncClass parent_class;
} TestV4l2VideoEncClass;

G_DEFINE_TYPE (TestV4l2VideoEnc, test_v4l2_video_enc, GST_TYPE_V4L2_VIDEO_ENC)

static void
test_v4l2_video_enc_class_init (TestV4l2VideoEncClass * klass)
{
  GstElementClass *element_class = GST_ELEMENT_CLASS (klass);

  GST_V4L2_VIDEO_ENC_CLASS (klass)->default_device = g_strdup ("/dev/null");
  gst_element_class_add_pad_template (element_class,
      gst_pad_template_new ("sink", GST_PAD_SINK, GST_PAD_ALWAYS,
          gst_caps_new_any ()));
  gst_element_class_add_pad_template (element_class,
      gst_pad_template_new ("src", GST_PAD_SRC, GST_PAD_ALWAYS,
          gst_caps_new_any ()));
}

static void
test_v4l2_video_enc_init (TestV4l2VideoEnc * self)
{
  gst_v4l2_video_enc_subinstance_init ((GTypeInstance *) self,
      G_OBJECT_GET_CLASS (self));
}

static int
test_bframe_dts_and_gap_shift (void)
{
  GstV4l2VideoEnc *self;
  GstV4l2Object *orig_out;
  GstV4l2Object *orig_cap;
  GstV4l2Object out_obj = { 0, };
  GstV4l2Object cap_obj = { 0, };
  GstV4l2EncDtsPushState push_state;
  const GstClockTime base = GST_SECOND * 60 * 60 * 1000;
  const GstClockTime dur = GST_SECOND / 30;
  guint32 emit_order[5] = { 0, 4, 2, 1, 3 };
  GstClockTime prev_dts = GST_CLOCK_TIME_NONE;
  guint i;

  self = g_object_new (test_v4l2_video_enc_get_type (), NULL);
  orig_out = self->v4l2output;
  orig_cap = self->v4l2capture;
  out_obj.video_fd = 7;
  out_obj.ioctl = mock_enc_ctrl_ioctl;
  cap_obj.duration = dur;
  self->v4l2output = &out_obj;
  self->v4l2capture = &cap_obj;

  /* supports_b_frames probing */
  g_enc_ctrl.queryctrl_ok = TRUE;
  g_enc_ctrl.queryctrl_max = 3;
  g_enc_ctrl.queryctrl_flags = 0;
  ASSERT_TRUE (gst_v4l2_video_enc_supports_b_frames (self));

  g_enc_ctrl.queryctrl_flags = V4L2_CTRL_FLAG_DISABLED;
  ASSERT_TRUE (!gst_v4l2_video_enc_supports_b_frames (self));

  g_enc_ctrl.queryctrl_flags = 0;
  g_enc_ctrl.queryctrl_max = 0;
  ASSERT_TRUE (!gst_v4l2_video_enc_supports_b_frames (self));

  g_enc_ctrl.queryctrl_ok = FALSE;
  ASSERT_TRUE (!gst_v4l2_video_enc_supports_b_frames (self));

  /* 3-B-frame pyramid reorder: push frames 0..4 in display order, pop in
   * decode order (I0, P4, B2, B1, B3) and verify monotonic DTS <= PTS. */
  gst_v4l2_video_enc_reset_dts (self, TRUE);
  self->max_reorder_frames = 3;

  for (i = 0; i < 5; i++) {
    GstVideoCodecFrame f = { 0, };
    f.system_frame_number = i;
    f.pts = base + dur * i;
    f.duration = dur;
    gst_v4l2_video_enc_push_dts (self, &f, &push_state);
    ASSERT_TRUE (push_state.pushed);
    ASSERT_EQ_INT (push_state.created_segment, i == 0 ? TRUE : FALSE);
  }

  for (i = 0; i < 5; i++) {
    guint32 fnum = emit_order[i];
    GstClockTime pts = base + dur * fnum;
    GstClockTime dts = gst_v4l2_video_enc_pop_dts (self, fnum, pts, TRUE);
    ASSERT_TRUE (GST_CLOCK_TIME_IS_VALID (dts));
    ASSERT_TRUE (dts <= pts);
    if (GST_CLOCK_TIME_IS_VALID (prev_dts))
      ASSERT_TRUE (dts >= prev_dts);
    prev_dts = dts;
  }

  /* Mid-segment caps change (reset_segment=FALSE) keeps last_dts monotonic */
  gst_v4l2_video_enc_reset_dts (self, FALSE);
  ASSERT_EQ_U64 (self->last_dts, prev_dts);
  {
    GstVideoCodecFrame f = { 0, };
    GstClockTime dts;
    f.system_frame_number = 5;
    f.pts = base + dur * 5;
    f.duration = dur;
    gst_v4l2_video_enc_push_dts (self, &f, &push_state);
    dts = gst_v4l2_video_enc_pop_dts (self, 5, f.pts, TRUE);
    ASSERT_TRUE (dts >= prev_dts);
    ASSERT_TRUE (dts <= f.pts);
  }

  /* undo_push_dts reverts a failed push cleanly */
  {
    GstVideoCodecFrame f = { 0, };
    guint before_len;
    gst_v4l2_video_enc_reset_dts (self, FALSE);
    f.system_frame_number = 6;
    f.pts = base + dur * 6;
    f.duration = dur;
    gst_v4l2_video_enc_push_dts (self, &f, &push_state);
    ASSERT_TRUE (push_state.created_segment);
    gst_v4l2_video_enc_undo_push_dts (self, &push_state);
    ASSERT_TRUE (g_queue_is_empty (&self->dts_segments));
    ASSERT_TRUE (!self->dts_initialized);

    gst_v4l2_video_enc_push_dts (self, &f, &push_state);
    before_len = ((GstV4l2EncDtsSegment *) g_queue_peek_tail (
            &self->dts_segments))->dts_queue->len;
    f.system_frame_number = 7;
    f.pts = base + dur * 7;
    gst_v4l2_video_enc_push_dts (self, &f, &push_state);
    ASSERT_TRUE (!push_state.created_segment);
    gst_v4l2_video_enc_undo_push_dts (self, &push_state);
    ASSERT_EQ_U64 (((GstV4l2EncDtsSegment *) g_queue_peek_tail (
                &self->dts_segments))->dts_queue->len, before_len);
  }

  /* Real new TIME segment clears last_dts so restarted timestamps don't clamp */
  self->pending_segment_reset = TRUE;
  gst_v4l2_video_enc_reset_dts (self, FALSE);
  ASSERT_EQ_U64 (self->last_dts, GST_CLOCK_TIME_NONE);
  {
    GstVideoCodecFrame f = { 0, };
    GstClockTime dts;
    f.system_frame_number = 8;
    f.pts = base;
    f.duration = dur;
    gst_v4l2_video_enc_push_dts (self, &f, &push_state);
    dts = gst_v4l2_video_enc_pop_dts (self, 8, f.pts, TRUE);
    ASSERT_EQ_U64 (dts, base - dur * 3);
  }

  /* Huge frame->duration must NOT overflow dts_diff * i */
  gst_v4l2_video_enc_reset_dts (self, TRUE);
  self->max_reorder_frames = 3;
  {
    GstVideoCodecFrame f = { 0, };
    GstClockTime dts;
    f.system_frame_number = 9;
    f.pts = base;
    f.duration = G_MAXUINT64 / 2;
    gst_v4l2_video_enc_push_dts (self, &f, &push_state);
    dts = gst_v4l2_video_enc_pop_dts (self, 9, f.pts, TRUE);
    ASSERT_EQ_U64 (dts, 0);
  }

  /* GAP event shifting: shifts ts, keeps dur/flags/seqnum, guards overflow */
  {
    GstEvent *ev = gst_event_new_gap (100 * GST_MSECOND, 40 * GST_MSECOND);
    guint32 orig_seq = gst_event_get_seqnum (ev);
    GstClockTime ts = 0, d = 0;
    GstGapFlags flags = 0;

    gst_event_set_gap_flags (ev, GST_GAP_FLAG_MISSING_DATA);
    ev = gst_v4l2_video_enc_shift_gap_event (ev, base);
    gst_event_parse_gap (ev, &ts, &d);
    gst_event_parse_gap_flags (ev, &flags);
    ASSERT_EQ_U64 (ts, base + 100 * GST_MSECOND);
    ASSERT_EQ_U64 (d, 40 * GST_MSECOND);
    ASSERT_EQ_U64 (flags, GST_GAP_FLAG_MISSING_DATA);
    ASSERT_EQ_U64 (gst_event_get_seqnum (ev), orig_seq);
    gst_event_unref (ev);

    /* Overflow near GST_CLOCK_TIME_NONE leaves event uncorrupted */
    ev = gst_event_new_gap (GST_CLOCK_TIME_NONE - 10, 40 * GST_MSECOND);
    ev = gst_v4l2_video_enc_shift_gap_event (ev, base);
    gst_event_parse_gap (ev, &ts, &d);
    ASSERT_EQ_U64 (ts, GST_CLOCK_TIME_NONE - 10);
    gst_event_unref (ev);
  }

  /* Restore original GstV4l2Object pointers before finalizing */
  gst_v4l2_video_enc_reset_dts (self, TRUE);
  self->v4l2output = orig_out;
  self->v4l2capture = orig_cap;
  gst_object_unref (self);

  printf ("PASS: test_bframe_dts_and_gap_shift\n");
  return 0;
}

/* -------------------------------------------------------------------------
 * 4. Patch 0004: Multi-planar OUTPUT plane memory boundary preservation
 * ------------------------------------------------------------------------- */
typedef struct
{
  guint32 width;
  guint32 height;
  guint32 padded_height;
} MockMplaneOut;

static MockMplaneOut g_mplane_out;

static gint
mock_mplane_output_ioctl (gint fd, ioctl_req_t req, ...)
{
  va_list ap;
  void *arg;
  (void) fd;

  va_start (ap, req);
  arg = va_arg (ap, void *);
  va_end (ap);

  if (req == VIDIOC_TRY_FMT || req == VIDIOC_S_FMT) {
    struct v4l2_format *fmt = arg;
    fmt->fmt.pix_mp.width = g_mplane_out.width;
    fmt->fmt.pix_mp.height = g_mplane_out.height;
    fmt->fmt.pix_mp.pixelformat = V4L2_PIX_FMT_NV12M;
    fmt->fmt.pix_mp.field = V4L2_FIELD_NONE;
    fmt->fmt.pix_mp.num_planes = 2;
    fmt->fmt.pix_mp.plane_fmt[0].bytesperline = g_mplane_out.width;
    fmt->fmt.pix_mp.plane_fmt[0].sizeimage =
        g_mplane_out.width * g_mplane_out.padded_height;
    fmt->fmt.pix_mp.plane_fmt[1].bytesperline = g_mplane_out.width;
    fmt->fmt.pix_mp.plane_fmt[1].sizeimage =
        g_mplane_out.width * (g_mplane_out.padded_height / 2);
    return 0;
  }

  if (req == VIDIOC_REQBUFS) {
    struct v4l2_requestbuffers *breq = arg;
    if (breq->count == 0 && breq->memory == V4L2_MEMORY_MMAP)
      return 0;
    errno = EINVAL;
    return -1;
  }

  if (req == VIDIOC_G_SELECTION || req == VIDIOC_S_SELECTION ||
      req == VIDIOC_G_PARM || req == VIDIOC_S_PARM) {
    errno = ENOTTY;
    return -1;
  }

  errno = ENOTTY;
  return -1;
}

static gint
mock_mplane_dup (gint fd)
{
  return fd;
}

static gint
mock_mplane_close (gint fd)
{
  (void) fd;
  return 0;
}

static int
check_mplane_case (guint32 w, guint32 h, guint32 padded_h)
{
  GstElement *elem = gst_bin_new ("mock-enc");
  GstV4l2Object obj = { 0, };
  struct v4l2_fmtdesc fdesc = { 0, };
  GstV4l2Error err = GST_V4L2_ERROR_INIT;
  gchar *caps_str;
  GstCaps *caps;

  g_mplane_out.width = w;
  g_mplane_out.height = h;
  g_mplane_out.padded_height = padded_h;

  obj.element = elem;
  obj.dbg_obj = GST_OBJECT (elem);
  obj.type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
  obj.device_caps = V4L2_CAP_VIDEO_M2M_MPLANE | V4L2_CAP_STREAMING;
  obj.req_mode = GST_V4L2_IO_MMAP;
  obj.video_fd = 9;
  obj.ioctl = mock_mplane_output_ioctl;
  obj.dup = mock_mplane_dup;
  obj.close = mock_mplane_close;
  obj.never_interlaced = TRUE;
  obj.skip_try_fmt_probes = TRUE;
  fdesc.pixelformat = V4L2_PIX_FMT_NV12M;
  obj.formats = g_slist_append (NULL, &fdesc);

  caps_str = g_strdup_printf ("video/x-raw, format=(string)NV12, "
      "width=(int)%u, height=(int)%u, framerate=(fraction)30/1", w, h);
  caps = gst_caps_from_string (caps_str);
  g_free (caps_str);

  ASSERT_TRUE (gst_v4l2_object_set_format (&obj, caps, &err));
  ASSERT_EQ_INT (obj.n_v4l2_planes, 2);
  ASSERT_EQ_U64 (obj.info.vinfo.offset[0], 0);
  ASSERT_EQ_U64 (obj.info.vinfo.offset[1], (gsize) w * padded_h);
  ASSERT_EQ_U64 (obj.plane_size[0], (gsize) w * padded_h);
  ASSERT_EQ_U64 (obj.plane_size[1], (gsize) w * (padded_h / 2));
  ASSERT_EQ_U64 (obj.info.vinfo.size,
      (gsize) w * padded_h + (gsize) w * (padded_h / 2));

  gst_clear_object (&obj.pool);
  gst_v4l2_clear_error (&err);
  gst_caps_unref (caps);
  g_slist_free (obj.formats);
  gst_object_unref (elem);
  return 0;
}

static int
test_mplane_output_plane_offsets (void)
{
  /* Apple AVE 640x360 padded to 368 macroblock rows */
  if (check_mplane_case (640, 360, 368) != 0)
    return 1;
  /* Apple AVE 1920x1080 padded to 1088 macroblock rows */
  if (check_mplane_case (1920, 1080, 1088) != 0)
    return 1;
  /* Standard non-padded 640x480 */
  if (check_mplane_case (640, 480, 480) != 0)
    return 1;

  printf ("PASS: test_mplane_output_plane_offsets\n");
  return 0;
}

/* -------------------------------------------------------------------------
 * 5. Patch 0005: v4l2bufferpool blocks group-released during STREAMOFF
 * ------------------------------------------------------------------------- */
typedef struct
{
  GstV4l2Allocator *vallocator;
  GstV4l2BufferPool *pool;
  guint streamoff_calls;
  guint handler_invocations_during_lock;
  guint handler_invocations_total;
} MockPoolStreamoff;

static MockPoolStreamoff g_pool_test;

static gint
mock_streamoff_ioctl (gint fd, ioctl_req_t req, ...)
{
  (void) fd;
  if (req == VIDIOC_STREAMOFF) {
    g_pool_test.streamoff_calls++;
    return 0;
  }
  if (req == VIDIOC_DQEVENT) {
    errno = ENOENT;
    return -1;
  }
  errno = ENOTTY;
  return -1;
}

static void
on_mock_group_released (GstV4l2BufferPool * pool, gpointer group)
{
  (void) group;
  g_pool_test.handler_invocations_total++;
  /* If invoked while STREAMOFF holds GST_OBJECT_LOCK(pool), attempting a
   * trylock fails (real gst_v4l2_buffer_pool_group_released -> qbuf would
   * self-deadlock on the same thread!). */
  if (!g_mutex_trylock (&GST_OBJECT_CAST (pool)->lock)) {
    g_pool_test.handler_invocations_during_lock++;
  } else {
    g_mutex_unlock (&GST_OBJECT_CAST (pool)->lock);
  }
}

static void
on_tagged_buf_freed (gpointer data)
{
  GstV4l2Allocator *vallocator = data;
  /* Simulate GstV4l2MemoryGroup finalize emitting "group-released" */
  g_signal_emit_by_name (vallocator, "group-released", NULL);
}

static int
test_bufferpool_streamoff_blocks_group_released (void)
{
  GstElement *elem = gst_bin_new ("mock-dec");
  GstV4l2Object obj = { 0, };
  GstV4l2BufferPool *pool;
  GstBuffer *buf;

  memset (&g_pool_test, 0, sizeof (g_pool_test));

  obj.element = elem;
  obj.dbg_obj = GST_OBJECT (elem);
  obj.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
  obj.mode = GST_V4L2_IO_MMAP;
  obj.video_fd = -1;
  obj.ioctl = mock_streamoff_ioctl;
  obj.poll = gst_poll_new (TRUE);

  pool = g_object_new (GST_TYPE_V4L2_BUFFER_POOL, NULL);
  pool->obj = &obj;
  gst_object_ref (elem);
  pool->video_fd = -1;
  pool->streaming = TRUE;
  pool->vallocator = g_object_new (GST_TYPE_V4L2_ALLOCATOR, NULL);
  pool->vallocator->obj = &obj;
  gst_object_ref (elem);

  g_pool_test.vallocator = pool->vallocator;
  g_pool_test.pool = pool;

  pool->group_released_handler =
      g_signal_connect_swapped (pool->vallocator, "group-released",
      G_CALLBACK (on_mock_group_released), pool);

  /* Place a CAPTURE buffer marked TAG_MEMORY so parent release_buffer discards
   * it synchronously, triggering on_tagged_buf_freed -> "group-released". */
  buf = gst_buffer_new_allocate (NULL, 64, NULL);
  GST_BUFFER_FLAG_SET (buf, GST_BUFFER_FLAG_TAG_MEMORY);
  gst_mini_object_set_qdata (GST_MINI_OBJECT (buf),
      g_quark_from_static_string ("mock-group"), pool->vallocator,
      on_tagged_buf_freed);
  pool->buffers[0] = buf;
  pool->buffer_state[0] = 2; /* BUFFER_STATE_QUEUED */
  pool->num_queued = 1;
  obj.pool = GST_BUFFER_POOL (pool);

  /* gst_v4l2_buffer_pool_flush acquires GST_OBJECT_LOCK(pool) and runs
   * gst_v4l2_buffer_pool_streamoff(pool) */
  gst_v4l2_buffer_pool_flush (&obj);

  ASSERT_EQ_U64 (g_pool_test.streamoff_calls, 1);
  ASSERT_EQ_U64 (g_pool_test.handler_invocations_during_lock, 0);
  ASSERT_EQ_U64 (g_pool_test.handler_invocations_total, 0);
  ASSERT_EQ_U64 (pool->num_queued, 0);
  ASSERT_TRUE (pool->buffers[0] == NULL);
  ASSERT_EQ_INT (pool->buffer_state[0], 0);

  /* Verify streamoff properly UNBLOCKED group_released_handler afterward */
  g_signal_emit_by_name (pool->vallocator, "group-released", NULL);
  ASSERT_EQ_U64 (g_pool_test.handler_invocations_total, 1);

  g_signal_handler_disconnect (pool->vallocator, pool->group_released_handler);
  pool->group_released_handler = 0;
  g_clear_object (&pool->vallocator);
  obj.pool = NULL;
  gst_object_unref (pool);
  gst_poll_free (obj.poll);
  gst_object_unref (elem);

  printf ("PASS: test_bufferpool_streamoff_blocks_group_released\n");
  return 0;
}

/* -------------------------------------------------------------------------
 * 6. Patch 0003: Non-flushing TIME SEGMENT must not drop queued frames
 *    on non-reordering encoders or drivers without VIDIOC_ENCODER_CMD
 * ------------------------------------------------------------------------- */
typedef struct
{
  GstV4l2VideoEnc *enc;
  GMutex lock;
  GCond cond;
  gboolean started;
  gboolean stop_requested;
  gboolean allow_stop;
  gboolean allow_start;
  GstFlowReturn stop_flow;
  guint stop_calls;
  guint start_calls;
} MockSegmentCtx;

static MockSegmentCtx *g_seg_ctx;

static gint
mock_seg_ioctl (gint fd, ioctl_req_t req, ...)
{
  va_list ap;
  void *arg;
  (void) fd;

  va_start (ap, req);
  arg = va_arg (ap, void *);
  va_end (ap);

  if (req == VIDIOC_ENCODER_CMD) {
    struct v4l2_encoder_cmd *cmd = arg;
    if (cmd->cmd == V4L2_ENC_CMD_STOP) {
      g_seg_ctx->stop_calls++;
      if (!g_seg_ctx->allow_stop) {
        errno = ENOTTY;
        return -1;
      }
      g_mutex_lock (&g_seg_ctx->lock);
      g_seg_ctx->stop_requested = TRUE;
      g_cond_broadcast (&g_seg_ctx->cond);
      g_mutex_unlock (&g_seg_ctx->lock);
      return 0;
    }
    if (cmd->cmd == V4L2_ENC_CMD_START) {
      g_seg_ctx->start_calls++;
      if (!g_seg_ctx->allow_start) {
        errno = ENOTTY;
        return -1;
      }
      return 0;
    }
  }

  errno = ENOTTY;
  return -1;
}

static void
mock_enc_srcpad_loop (gpointer data)
{
  MockSegmentCtx *ctx = data;
  GstVideoEncoder *encoder = GST_VIDEO_ENCODER (ctx->enc);

  g_mutex_lock (&ctx->lock);
  ctx->started = TRUE;
  g_cond_broadcast (&ctx->cond);
  while (!ctx->stop_requested)
    g_cond_wait (&ctx->cond, &ctx->lock);
  g_mutex_unlock (&ctx->lock);

  ctx->enc->output_flow = ctx->stop_flow;
  gst_pad_pause_task (encoder->srcpad);
}

static void
start_mock_enc_task (MockSegmentCtx * ctx)
{
  GstVideoEncoder *encoder = GST_VIDEO_ENCODER (ctx->enc);

  g_mutex_lock (&ctx->lock);
  ctx->started = FALSE;
  ctx->stop_requested = FALSE;
  g_mutex_unlock (&ctx->lock);

  gst_pad_start_task (encoder->srcpad, mock_enc_srcpad_loop, ctx, NULL);

  g_mutex_lock (&ctx->lock);
  while (!ctx->started)
    g_cond_wait (&ctx->cond, &ctx->lock);
  g_mutex_unlock (&ctx->lock);
}

static void
stop_mock_enc_task (MockSegmentCtx * ctx)
{
  GstVideoEncoder *encoder = GST_VIDEO_ENCODER (ctx->enc);

  g_mutex_lock (&ctx->lock);
  ctx->stop_requested = TRUE;
  g_cond_broadcast (&ctx->cond);
  g_mutex_unlock (&ctx->lock);
  gst_pad_stop_task (encoder->srcpad);
}

static GstBufferPool *
make_active_mock_pool (void)
{
  GstBufferPool *pool = gst_buffer_pool_new ();
  GstStructure *cfg = gst_buffer_pool_get_config (pool);
  GstCaps *caps = gst_caps_from_string ("video/x-raw, format=NV12, width=64, height=64");

  gst_buffer_pool_config_set_params (cfg, caps, 64 * 64 * 3 / 2, 1, 2);
  gst_buffer_pool_set_config (pool, cfg);
  gst_buffer_pool_set_active (pool, TRUE);
  gst_caps_unref (caps);
  return pool;
}

static int
test_segment_event_no_frame_drop (void)
{
  GstV4l2VideoEnc *self;
  GstVideoEncoder *encoder;
  GstV4l2Object *orig_out, *orig_cap;
  GstV4l2Object out_obj = { 0, };
  GstV4l2Object cap_obj = { 0, };
  GstBufferPool *opool, *cpool;
  MockSegmentCtx ctx = { 0, };
  GstSegment seg;
  GstEvent *ev;
  GstV4l2EncDtsPushState push_state;
  const GstClockTime base = GST_SECOND * 60 * 60 * 1000;
  const GstClockTime dur = GST_SECOND / 30;

  g_mutex_init (&ctx.lock);
  g_cond_init (&ctx.cond);
  g_seg_ctx = &ctx;

  self = g_object_new (test_v4l2_video_enc_get_type (), NULL);
  encoder = GST_VIDEO_ENCODER (self);
  ctx.enc = self;
  orig_out = self->v4l2output;
  orig_cap = self->v4l2capture;

  opool = make_active_mock_pool ();
  cpool = make_active_mock_pool ();

  out_obj.element = GST_ELEMENT (self);
  out_obj.dbg_obj = GST_OBJECT (self);
  out_obj.video_fd = 11;
  out_obj.ioctl = mock_seg_ioctl;
  out_obj.poll = gst_poll_new (TRUE);
  out_obj.pool = opool;

  cap_obj.element = GST_ELEMENT (self);
  cap_obj.dbg_obj = GST_OBJECT (self);
  cap_obj.video_fd = 11;
  cap_obj.ioctl = mock_seg_ioctl;
  cap_obj.poll = gst_poll_new (TRUE);
  cap_obj.pool = cpool;
  cap_obj.duration = dur;

  self->v4l2output = &out_obj;
  self->v4l2capture = &cap_obj;
  g_atomic_int_set (&self->active, TRUE);
  self->output_flow = GST_FLOW_OK;

  gst_segment_init (&seg, GST_FORMAT_TIME);

  /* Case A: non-reordering encoder (e.g. JPEG / ProRes, max_reorder_frames == 0)
   * without VIDIOC_ENCODER_CMD must never stop the task or deactivate pools. */
  self->max_reorder_frames = 0;
  self->pending_segment_reset = FALSE;
  ctx.allow_stop = FALSE;
  ctx.allow_start = FALSE;
  ctx.stop_calls = 0;
  ctx.start_calls = 0;
  ctx.stop_flow = GST_V4L2_FLOW_LAST_BUFFER;
  start_mock_enc_task (&ctx);

  ev = gst_event_new_segment (&seg);
  ASSERT_TRUE (gst_v4l2_video_enc_sink_event (encoder, ev));
  ASSERT_EQ_U64 (ctx.stop_calls, 0);
  ASSERT_EQ_U64 (ctx.start_calls, 0);
  ASSERT_EQ_INT (gst_pad_get_task_state (encoder->srcpad), GST_TASK_STARTED);
  ASSERT_TRUE (gst_buffer_pool_is_active (opool));
  ASSERT_TRUE (gst_buffer_pool_is_active (cpool));
  ASSERT_TRUE (self->pending_segment_reset);

  /* Case B: reordering encoder (max_reorder_frames > 0) whose driver returns
   * ENOTTY for VIDIOC_ENCODER_CMD must preserve task, pools, and queued DTS. */
  gst_v4l2_video_enc_reset_dts (self, TRUE);
  self->max_reorder_frames = 3;
  {
    GstVideoCodecFrame f = { 0, };
    f.system_frame_number = 0;
    f.pts = base;
    f.duration = dur;
    gst_v4l2_video_enc_push_dts (self, &f, &push_state);
    f.system_frame_number = 1;
    f.pts = base + dur;
    gst_v4l2_video_enc_push_dts (self, &f, &push_state);
  }
  ASSERT_EQ_U64 (g_queue_get_length (&self->dts_segments), 1);

  ctx.allow_stop = FALSE;
  ctx.allow_start = FALSE;
  ctx.stop_calls = 0;
  ctx.start_calls = 0;
  ev = gst_event_new_segment (&seg);
  ASSERT_TRUE (gst_v4l2_video_enc_sink_event (encoder, ev));
  ASSERT_EQ_U64 (ctx.stop_calls, 1);
  ASSERT_EQ_U64 (ctx.start_calls, 0);
  ASSERT_EQ_INT (gst_pad_get_task_state (encoder->srcpad), GST_TASK_STARTED);
  ASSERT_TRUE (gst_buffer_pool_is_active (opool));
  ASSERT_TRUE (gst_buffer_pool_is_active (cpool));
  ASSERT_TRUE (self->pending_segment_reset);
  ASSERT_EQ_U64 (g_queue_get_length (&self->dts_segments), 1);

  /* First frame of the new segment opens a second DTS segment while queued
   * frames from segment 1 still pop their original DTS cleanly. */
  {
    GstVideoCodecFrame f = { 0, };
    GstClockTime dts_old, dts_new;
    f.system_frame_number = 2;
    f.pts = base;
    f.duration = dur;
    gst_v4l2_video_enc_push_dts (self, &f, &push_state);
    ASSERT_EQ_U64 (g_queue_get_length (&self->dts_segments), 2);
    dts_old = gst_v4l2_video_enc_pop_dts (self, 0, base, TRUE);
    ASSERT_EQ_U64 (dts_old, base - dur * 3);
    dts_new = gst_v4l2_video_enc_pop_dts (self, 2, base, TRUE);
    ASSERT_EQ_U64 (dts_new, base - dur * 3);
  }

  /* Case C: reordering encoder with working V4L2_ENC_CMD_STOP/START drains,
   * restarts cleanly, keeps pools active, and resets DTS state. */
  ctx.allow_stop = TRUE;
  ctx.allow_start = TRUE;
  ctx.stop_calls = 0;
  ctx.start_calls = 0;
  ctx.stop_flow = GST_V4L2_FLOW_LAST_BUFFER;
  ev = gst_event_new_segment (&seg);
  ASSERT_TRUE (gst_v4l2_video_enc_sink_event (encoder, ev));
  ASSERT_EQ_U64 (ctx.stop_calls, 1);
  ASSERT_EQ_U64 (ctx.start_calls, 1);
  ASSERT_EQ_INT (gst_pad_get_task_state (encoder->srcpad), GST_TASK_STOPPED);
  ASSERT_EQ_INT (self->output_flow, GST_FLOW_OK);
  ASSERT_TRUE (gst_buffer_pool_is_active (opool));
  ASSERT_TRUE (gst_buffer_pool_is_active (cpool));
  ASSERT_TRUE (g_queue_is_empty (&self->dts_segments));
  ASSERT_EQ_U64 (self->last_dts, GST_CLOCK_TIME_NONE);

  stop_mock_enc_task (&ctx);
  gst_v4l2_video_enc_reset_dts (self, TRUE);
  gst_buffer_pool_set_active (opool, FALSE);
  gst_buffer_pool_set_active (cpool, FALSE);
  gst_object_unref (opool);
  gst_object_unref (cpool);
  gst_poll_free (out_obj.poll);
  gst_poll_free (cap_obj.poll);
  self->v4l2output = orig_out;
  self->v4l2capture = orig_cap;
  gst_object_unref (self);
  g_cond_clear (&ctx.cond);
  g_mutex_clear (&ctx.lock);
  g_seg_ctx = NULL;

  printf ("PASS: test_segment_event_no_frame_drop\n");
  return 0;
}

int
main (int argc, char **argv)
{
  gst_init (&argc, &argv);

  if (test_prores_codec_and_caps () != 0)
    return 1;
  if (test_select_supported_capture_format () != 0)
    return 1;
  if (test_bframe_dts_and_gap_shift () != 0)
    return 1;
  if (test_mplane_output_plane_offsets () != 0)
    return 1;
  if (test_bufferpool_streamoff_blocks_group_released () != 0)
    return 1;
  if (test_segment_event_no_frame_drop () != 0)
    return 1;

  printf ("ALL 6 GST-PLUGINS-GOOD AURORA V4L2 REGRESSION TESTS PASSED\n");
  return 0;
}
