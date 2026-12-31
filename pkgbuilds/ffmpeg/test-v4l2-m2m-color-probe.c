/*
 * Behavioral V4L2 M2M probe-reset and encoder colorimetry test for libavcodec.
 *
 * Interposes /dev directory enumeration and V4L2 ioctls for synthetic mock
 * devices (/dev/video90..video92) while forwarding all other paths and fds to
 * libc via dlsym(RTLD_NEXT, ...).
 */
#define _GNU_SOURCE
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

#include <libavcodec/avcodec.h>
#include <libavutil/error.h>
#include <libavutil/pixfmt.h>

#ifndef V4L2_PIX_FMT_P010
#define V4L2_PIX_FMT_P010 v4l2_fourcc('P', '0', '1', '0')
#endif
#ifndef V4L2_PIX_FMT_P216
#define V4L2_PIX_FMT_P216 v4l2_fourcc('P', '2', '1', '6')
#endif
#ifndef V4L2_PIX_FMT_PRORES
#define V4L2_PIX_FMT_PRORES v4l2_fourcc('P', 'R', 'E', 'S')
#endif
#ifndef V4L2_CID_MPEG_VIDEO_PRORES_PROFILE
#define V4L2_CID_MPEG_VIDEO_PRORES_PROFILE (V4L2_CID_CODEC_BASE + 658)
#endif

enum mock_dev_kind {
    DEV_NONE = 0,
    DEV_APPLE_JPEG,
    DEV_APPLE_AVE,
    DEV_STALE_DEC,
    DEV_H264_DEC,
    DEV_APPLE_PRORES,
};

struct mock_dir {
    int idx;
};

static struct mock_dir g_mock_dir;
static struct dirent g_mock_dirent;
static int g_mock_dir_active;

#define MOCK_FD_BASE 9000
#define MOCK_MAX_FDS 16

struct mock_fd_state {
    int in_use;
    enum mock_dev_kind kind;
    uint32_t capture_pixfmt;
    uint32_t output_pixfmt;
    struct v4l2_format out_fmt;
    struct v4l2_format cap_fmt;
};

static struct mock_fd_state g_fds[MOCK_MAX_FDS];

/* Per-test configuration and recorded ioctl observations */
static int g_ave_accept_full_range = 1;
static int g_ave_mplane = 1;
static int g_jpeg_try_fmt_hits;
static int g_ave_probe_try_fmt_hits;
static struct v4l2_format g_ave_first_try_in;
static int g_ave_s_fmt_out_hits;
static struct v4l2_format g_ave_last_s_fmt_out_in;
static int g_ave_hevc_profile_set;
static int g_ave_hevc_profile_val;
static int g_dec_try_out_hits;
static struct v4l2_format g_dec_first_try_out_in;
static int g_dec_try_cap_hits;
static struct v4l2_format g_dec_first_try_cap_in;
static int g_prores_s_fmt_out_hits;
static struct v4l2_format g_prores_last_s_fmt_out_in;

static uint8_t g_mmap_dummy[4096];

static const char *const g_dev_names[] = {
    "video90", /* apple-jpeg: intentionally listed before apple-ave */
    "video91", /* apple-ave (H.264 / HEVC encoder) */
    "video92", /* stale H.264 decoder with unsupported capture (precedes real decoder) */
    "video93", /* H.264 decoder */
    "video94", /* apple-prores encoder */
    NULL,
};

static void reset_observations(void)
{
    memset(g_fds, 0, sizeof(g_fds));
    g_ave_accept_full_range = 1;
    g_ave_mplane = 1;
    g_jpeg_try_fmt_hits = 0;
    g_ave_probe_try_fmt_hits = 0;
    memset(&g_ave_first_try_in, 0, sizeof(g_ave_first_try_in));
    g_ave_s_fmt_out_hits = 0;
    memset(&g_ave_last_s_fmt_out_in, 0, sizeof(g_ave_last_s_fmt_out_in));
    g_ave_hevc_profile_set = 0;
    g_ave_hevc_profile_val = -1;
    g_dec_try_out_hits = 0;
    memset(&g_dec_first_try_out_in, 0, sizeof(g_dec_first_try_out_in));
    g_dec_try_cap_hits = 0;
    memset(&g_dec_first_try_cap_in, 0, sizeof(g_dec_first_try_cap_in));
    g_prores_s_fmt_out_hits = 0;
    memset(&g_prores_last_s_fmt_out_in, 0, sizeof(g_prores_last_s_fmt_out_in));
}

static int alloc_mock_fd(enum mock_dev_kind kind)
{
    for (int i = 0; i < MOCK_MAX_FDS; i++) {
        if (!g_fds[i].in_use) {
            memset(&g_fds[i], 0, sizeof(g_fds[i]));
            g_fds[i].in_use = 1;
            g_fds[i].kind = kind;
            if (kind == DEV_APPLE_AVE)
                g_fds[i].capture_pixfmt = V4L2_PIX_FMT_H264;
            return MOCK_FD_BASE + i;
        }
    }
    errno = EMFILE;
    return -1;
}

static struct mock_fd_state *get_mock_fd(int fd)
{
    if (fd < MOCK_FD_BASE || fd >= MOCK_FD_BASE + MOCK_MAX_FDS)
        return NULL;
    if (!g_fds[fd - MOCK_FD_BASE].in_use)
        return NULL;
    return &g_fds[fd - MOCK_FD_BASE];
}

DIR *opendir(const char *name)
{
    static DIR *(*real_opendir)(const char *) = NULL;
    if (!real_opendir)
        real_opendir = dlsym(RTLD_NEXT, "opendir");
    if (strcmp(name, "/dev") == 0) {
        g_mock_dir.idx = 0;
        g_mock_dir_active = 1;
        return (DIR *)&g_mock_dir;
    }
    return real_opendir(name);
}

struct dirent *readdir(DIR *dirp)
{
    static struct dirent *(*real_readdir)(DIR *) = NULL;
    if (!real_readdir)
        real_readdir = dlsym(RTLD_NEXT, "readdir");
    if (g_mock_dir_active && dirp == (DIR *)&g_mock_dir) {
        if (!g_dev_names[g_mock_dir.idx])
            return NULL;
        memset(&g_mock_dirent, 0, sizeof(g_mock_dirent));
        snprintf(g_mock_dirent.d_name, sizeof(g_mock_dirent.d_name), "%s",
                 g_dev_names[g_mock_dir.idx++]);
        return &g_mock_dirent;
    }
    return real_readdir(dirp);
}

#if defined(__GLIBC__)
struct dirent64 *readdir64(DIR *dirp)
{
    return (struct dirent64 *)readdir(dirp);
}
#endif

int closedir(DIR *dirp)
{
    static int (*real_closedir)(DIR *) = NULL;
    if (!real_closedir)
        real_closedir = dlsym(RTLD_NEXT, "closedir");
    if (g_mock_dir_active && dirp == (DIR *)&g_mock_dir) {
        g_mock_dir_active = 0;
        return 0;
    }
    return real_closedir(dirp);
}

static int mock_open_path(const char *path)
{
    if (!path)
        return -2;
    if (strcmp(path, "/dev/video90") == 0)
        return alloc_mock_fd(DEV_APPLE_JPEG);
    if (strcmp(path, "/dev/video91") == 0)
        return alloc_mock_fd(DEV_APPLE_AVE);
    if (strcmp(path, "/dev/video92") == 0)
        return alloc_mock_fd(DEV_STALE_DEC);
    if (strcmp(path, "/dev/video93") == 0)
        return alloc_mock_fd(DEV_H264_DEC);
    if (strcmp(path, "/dev/video94") == 0)
        return alloc_mock_fd(DEV_APPLE_PRORES);
    return -2;
}

int open(const char *path, int flags, ...)
{
    static int (*real_open)(const char *, int, ...) = NULL;
    int mfd;
    if (!real_open)
        real_open = dlsym(RTLD_NEXT, "open");
    mfd = mock_open_path(path);
    if (mfd != -2)
        return mfd;
    if (flags & O_CREAT) {
        va_list ap;
        mode_t mode;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
        return real_open(path, flags, mode);
    }
    return real_open(path, flags);
}

int open64(const char *path, int flags, ...)
{
    static int (*real_open64)(const char *, int, ...) = NULL;
    int mfd;
    if (!real_open64)
        real_open64 = dlsym(RTLD_NEXT, "open64");
    mfd = mock_open_path(path);
    if (mfd != -2)
        return mfd;
    if (flags & O_CREAT) {
        va_list ap;
        mode_t mode;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
        return real_open64(path, flags, mode);
    }
    return real_open64(path, flags);
}

int __open_2(const char *path, int flags)
{
    static int (*real_open_2)(const char *, int) = NULL;
    int mfd;
    if (!real_open_2)
        real_open_2 = dlsym(RTLD_NEXT, "__open_2");
    mfd = mock_open_path(path);
    if (mfd != -2)
        return mfd;
    return real_open_2(path, flags);
}

int close(int fd)
{
    static int (*real_close)(int) = NULL;
    struct mock_fd_state *st;
    if (!real_close)
        real_close = dlsym(RTLD_NEXT, "close");
    st = get_mock_fd(fd);
    if (st) {
        st->in_use = 0;
        return 0;
    }
    return real_close(fd);
}

void *mmap(void *addr, size_t len, int prot, int flags, int fd, off_t off)
{
    static void *(*real_mmap)(void *, size_t, int, int, int, off_t) = NULL;
    if (!real_mmap)
        real_mmap = dlsym(RTLD_NEXT, "mmap");
    if (get_mock_fd(fd))
        return g_mmap_dummy;
    return real_mmap(addr, len, prot, flags, fd, off);
}

#if defined(__GLIBC__)
void *mmap64(void *addr, size_t len, int prot, int flags, int fd, off64_t off)
{
    static void *(*real_mmap64)(void *, size_t, int, int, int, off64_t) = NULL;
    if (!real_mmap64)
        real_mmap64 = dlsym(RTLD_NEXT, "mmap64");
    if (get_mock_fd(fd))
        return g_mmap_dummy;
    return real_mmap64(addr, len, prot, flags, fd, off);
}
#endif

int munmap(void *addr, size_t len)
{
    static int (*real_munmap)(void *, size_t) = NULL;
    if (!real_munmap)
        real_munmap = dlsym(RTLD_NEXT, "munmap");
    if (addr == g_mmap_dummy)
        return 0;
    return real_munmap(addr, len);
}

static void fill_mplane_raw(struct v4l2_format *fmt, uint32_t pixfmt,
                            uint32_t w, uint32_t h,
                            uint32_t cs, uint32_t ycbcr, uint32_t xfer, uint32_t qt,
                            uint32_t stride)
{
    fmt->fmt.pix_mp.width = w ? w : 640;
    fmt->fmt.pix_mp.height = h ? h : 480;
    fmt->fmt.pix_mp.pixelformat = pixfmt;
    fmt->fmt.pix_mp.num_planes = 1;
    fmt->fmt.pix_mp.plane_fmt[0].bytesperline = stride;
    fmt->fmt.pix_mp.plane_fmt[0].sizeimage = 4096;
    fmt->fmt.pix_mp.colorspace = cs;
    fmt->fmt.pix_mp.ycbcr_enc = ycbcr;
    fmt->fmt.pix_mp.xfer_func = xfer;
    fmt->fmt.pix_mp.quantization = qt;
}

static void fill_mplane_coded(struct v4l2_format *fmt, uint32_t pixfmt, uint32_t w, uint32_t h)
{
    fmt->fmt.pix_mp.width = w ? w : 640;
    fmt->fmt.pix_mp.height = h ? h : 480;
    fmt->fmt.pix_mp.pixelformat = pixfmt;
    fmt->fmt.pix_mp.num_planes = 1;
    fmt->fmt.pix_mp.plane_fmt[0].sizeimage = 4096;
}

static int handle_mock_ioctl(struct mock_fd_state *st, unsigned long req, void *arg)
{
    switch (req) {
    case VIDIOC_QUERYCAP: {
        struct v4l2_capability *cap = arg;
        memset(cap, 0, sizeof(*cap));
        if (st->kind == DEV_APPLE_JPEG) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "apple-jpeg");
            snprintf((char *)cap->card, sizeof(cap->card), "Apple JPEG encoder");
        } else if (st->kind == DEV_APPLE_AVE) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "apple-ave");
            snprintf((char *)cap->card, sizeof(cap->card), "Apple AVE");
            if (!g_ave_mplane) {
                cap->capabilities = V4L2_CAP_VIDEO_M2M | V4L2_CAP_STREAMING |
                                    V4L2_CAP_EXT_PIX_FORMAT | V4L2_CAP_DEVICE_CAPS;
                cap->device_caps = V4L2_CAP_VIDEO_M2M | V4L2_CAP_STREAMING |
                                   V4L2_CAP_EXT_PIX_FORMAT;
                return 0;
            }
        } else if (st->kind == DEV_STALE_DEC) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "stale-h264-dec");
            snprintf((char *)cap->card, sizeof(cap->card), "Stale H264 Dec");
        } else if (st->kind == DEV_H264_DEC) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "mock-h264-dec");
            snprintf((char *)cap->card, sizeof(cap->card), "Mock H264 Dec");
        } else if (st->kind == DEV_APPLE_PRORES) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "apple-prores");
            snprintf((char *)cap->card, sizeof(cap->card), "Apple ProRes");
        }
        cap->capabilities = V4L2_CAP_VIDEO_M2M_MPLANE | V4L2_CAP_STREAMING | V4L2_CAP_DEVICE_CAPS;
        cap->device_caps = V4L2_CAP_VIDEO_M2M_MPLANE | V4L2_CAP_STREAMING;
        return 0;
    }
    case VIDIOC_ENUM_FMT: {
        struct v4l2_fmtdesc *f = arg;
        int out = V4L2_TYPE_IS_OUTPUT(f->type);
        if (st->kind == DEV_APPLE_JPEG) {
            if (out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_NV12; return 0; }
            if (!out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_JPEG; return 0; }
            errno = EINVAL;
            return -1;
        }
        if (st->kind == DEV_APPLE_AVE) {
            if (out) {
                if (f->index == 0) { f->pixelformat = V4L2_PIX_FMT_NV12; return 0; }
                if (f->index == 1 && st->capture_pixfmt == V4L2_PIX_FMT_HEVC) {
                    f->pixelformat = V4L2_PIX_FMT_P010;
                    return 0;
                }
            } else {
                if (f->index == 0) { f->pixelformat = V4L2_PIX_FMT_H264; return 0; }
                if (f->index == 1) { f->pixelformat = V4L2_PIX_FMT_HEVC; return 0; }
            }
            errno = EINVAL;
            return -1;
        }
        if (st->kind == DEV_STALE_DEC) {
            if (out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_H264; return 0; }
            errno = EINVAL;
            return -1;
        }
        if (st->kind == DEV_H264_DEC) {
            if (out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_H264; return 0; }
            if (!out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_NV12; return 0; }
            errno = EINVAL;
            return -1;
        }
        if (st->kind == DEV_APPLE_PRORES) {
            if (out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_P216; return 0; }
            if (!out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_PRORES; return 0; }
            errno = EINVAL;
            return -1;
        }
        errno = EINVAL;
        return -1;
    }
    case VIDIOC_TRY_FMT:
    case VIDIOC_S_FMT: {
        struct v4l2_format *fmt = arg;
        int is_set = (req == VIDIOC_S_FMT);
        int out = V4L2_TYPE_IS_OUTPUT(fmt->type);
        uint32_t pix = fmt->fmt.pix_mp.pixelformat;
        uint32_t w = fmt->fmt.pix_mp.width;
        uint32_t h = fmt->fmt.pix_mp.height;

        if (st->kind == DEV_APPLE_JPEG) {
            if (out) {
                g_jpeg_try_fmt_hits++;
                /* Reproduce real apple-jpeg: TRY_FMT(NV12) stamps sRGB/601/FULL/sRGB */
                fill_mplane_raw(fmt, V4L2_PIX_FMT_NV12, w, h,
                                V4L2_COLORSPACE_SRGB, V4L2_YCBCR_ENC_601,
                                V4L2_XFER_FUNC_SRGB, V4L2_QUANTIZATION_FULL_RANGE, 4096);
                if (is_set)
                    st->out_fmt = *fmt;
                return 0;
            }
            fill_mplane_coded(fmt, V4L2_PIX_FMT_JPEG, w, h);
            if (is_set)
                st->cap_fmt = *fmt;
            return 0;
        }

        if (st->kind == DEV_APPLE_AVE) {
            int mp = V4L2_TYPE_IS_MULTIPLANAR(fmt->type);
            if (!mp) {
                pix = fmt->fmt.pix.pixelformat;
                w = fmt->fmt.pix.width;
                h = fmt->fmt.pix.height;
            }
            if (out) {
                uint32_t cs = mp ? fmt->fmt.pix_mp.colorspace : fmt->fmt.pix.colorspace;
                uint32_t ycbcr = mp ? fmt->fmt.pix_mp.ycbcr_enc : fmt->fmt.pix.ycbcr_enc;
                uint32_t xfer = mp ? fmt->fmt.pix_mp.xfer_func : fmt->fmt.pix.xfer_func;
                uint32_t qt = mp ? fmt->fmt.pix_mp.quantization : fmt->fmt.pix.quantization;

                if (!is_set && g_ave_probe_try_fmt_hits == 0)
                    g_ave_first_try_in = *fmt;
                if (!is_set)
                    g_ave_probe_try_fmt_hits++;

                if (is_set) {
                    g_ave_s_fmt_out_hits++;
                    g_ave_last_s_fmt_out_in = *fmt;
                }

                /* Only accept P010 when CAPTURE is HEVC (matches apple-ave). */
                if (pix == V4L2_PIX_FMT_P010 && st->capture_pixfmt != V4L2_PIX_FMT_HEVC)
                    pix = V4L2_PIX_FMT_NV12;
                else if (pix != V4L2_PIX_FMT_NV12 && pix != V4L2_PIX_FMT_P010)
                    pix = V4L2_PIX_FMT_NV12;

                /* Simulate real driver behavior: DEFAULT colorspace resets subfields. */
                if (cs == V4L2_COLORSPACE_DEFAULT) {
                    cs = (h >= 720) ? V4L2_COLORSPACE_REC709 : V4L2_COLORSPACE_SMPTE170M;
                    ycbcr = V4L2_YCBCR_ENC_DEFAULT;
                    xfer = V4L2_XFER_FUNC_DEFAULT;
                    qt = V4L2_QUANTIZATION_DEFAULT;
                } else if (qt == V4L2_QUANTIZATION_FULL_RANGE && !g_ave_accept_full_range) {
                    qt = V4L2_QUANTIZATION_LIM_RANGE;
                }

                if (mp) {
                    fill_mplane_raw(fmt, pix, w, h, cs, ycbcr, xfer, qt, w ? w : 1280);
                } else {
                    fmt->fmt.pix.width = w ? w : 640;
                    fmt->fmt.pix.height = h ? h : 480;
                    fmt->fmt.pix.pixelformat = pix;
                    fmt->fmt.pix.bytesperline = w ? w : 1280;
                    fmt->fmt.pix.sizeimage = 4096;
                    fmt->fmt.pix.priv = V4L2_PIX_FMT_PRIV_MAGIC;
                    fmt->fmt.pix.colorspace = cs;
                    fmt->fmt.pix.ycbcr_enc = ycbcr;
                    fmt->fmt.pix.xfer_func = xfer;
                    fmt->fmt.pix.quantization = qt;
                }
                if (is_set) {
                    st->output_pixfmt = pix;
                    st->out_fmt = *fmt;
                }
                return 0;
            } else {
                if (pix != V4L2_PIX_FMT_H264 && pix != V4L2_PIX_FMT_HEVC)
                    pix = V4L2_PIX_FMT_H264;
                if (mp) {
                    fill_mplane_coded(fmt, pix, w, h);
                } else {
                    fmt->fmt.pix.width = w ? w : 640;
                    fmt->fmt.pix.height = h ? h : 480;
                    fmt->fmt.pix.pixelformat = pix;
                    fmt->fmt.pix.sizeimage = 4096;
                }
                if (is_set) {
                    st->capture_pixfmt = pix;
                    st->cap_fmt = *fmt;
                }
                return 0;
            }
        }

        if (st->kind == DEV_STALE_DEC) {
            if (out) {
                fill_mplane_coded(fmt, V4L2_PIX_FMT_H264, w, h);
                fmt->fmt.pix_mp.colorspace = V4L2_COLORSPACE_SRGB;
                fmt->fmt.pix_mp.quantization = V4L2_QUANTIZATION_FULL_RANGE;
                return 0;
            }
            errno = EINVAL;
            return -1;
        }

        if (st->kind == DEV_H264_DEC) {
            if (out) {
                if (!is_set && g_dec_try_out_hits == 0)
                    g_dec_first_try_out_in = *fmt;
                if (!is_set)
                    g_dec_try_out_hits++;
                fill_mplane_coded(fmt, V4L2_PIX_FMT_H264, w, h);
                if (is_set)
                    st->out_fmt = *fmt;
                return 0;
            } else {
                if (!is_set && g_dec_try_cap_hits == 0)
                    g_dec_first_try_cap_in = *fmt;
                if (!is_set)
                    g_dec_try_cap_hits++;
                fill_mplane_raw(fmt, V4L2_PIX_FMT_NV12, w, h,
                                V4L2_COLORSPACE_REC709, V4L2_YCBCR_ENC_709,
                                V4L2_XFER_FUNC_709, V4L2_QUANTIZATION_LIM_RANGE, 1280);
                if (is_set)
                    st->cap_fmt = *fmt;
                return 0;
            }
        }

        if (st->kind == DEV_APPLE_PRORES) {
            if (out) {
                if (is_set) {
                    g_prores_s_fmt_out_hits++;
                    g_prores_last_s_fmt_out_in = *fmt;
                }
                fill_mplane_raw(fmt, V4L2_PIX_FMT_P216, w, h,
                                fmt->fmt.pix_mp.colorspace, fmt->fmt.pix_mp.ycbcr_enc,
                                fmt->fmt.pix_mp.xfer_func, fmt->fmt.pix_mp.quantization, 2560);
                if (is_set)
                    st->out_fmt = *fmt;
                return 0;
            }
            fill_mplane_coded(fmt, V4L2_PIX_FMT_PRORES, w, h);
            if (is_set)
                st->cap_fmt = *fmt;
            return 0;
        }
        errno = EINVAL;
        return -1;
    }
    case VIDIOC_G_FMT: {
        struct v4l2_format *fmt = arg;
        if (V4L2_TYPE_IS_OUTPUT(fmt->type))
            *fmt = st->out_fmt;
        else
            *fmt = st->cap_fmt;
        return 0;
    }
    case VIDIOC_REQBUFS: {
        struct v4l2_requestbuffers *reqb = arg;
        if (reqb->count > 4)
            reqb->count = 4;
        return 0;
    }
    case VIDIOC_QUERYBUF: {
        struct v4l2_buffer *buf = arg;
        if (V4L2_TYPE_IS_MULTIPLANAR(buf->type) && buf->m.planes) {
            buf->length = 1;
            buf->m.planes[0].length = sizeof(g_mmap_dummy);
            buf->m.planes[0].m.mem_offset = 0;
        } else {
            buf->length = sizeof(g_mmap_dummy);
            buf->m.offset = 0;
        }
        return 0;
    }
    case VIDIOC_SUBSCRIBE_EVENT:
    case VIDIOC_S_PARM:
    case VIDIOC_STREAMOFF:
        return 0;
    case VIDIOC_S_EXT_CTRLS: {
        struct v4l2_ext_controls *ctrls = arg;
        if (st->kind == DEV_APPLE_AVE && ctrls->count == 1) {
#ifdef V4L2_CID_MPEG_VIDEO_HEVC_PROFILE
            if (ctrls->controls[0].id == V4L2_CID_MPEG_VIDEO_HEVC_PROFILE) {
                g_ave_hevc_profile_set = 1;
                g_ave_hevc_profile_val = ctrls->controls[0].value;
            }
#endif
        }
        return 0;
    }
    case VIDIOC_G_EXT_CTRLS: {
        struct v4l2_ext_controls *ctrls = arg;
        if (ctrls->count == 1 &&
            ctrls->controls[0].id == V4L2_CID_MPEG_VIDEO_PRORES_PROFILE) {
            ctrls->controls[0].value = AV_PROFILE_PRORES_HQ;
            return 0;
        }
        return 0;
    }
    case VIDIOC_QUERYCTRL: {
        struct v4l2_queryctrl *q = arg;
        q->minimum = 0;
        q->maximum = 51;
        q->default_value = 0;
        return 0;
    }
    default:
        return 0;
    }
}

int ioctl(int fd, unsigned long req, ...)
{
    static int (*real_ioctl)(int, unsigned long, ...) = NULL;
    va_list ap;
    void *arg;
    struct mock_fd_state *st;

    if (!real_ioctl)
        real_ioctl = dlsym(RTLD_NEXT, "ioctl");
    va_start(ap, req);
    arg = va_arg(ap, void *);
    va_end(ap);

    st = get_mock_fd(fd);
    if (st)
        return handle_mock_ioctl(st, req, arg);
    return real_ioctl(fd, req, arg);
}

#define CHECK(cond, msg, ...)                                                    \
    do {                                                                         \
        if (!(cond)) {                                                           \
            fprintf(stderr, "FAIL: " msg "\n", ##__VA_ARGS__);                   \
            return 1;                                                            \
        }                                                                        \
    } while (0)

static int check_color_ranges(const char *codec_name, int want_mpeg, int want_jpeg)
{
    const AVCodec *codec = avcodec_find_encoder_by_name(codec_name);
    const enum AVColorRange *ranges = NULL;
    int nb = 0, has_mpeg = 0, has_jpeg = 0;
    CHECK(codec != NULL, "encoder %s not found", codec_name);
    CHECK(avcodec_get_supported_config(NULL, codec, AV_CODEC_CONFIG_COLOR_RANGE,
                                       0, (const void **)&ranges, &nb) >= 0,
          "get_supported_config failed for %s", codec_name);
    for (int i = 0; i < nb; i++) {
        if (ranges[i] == AVCOL_RANGE_MPEG)
            has_mpeg = 1;
        if (ranges[i] == AVCOL_RANGE_JPEG)
            has_jpeg = 1;
    }
    CHECK(has_mpeg == want_mpeg && has_jpeg == want_jpeg,
          "%s color_ranges mismatch: got mpeg=%d jpeg=%d, expected mpeg=%d jpeg=%d",
          codec_name, has_mpeg, has_jpeg, want_mpeg, want_jpeg);
    return 0;
}

static int test_h264_untagged_after_apple_jpeg(void)
{
    reset_observations();
    const AVCodec *codec = avcodec_find_encoder_by_name("h264_v4l2m2m");
    CHECK(codec != NULL, "h264_v4l2m2m not found");

    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    CHECK(ctx != NULL, "alloc context");
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};

    int ret = avcodec_open2(ctx, codec, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "untagged h264_v4l2m2m open failed: %s", av_err2str(ret));
    CHECK(g_jpeg_try_fmt_hits > 0, "apple-jpeg was not probed before apple-ave");
    CHECK(g_ave_probe_try_fmt_hits > 0, "apple-ave was not probed");
    CHECK(g_ave_first_try_in.fmt.pix_mp.colorspace == 0 &&
          g_ave_first_try_in.fmt.pix_mp.ycbcr_enc == 0 &&
          g_ave_first_try_in.fmt.pix_mp.xfer_func == 0 &&
          g_ave_first_try_in.fmt.pix_mp.quantization == 0 &&
          g_ave_first_try_in.fmt.pix_mp.plane_fmt[0].bytesperline == 0,
          "apple-jpeg leaked format into apple-ave probe TRY_FMT: cs=%u ycbcr=%u xfer=%u qt=%u stride=%u",
          g_ave_first_try_in.fmt.pix_mp.colorspace,
          g_ave_first_try_in.fmt.pix_mp.ycbcr_enc,
          g_ave_first_try_in.fmt.pix_mp.xfer_func,
          g_ave_first_try_in.fmt.pix_mp.quantization,
          g_ave_first_try_in.fmt.pix_mp.plane_fmt[0].bytesperline);
    CHECK(g_ave_s_fmt_out_hits > 0, "apple-ave S_FMT(OUTPUT) not called");
    CHECK(g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_DEFAULT &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc == V4L2_YCBCR_ENC_DEFAULT &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func == V4L2_XFER_FUNC_DEFAULT &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_DEFAULT,
          "untagged h264 S_FMT sent non-default colorimetry: cs=%u ycbcr=%u xfer=%u qt=%u",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);
    printf("PASS: test_h264_untagged_after_apple_jpeg\n");
    return 0;
}

static int test_h264_bt709_limited(void)
{
    reset_observations();
    const AVCodec *codec = avcodec_find_encoder_by_name("h264_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->width = 1920;
    ctx->height = 1080;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_BT709;
    ctx->colorspace = AVCOL_SPC_BT709;
    ctx->color_trc = AVCOL_TRC_BT709;
    ctx->color_range = AVCOL_RANGE_MPEG;

    int ret = avcodec_open2(ctx, codec, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "h264 bt709 open failed: %s", av_err2str(ret));
    CHECK(g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_REC709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc == V4L2_YCBCR_ENC_709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func == V4L2_XFER_FUNC_709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_LIM_RANGE,
          "h264 bt709 S_FMT mismatch: cs=%u ycbcr=%u xfer=%u qt=%u",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);
    printf("PASS: test_h264_bt709_limited\n");
    return 0;
}

static int test_h264_srgb_full_range(void)
{
    reset_observations();
    const AVCodec *codec = avcodec_find_encoder_by_name("h264_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_BT709;
    ctx->colorspace = AVCOL_SPC_BT709;
    ctx->color_trc = AVCOL_TRC_IEC61966_2_1;
    ctx->color_range = AVCOL_RANGE_JPEG;

    int ret = avcodec_open2(ctx, codec, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "h264 sRGB full-range open failed: %s", av_err2str(ret));
    CHECK(g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_REC709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc == V4L2_YCBCR_ENC_709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func == V4L2_XFER_FUNC_SRGB &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_FULL_RANGE,
          "h264 sRGB full-range S_FMT mismatch: cs=%u ycbcr=%u xfer=%u qt=%u",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);
    printf("PASS: test_h264_srgb_full_range\n");
    return 0;
}

static int test_h264_partial_full_range_keeps_colorspace(void)
{
    reset_observations();
    const AVCodec *codec = avcodec_find_encoder_by_name("h264_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_range = AVCOL_RANGE_JPEG;

    int ret = avcodec_open2(ctx, codec, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "h264 partial full-range open failed: %s", av_err2str(ret));
    CHECK(g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_REC709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_FULL_RANGE,
          "h264 partial tag wiped colorspace: cs=%u qt=%u",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);
    printf("PASS: test_h264_partial_full_range_keeps_colorspace\n");
    return 0;
}

static int test_h264_full_range_rejected_fails(void)
{
    reset_observations();
    g_ave_accept_full_range = 0;
    const AVCodec *codec = avcodec_find_encoder_by_name("h264_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_BT709;
    ctx->color_range = AVCOL_RANGE_JPEG;

    int ret = avcodec_open2(ctx, codec, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == AVERROR(EINVAL),
          "expected EINVAL when driver rejects H.264 full range, got %d (%s)",
          ret, av_err2str(ret));
    printf("PASS: test_h264_full_range_rejected_fails\n");
    return 0;
}

static int test_decoder_probe_resets_stale_format(void)
{
    reset_observations();
    const AVCodec *codec = avcodec_find_decoder_by_name("h264_v4l2m2m");
    CHECK(codec != NULL, "h264_v4l2m2m decoder not found");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->coded_width = 1280;
    ctx->coded_height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;

    int ret = avcodec_open2(ctx, codec, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "h264_v4l2m2m decoder open failed: %s", av_err2str(ret));
    CHECK(g_dec_try_out_hits > 0 && g_dec_try_cap_hits > 0, "decoder probes missing");
    CHECK(g_dec_first_try_out_in.fmt.pix_mp.colorspace == 0 &&
          g_dec_first_try_cap_in.fmt.pix_mp.colorspace == 0 &&
          g_dec_first_try_cap_in.fmt.pix_mp.quantization == 0,
          "stale format leaked into decoder probe: out_cs=%u cap_cs=%u cap_qt=%u",
          g_dec_first_try_out_in.fmt.pix_mp.colorspace,
          g_dec_first_try_cap_in.fmt.pix_mp.colorspace,
          g_dec_first_try_cap_in.fmt.pix_mp.quantization);
    printf("PASS: test_decoder_probe_resets_stale_format\n");
    return 0;
}

static int test_hevc_p010_and_prores_color(void)
{
    reset_observations();
    const AVCodec *hevc = avcodec_find_encoder_by_name("hevc_v4l2m2m");
    CHECK(hevc != NULL, "hevc_v4l2m2m not found");
    AVCodecContext *ctx = avcodec_alloc_context3(hevc);
    ctx->width = 1920;
    ctx->height = 1080;
    ctx->pix_fmt = AV_PIX_FMT_P010LE;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_BT2020;
    ctx->colorspace = AVCOL_SPC_BT2020_NCL;
    ctx->color_trc = AVCOL_TRC_SMPTE2084;
    ctx->color_range = AVCOL_RANGE_MPEG;

    int ret = avcodec_open2(ctx, hevc, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "hevc_v4l2m2m P010 open failed: %s", av_err2str(ret));
    CHECK(g_ave_last_s_fmt_out_in.fmt.pix_mp.pixelformat == V4L2_PIX_FMT_P010 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_BT2020 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc == V4L2_YCBCR_ENC_BT2020 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func == V4L2_XFER_FUNC_SMPTE2084 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_LIM_RANGE,
          "hevc P010 S_FMT mismatch: pix=0x%x cs=%u ycbcr=%u xfer=%u qt=%u",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.pixelformat,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);
#ifdef V4L2_CID_MPEG_VIDEO_HEVC_PROFILE
    CHECK(g_ave_hevc_profile_set && g_ave_hevc_profile_val == V4L2_MPEG_VIDEO_HEVC_PROFILE_MAIN_10,
          "hevc P010 did not select MAIN_10 profile (set=%d val=%d)",
          g_ave_hevc_profile_set, g_ave_hevc_profile_val);
#endif

    reset_observations();
    const AVCodec *prores = avcodec_find_encoder_by_name("prores_v4l2m2m");
    CHECK(prores != NULL, "prores_v4l2m2m encoder not found");
    CHECK(avcodec_find_decoder_by_name("prores_v4l2m2m") != NULL, "prores_v4l2m2m decoder not found");
    CHECK(avcodec_find_encoder_by_name("mjpeg_v4l2m2m") != NULL, "mjpeg_v4l2m2m encoder not found");
    CHECK(avcodec_find_decoder_by_name("mjpeg_v4l2m2m") != NULL, "mjpeg_v4l2m2m decoder not found");

    ctx = avcodec_alloc_context3(prores);
    ctx->width = 1920;
    ctx->height = 1080;
    ctx->pix_fmt = AV_PIX_FMT_P216LE;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_BT709;
    ctx->colorspace = AVCOL_SPC_BT709;
    ctx->color_trc = AVCOL_TRC_BT709;
    ctx->color_range = AVCOL_RANGE_MPEG;

    ret = avcodec_open2(ctx, prores, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "prores_v4l2m2m open failed: %s", av_err2str(ret));
    CHECK(g_prores_s_fmt_out_hits > 0 &&
          g_prores_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_REC709 &&
          g_prores_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc == V4L2_YCBCR_ENC_709 &&
          g_prores_last_s_fmt_out_in.fmt.pix_mp.xfer_func == V4L2_XFER_FUNC_709 &&
          g_prores_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_LIM_RANGE,
          "prores S_FMT mismatch: cs=%u ycbcr=%u xfer=%u qt=%u",
          g_prores_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_prores_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc,
          g_prores_last_s_fmt_out_in.fmt.pix_mp.xfer_func,
          g_prores_last_s_fmt_out_in.fmt.pix_mp.quantization);
    printf("PASS: test_hevc_p010_and_prores_color\n");
    return 0;
}

static int test_h264_splane_ext_pix_format(void)
{
    reset_observations();
    g_ave_mplane = 0;
    const AVCodec *codec = avcodec_find_encoder_by_name("h264_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_BT709;
    ctx->colorspace = AVCOL_SPC_BT709;
    ctx->color_trc = AVCOL_TRC_IEC61966_2_1;
    ctx->color_range = AVCOL_RANGE_JPEG;

    int ret = avcodec_open2(ctx, codec, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "h264 splane sRGB full-range open failed: %s", av_err2str(ret));
    CHECK(g_ave_first_try_in.fmt.pix.colorspace == 0 &&
          g_ave_first_try_in.fmt.pix.bytesperline == 0,
          "splane probe received stale bytes from mplane apple-jpeg: cs=%u stride=%u",
          g_ave_first_try_in.fmt.pix.colorspace,
          g_ave_first_try_in.fmt.pix.bytesperline);
    CHECK(g_ave_last_s_fmt_out_in.fmt.pix.priv == V4L2_PIX_FMT_PRIV_MAGIC &&
          g_ave_last_s_fmt_out_in.fmt.pix.colorspace == V4L2_COLORSPACE_REC709 &&
          g_ave_last_s_fmt_out_in.fmt.pix.ycbcr_enc == V4L2_YCBCR_ENC_709 &&
          g_ave_last_s_fmt_out_in.fmt.pix.xfer_func == V4L2_XFER_FUNC_SRGB &&
          g_ave_last_s_fmt_out_in.fmt.pix.quantization == V4L2_QUANTIZATION_FULL_RANGE,
          "splane h264 S_FMT mismatch: priv=0x%x cs=%u ycbcr=%u xfer=%u qt=%u",
          g_ave_last_s_fmt_out_in.fmt.pix.priv,
          g_ave_last_s_fmt_out_in.fmt.pix.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix.ycbcr_enc,
          g_ave_last_s_fmt_out_in.fmt.pix.xfer_func,
          g_ave_last_s_fmt_out_in.fmt.pix.quantization);
    printf("PASS: test_h264_splane_ext_pix_format\n");
    return 0;
}

int main(void)
{
    int failed = 0;

    if (check_color_ranges("h264_v4l2m2m", 1, 1)) failed++;
    else printf("PASS: check_color_ranges(h264_v4l2m2m)\n");

    if (check_color_ranges("hevc_v4l2m2m", 1, 1)) failed++;
    else printf("PASS: check_color_ranges(hevc_v4l2m2m)\n");

    if (check_color_ranges("mjpeg_v4l2m2m", 0, 1)) failed++;
    else printf("PASS: check_color_ranges(mjpeg_v4l2m2m)\n");

    failed += test_h264_untagged_after_apple_jpeg();
    failed += test_h264_bt709_limited();
    failed += test_h264_srgb_full_range();
    failed += test_h264_partial_full_range_keeps_colorspace();
    failed += test_h264_full_range_rejected_fails();
    failed += test_decoder_probe_resets_stale_format();
    failed += test_hevc_p010_and_prores_color();
    failed += test_h264_splane_ext_pix_format();

    if (failed) {
        fprintf(stderr, "FAILED: %d test(s)\n", failed);
        return 1;
    }
    printf("ALL 11 V4L2 M2M COLOR & PROBE TESTS PASSED\n");
    return 0;
}
