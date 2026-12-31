/*
 * Behavioral V4L2 M2M test suite for libavcodec.
 *
 * Interposes /dev enumeration and V4L2 ioctls/poll/mmap for synthetic mock
 * devices (/dev/video90..video98) while forwarding all other paths and fds
 * to libc via dlsym(RTLD_NEXT, ...).
 */
#define _GNU_SOURCE
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <poll.h>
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
#include <libavutil/frame.h>
#include <libavutil/imgutils.h>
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
    DEV_LIMITED_NV12_AVE,
    DEV_APPLE_AVE,
    DEV_NV12M_H264_ENC,
    DEV_STALE_DEC,
    DEV_H264_DEC,
    DEV_APPLE_PRORES,
    DEV_MJPEG_DEC,
    DEV_RGB_DEC,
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
    int out_streamon;
    int cap_streamon;
    int out_queued;
    int cap_queued;
    int cap_in_driver;
    int cap_ready;
    int async_pending;
    int out_done_avail;
    int out_err_pending;
    int cap_err_pending;
    int eos_event_pending;
    int stop_sent;
    int cap_next_idx;
};

static struct mock_fd_state g_fds[MOCK_MAX_FDS];

/* Per-test toggles and recorded observations */
static int g_enable_limited_first;
static int g_nv12m_only_mode;
static int g_rgb_dec_mode;
static int g_ave_accept_full_range = 1;
static int g_ave_mplane = 1;
static int g_ave_driver_bcm2835;
static int g_dec_undersized_cap;
static int g_dec_srgb_601;
static int g_dec_eos_with_backlog;
static int g_mjpeg_stop_einval;
static int g_mjpeg_async_delay;
static int g_mjpeg_other_driver;
static int g_mjpeg_eos_before_frame;
static int g_mjpeg_eos_only_no_last;
static int g_mjpeg_next_pkt_error;
static int g_mjpeg_poll_stale_eintr;
static int g_mjpeg_poll_timeout_hits;
static int g_mjpeg_dec_restarts;
static int g_mjpeg_eos_sub_hits;
static int g_dec_cap_qbuf_hits;

static int g_limited_probe_hits;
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
static int g_jpeg_quality_set;
static int g_jpeg_quality_val;
static int g_nv12m_qbuf_hits;
static int g_mjpeg_stop_attempts;

static uint8_t g_mmap_planes[4][65536];

static const char *g_active_devs[12];

static void setup_default_devs(void)
{
    int n = 0;
    g_active_devs[n++] = "video90"; /* apple-jpeg */
    if (g_enable_limited_first)
        g_active_devs[n++] = "video91"; /* limited-only & NV12-only H264/HEVC encoder */
    if (g_nv12m_only_mode) {
        g_active_devs[n++] = "video93"; /* NV12M-only H264 encoder */
    } else {
        g_active_devs[n++] = "video92"; /* apple-ave (H264/HEVC, P010, full-range) */
    }
    g_active_devs[n++] = "video94"; /* stale H264 decoder (unsupported capture) */
    if (g_rgb_dec_mode)
        g_active_devs[n++] = "video98"; /* RGB24 H264 decoder (SRGB + 601) */
    else
        g_active_devs[n++] = "video95"; /* NV12 H264 decoder */
    g_active_devs[n++] = "video96"; /* apple-prores encoder */
    g_active_devs[n++] = "video97"; /* apple-jpeg MJPEG decoder */
    g_active_devs[n] = NULL;
}

static void reset_observations(void)
{
    memset(g_fds, 0, sizeof(g_fds));
    memset(g_mmap_planes, 0, sizeof(g_mmap_planes));
    g_enable_limited_first = 0;
    g_nv12m_only_mode = 0;
    g_rgb_dec_mode = 0;
    g_ave_accept_full_range = 1;
    g_ave_mplane = 1;
    g_ave_driver_bcm2835 = 0;
    g_dec_undersized_cap = 0;
    g_dec_srgb_601 = 0;
    g_dec_eos_with_backlog = 0;
    g_mjpeg_stop_einval = 0;
    g_mjpeg_async_delay = 0;
    g_mjpeg_other_driver = 0;
    g_mjpeg_eos_before_frame = 0;
    g_mjpeg_eos_only_no_last = 0;
    g_mjpeg_next_pkt_error = 0;
    g_mjpeg_poll_stale_eintr = 0;
    g_mjpeg_poll_timeout_hits = 0;
    g_mjpeg_dec_restarts = 0;
    g_mjpeg_eos_sub_hits = 0;
    g_dec_cap_qbuf_hits = 0;
    g_limited_probe_hits = 0;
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
    g_jpeg_quality_set = 0;
    g_jpeg_quality_val = -1;
    g_nv12m_qbuf_hits = 0;
    g_mjpeg_stop_attempts = 0;
    setup_default_devs();
}

static int alloc_mock_fd(enum mock_dev_kind kind)
{
    for (int i = 0; i < MOCK_MAX_FDS; i++) {
        if (!g_fds[i].in_use) {
            memset(&g_fds[i], 0, sizeof(g_fds[i]));
            g_fds[i].in_use = 1;
            g_fds[i].kind = kind;
            if (kind == DEV_APPLE_AVE || kind == DEV_LIMITED_NV12_AVE ||
                kind == DEV_NV12M_H264_ENC)
                g_fds[i].capture_pixfmt = V4L2_PIX_FMT_H264;
            if (kind == DEV_MJPEG_DEC)
                g_mjpeg_dec_restarts++;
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
        setup_default_devs();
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
        if (!g_active_devs[g_mock_dir.idx])
            return NULL;
        memset(&g_mock_dirent, 0, sizeof(g_mock_dirent));
        snprintf(g_mock_dirent.d_name, sizeof(g_mock_dirent.d_name), "%s",
                 g_active_devs[g_mock_dir.idx++]);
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
    if (strcmp(path, "/dev/video90") == 0) return alloc_mock_fd(DEV_APPLE_JPEG);
    if (strcmp(path, "/dev/video91") == 0) return alloc_mock_fd(DEV_LIMITED_NV12_AVE);
    if (strcmp(path, "/dev/video92") == 0) return alloc_mock_fd(DEV_APPLE_AVE);
    if (strcmp(path, "/dev/video93") == 0) return alloc_mock_fd(DEV_NV12M_H264_ENC);
    if (strcmp(path, "/dev/video94") == 0) return alloc_mock_fd(DEV_STALE_DEC);
    if (strcmp(path, "/dev/video95") == 0) return alloc_mock_fd(DEV_H264_DEC);
    if (strcmp(path, "/dev/video96") == 0) return alloc_mock_fd(DEV_APPLE_PRORES);
    if (strcmp(path, "/dev/video97") == 0) return alloc_mock_fd(DEV_MJPEG_DEC);
    if (strcmp(path, "/dev/video98") == 0) return alloc_mock_fd(DEV_RGB_DEC);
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

int poll(struct pollfd *fds, nfds_t nfds, int timeout)
{
    static int (*real_poll)(struct pollfd *, nfds_t, int) = NULL;
    if (!real_poll)
        real_poll = dlsym(RTLD_NEXT, "poll");
    for (nfds_t i = 0; i < nfds; i++) {
        struct mock_fd_state *st = get_mock_fd(fds[i].fd);
        if (st) {
            short re = 0;
            /* Simulate stale errno == EINTR on a poll() == 0 timeout. */
            if (st->kind == DEV_MJPEG_DEC && g_mjpeg_poll_stale_eintr &&
                timeout > 0 && (fds[i].events & (POLLIN | POLLRDNORM)) &&
                !(fds[i].events & (POLLOUT | POLLWRNORM))) {
                g_mjpeg_poll_timeout_hits++;
                fds[i].revents = 0;
                errno = EINTR;
                return 0;
            }
            /* Deliver POLLPRI (V4L2_EVENT_EOS) alone first before async frame
             * completes (NXP mxc-jpeg / apple-jpeg ordering). */
            if (st->kind == DEV_MJPEG_DEC && st->eos_event_pending &&
                (fds[i].events & POLLPRI)) {
                fds[i].revents = POLLPRI;
                return 1;
            }
            /* Raspberry Pi bcm2835-codec H.264 draining: report POLLPRI | POLLIN
             * together while completed CAPTURE frames remain queued. */
            if (st->kind == DEV_H264_DEC && st->eos_event_pending &&
                (fds[i].events & POLLPRI))
                re |= POLLPRI;
            /* Simulate async MJPEG decode completing only on a non-zero
             * CAPTURE-only wait (not on timeout==0 or POLLOUT-inclusive poll). */
            if (st->kind == DEV_MJPEG_DEC && st->async_pending > 0 &&
                timeout != 0 && (fds[i].events & (POLLIN | POLLRDNORM)) &&
                !(fds[i].events & (POLLOUT | POLLWRNORM))) {
                st->async_pending--;
                st->cap_ready++;
            }
            if ((fds[i].events & (POLLIN | POLLRDNORM)) &&
                (((st->cap_ready > 0 || st->cap_err_pending > 0) && st->cap_in_driver > 0) ||
                 (st->stop_sent && !g_mjpeg_eos_only_no_last)))
                re |= (POLLIN | POLLRDNORM);
            if ((fds[i].events & (POLLOUT | POLLWRNORM)) && st->out_done_avail > 0)
                re |= (POLLOUT | POLLWRNORM);
            fds[i].revents = re;
            return re ? 1 : 0;
        }
    }
    return real_poll(fds, nfds, timeout);
}

static void *mock_mmap_common(int fd, off_t off)
{
    (void)fd;
    int slot = (int)((off / 4096) & 3);
    return g_mmap_planes[slot];
}

void *mmap(void *addr, size_t len, int prot, int flags, int fd, off_t off)
{
    static void *(*real_mmap)(void *, size_t, int, int, int, off_t) = NULL;
    if (!real_mmap)
        real_mmap = dlsym(RTLD_NEXT, "mmap");
    if (get_mock_fd(fd))
        return mock_mmap_common(fd, off);
    return real_mmap(addr, len, prot, flags, fd, off);
}

#if defined(__GLIBC__)
void *mmap64(void *addr, size_t len, int prot, int flags, int fd, off64_t off)
{
    static void *(*real_mmap64)(void *, size_t, int, int, int, off64_t) = NULL;
    if (!real_mmap64)
        real_mmap64 = dlsym(RTLD_NEXT, "mmap64");
    if (get_mock_fd(fd))
        return mock_mmap_common(fd, (off_t)off);
    return real_mmap64(addr, len, prot, flags, fd, off);
}
#endif

int munmap(void *addr, size_t len)
{
    static int (*real_munmap)(void *, size_t) = NULL;
    if (!real_munmap)
        real_munmap = dlsym(RTLD_NEXT, "munmap");
    for (int i = 0; i < 4; i++) {
        if (addr == g_mmap_planes[i])
            return 0;
    }
    return real_munmap(addr, len);
}

static void fill_mplane_raw(struct v4l2_format *fmt, uint32_t pixfmt,
                            uint32_t w, uint32_t h,
                            uint32_t cs, uint32_t ycbcr, uint32_t xfer, uint32_t qt,
                            uint32_t stride, uint32_t sizeimage)
{
    fmt->fmt.pix_mp.width = w ? w : 64;
    fmt->fmt.pix_mp.height = h ? h : 64;
    fmt->fmt.pix_mp.pixelformat = pixfmt;
    fmt->fmt.pix_mp.num_planes = 1;
    fmt->fmt.pix_mp.plane_fmt[0].bytesperline = stride;
    fmt->fmt.pix_mp.plane_fmt[0].sizeimage = sizeimage;
    fmt->fmt.pix_mp.colorspace = cs;
    fmt->fmt.pix_mp.ycbcr_enc = ycbcr;
    fmt->fmt.pix_mp.xfer_func = xfer;
    fmt->fmt.pix_mp.quantization = qt;
}

static void fill_mplane_coded(struct v4l2_format *fmt, uint32_t pixfmt, uint32_t w, uint32_t h)
{
    fmt->fmt.pix_mp.width = w ? w : 64;
    fmt->fmt.pix_mp.height = h ? h : 64;
    fmt->fmt.pix_mp.pixelformat = pixfmt;
    fmt->fmt.pix_mp.num_planes = 1;
    fmt->fmt.pix_mp.plane_fmt[0].sizeimage = 8192;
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
        } else if (st->kind == DEV_LIMITED_NV12_AVE) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "limited-enc");
            snprintf((char *)cap->card, sizeof(cap->card), "Limited NV12 Enc");
        } else if (st->kind == DEV_APPLE_AVE) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "%s",
                     g_ave_driver_bcm2835 ? "bcm2835-codec" : "apple-ave");
            snprintf((char *)cap->card, sizeof(cap->card), "%s",
                     g_ave_driver_bcm2835 ? "bcm2835-codec-encode" : "Apple AVE");
            if (!g_ave_mplane) {
                cap->capabilities = V4L2_CAP_VIDEO_M2M | V4L2_CAP_STREAMING |
                                    V4L2_CAP_EXT_PIX_FORMAT | V4L2_CAP_DEVICE_CAPS;
                cap->device_caps = V4L2_CAP_VIDEO_M2M | V4L2_CAP_STREAMING |
                                   V4L2_CAP_EXT_PIX_FORMAT;
                return 0;
            }
        } else if (st->kind == DEV_NV12M_H264_ENC) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "nv12m-enc");
            snprintf((char *)cap->card, sizeof(cap->card), "NV12M Only Enc");
        } else if (st->kind == DEV_STALE_DEC) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "stale-h264-dec");
            snprintf((char *)cap->card, sizeof(cap->card), "Stale H264 Dec");
        } else if (st->kind == DEV_H264_DEC) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "mock-h264-dec");
            snprintf((char *)cap->card, sizeof(cap->card), "Mock H264 Dec");
        } else if (st->kind == DEV_APPLE_PRORES) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "apple-prores");
            snprintf((char *)cap->card, sizeof(cap->card), "Apple ProRes");
        } else if (st->kind == DEV_MJPEG_DEC) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "%s",
                     g_mjpeg_other_driver ? "mxc-jpeg" : "apple-jpeg");
            snprintf((char *)cap->card, sizeof(cap->card), "%s",
                     g_mjpeg_other_driver ? "NXP MXC JPEG decoder" : "Apple JPEG decoder");
        } else if (st->kind == DEV_RGB_DEC) {
            snprintf((char *)cap->driver, sizeof(cap->driver), "bcm2835-codec");
            snprintf((char *)cap->card, sizeof(cap->card), "Mock RGB Dec");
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
        if (st->kind == DEV_LIMITED_NV12_AVE) {
            if (out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_NV12; return 0; }
            if (!out) {
                if (f->index == 0) { f->pixelformat = V4L2_PIX_FMT_H264; return 0; }
                if (f->index == 1) { f->pixelformat = V4L2_PIX_FMT_HEVC; return 0; }
            }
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
        if (st->kind == DEV_NV12M_H264_ENC) {
            if (out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_NV12M; return 0; }
            if (!out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_H264; return 0; }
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
        if (st->kind == DEV_RGB_DEC) {
            if (out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_H264; return 0; }
            if (!out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_RGB24; return 0; }
            errno = EINVAL;
            return -1;
        }
        if (st->kind == DEV_APPLE_PRORES) {
            if (out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_P216; return 0; }
            if (!out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_PRORES; return 0; }
            errno = EINVAL;
            return -1;
        }
        if (st->kind == DEV_MJPEG_DEC) {
            if (out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_JPEG; return 0; }
            if (!out && f->index == 0) { f->pixelformat = V4L2_PIX_FMT_NV12; return 0; }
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
                fill_mplane_raw(fmt, V4L2_PIX_FMT_NV12, w, h,
                                V4L2_COLORSPACE_SRGB, V4L2_YCBCR_ENC_601,
                                V4L2_XFER_FUNC_SRGB, V4L2_QUANTIZATION_FULL_RANGE, 4096, 16384);
                if (is_set)
                    st->out_fmt = *fmt;
                return 0;
            }
            fill_mplane_coded(fmt, V4L2_PIX_FMT_JPEG, w, h);
            if (is_set)
                st->cap_fmt = *fmt;
            return 0;
        }

        if (st->kind == DEV_LIMITED_NV12_AVE) {
            if (out) {
                g_limited_probe_hits++;
                /* Always forces NV12 and clamps quantization to LIM_RANGE,
                 * while staining SRGB/601/FULL on TRY_FMT to stress probe-reset. */
                if (!is_set) {
                    fill_mplane_raw(fmt, V4L2_PIX_FMT_NV12, w, h,
                                    V4L2_COLORSPACE_SRGB, V4L2_YCBCR_ENC_601,
                                    V4L2_XFER_FUNC_SRGB, V4L2_QUANTIZATION_FULL_RANGE, 4096, 16384);
                } else {
                    fill_mplane_raw(fmt, V4L2_PIX_FMT_NV12, w, h,
                                    V4L2_COLORSPACE_REC709, V4L2_YCBCR_ENC_709,
                                    V4L2_XFER_FUNC_709, V4L2_QUANTIZATION_LIM_RANGE, w ? w : 64, 16384);
                    st->out_fmt = *fmt;
                }
                return 0;
            }
            if (pix != V4L2_PIX_FMT_H264 && pix != V4L2_PIX_FMT_HEVC)
                pix = V4L2_PIX_FMT_H264;
            fill_mplane_coded(fmt, pix, w, h);
            if (is_set) {
                st->capture_pixfmt = pix;
                st->cap_fmt = *fmt;
            }
            return 0;
        }

        if (st->kind == DEV_NV12M_H264_ENC) {
            if (out) {
                if (pix != V4L2_PIX_FMT_NV12M) {
                    errno = EINVAL;
                    return -1;
                }
                fmt->fmt.pix_mp.width = w ? w : 64;
                fmt->fmt.pix_mp.height = h ? h : 64;
                fmt->fmt.pix_mp.pixelformat = V4L2_PIX_FMT_NV12M;
                fmt->fmt.pix_mp.num_planes = 2;
                fmt->fmt.pix_mp.plane_fmt[0].bytesperline = fmt->fmt.pix_mp.width;
                fmt->fmt.pix_mp.plane_fmt[0].sizeimage = fmt->fmt.pix_mp.width * fmt->fmt.pix_mp.height;
                fmt->fmt.pix_mp.plane_fmt[1].bytesperline = fmt->fmt.pix_mp.width;
                fmt->fmt.pix_mp.plane_fmt[1].sizeimage = fmt->fmt.pix_mp.width * fmt->fmt.pix_mp.height / 2;
                if (is_set)
                    st->out_fmt = *fmt;
                return 0;
            }
            fill_mplane_coded(fmt, V4L2_PIX_FMT_H264, w, h);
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

                if (pix == V4L2_PIX_FMT_P010 && st->capture_pixfmt != V4L2_PIX_FMT_HEVC)
                    pix = V4L2_PIX_FMT_NV12;
                else if (pix != V4L2_PIX_FMT_NV12 && pix != V4L2_PIX_FMT_P010)
                    pix = V4L2_PIX_FMT_NV12;

                if (cs == V4L2_COLORSPACE_DEFAULT) {
                    cs = (h >= 720) ? V4L2_COLORSPACE_REC709 : V4L2_COLORSPACE_SMPTE170M;
                    ycbcr = V4L2_YCBCR_ENC_DEFAULT;
                    xfer = V4L2_XFER_FUNC_DEFAULT;
                    qt = V4L2_QUANTIZATION_DEFAULT;
                } else if (qt == V4L2_QUANTIZATION_FULL_RANGE && !g_ave_accept_full_range) {
                    qt = V4L2_QUANTIZATION_LIM_RANGE;
                }

                if (mp) {
                    fill_mplane_raw(fmt, pix, w, h, cs, ycbcr, xfer, qt, w ? w : 1280, 16384);
                } else {
                    fmt->fmt.pix.width = w ? w : 640;
                    fmt->fmt.pix.height = h ? h : 480;
                    fmt->fmt.pix.pixelformat = pix;
                    fmt->fmt.pix.bytesperline = w ? w : 1280;
                    fmt->fmt.pix.sizeimage = 16384;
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
                    fmt->fmt.pix.sizeimage = 8192;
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

        if (st->kind == DEV_H264_DEC || st->kind == DEV_RGB_DEC || st->kind == DEV_MJPEG_DEC) {
            if (out) {
                uint32_t coded = (st->kind == DEV_MJPEG_DEC) ? V4L2_PIX_FMT_JPEG : V4L2_PIX_FMT_H264;
                if (st->kind == DEV_H264_DEC) {
                    if (!is_set && g_dec_try_out_hits == 0)
                        g_dec_first_try_out_in = *fmt;
                    if (!is_set)
                        g_dec_try_out_hits++;
                }
                fill_mplane_coded(fmt, coded, w, h);
                if (is_set)
                    st->out_fmt = *fmt;
                return 0;
            } else {
                uint32_t raw = (st->kind == DEV_RGB_DEC) ? V4L2_PIX_FMT_RGB24 : V4L2_PIX_FMT_NV12;
                uint32_t cs = (st->kind == DEV_RGB_DEC || g_dec_srgb_601) ?
                              V4L2_COLORSPACE_SRGB : V4L2_COLORSPACE_REC709;
                uint32_t ycbcr = (st->kind == DEV_RGB_DEC || g_dec_srgb_601) ?
                                 V4L2_YCBCR_ENC_601 : V4L2_YCBCR_ENC_709;
                uint32_t stride = (st->kind == DEV_RGB_DEC) ? (w ? w * 3 : 192) : (w ? w : 64);
                uint32_t sz = g_dec_undersized_cap ? 100 : 16384;
                if (st->kind == DEV_H264_DEC) {
                    if (!is_set && g_dec_try_cap_hits == 0)
                        g_dec_first_try_cap_in = *fmt;
                    if (!is_set)
                        g_dec_try_cap_hits++;
                }
                fill_mplane_raw(fmt, raw, w, h, cs, ycbcr,
                                V4L2_XFER_FUNC_709, V4L2_QUANTIZATION_LIM_RANGE, stride, sz);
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
                                fmt->fmt.pix_mp.xfer_func, fmt->fmt.pix_mp.quantization, 2560, 16384);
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
    case VIDIOC_G_SELECTION: {
        struct v4l2_selection *sel = arg;
        sel->r.left = 0;
        sel->r.top = 0;
        sel->r.width = st->cap_fmt.fmt.pix_mp.width ? st->cap_fmt.fmt.pix_mp.width : 64;
        sel->r.height = st->cap_fmt.fmt.pix_mp.height ? st->cap_fmt.fmt.pix_mp.height : 64;
        return 0;
    }
    case VIDIOC_REQBUFS: {
        struct v4l2_requestbuffers *reqb = arg;
        if (reqb->count > 2)
            reqb->count = 2;
        return 0;
    }
    case VIDIOC_QUERYBUF: {
        struct v4l2_buffer *buf = arg;
        int out = V4L2_TYPE_IS_OUTPUT(buf->type);
        if (V4L2_TYPE_IS_MULTIPLANAR(buf->type) && buf->m.planes) {
            if (st->kind == DEV_NV12M_H264_ENC && out) {
                buf->length = 2;
                buf->m.planes[0].length = 16384;
                buf->m.planes[0].m.mem_offset = 0;
                buf->m.planes[1].length = 8192;
                buf->m.planes[1].m.mem_offset = 4096;
            } else {
                uint32_t sz = (!out && g_dec_undersized_cap) ? 100 : 16384;
                buf->length = 1;
                buf->m.planes[0].length = sz;
                buf->m.planes[0].m.mem_offset = out ? 0 : 8192;
            }
        } else {
            buf->length = 16384;
            buf->m.offset = 0;
        }
        return 0;
    }
    case VIDIOC_QBUF: {
        struct v4l2_buffer *buf = arg;
        if (V4L2_TYPE_IS_OUTPUT(buf->type)) {
            st->out_queued++;
            st->out_done_avail++;
            if (st->kind == DEV_NV12M_H264_ENC)
                g_nv12m_qbuf_hits++;
            if (st->kind == DEV_MJPEG_DEC && g_mjpeg_next_pkt_error) {
                /* Failed MJPEG job (apple-jpeg aj_finish contract): both OUTPUT
                 * and CAPTURE carry V4L2_BUF_FLAG_ERROR, CAPTURE bytesused==0. */
                g_mjpeg_next_pkt_error = 0;
                st->out_err_pending++;
                st->cap_err_pending++;
            } else if (st->kind == DEV_MJPEG_DEC && g_mjpeg_async_delay)
                st->async_pending++;
            else if (st->kind == DEV_H264_DEC || st->kind == DEV_RGB_DEC || st->kind == DEV_MJPEG_DEC)
                st->cap_ready++;
        } else {
            st->cap_queued++;
            st->cap_in_driver++;
            if (st->kind == DEV_H264_DEC)
                g_dec_cap_qbuf_hits++;
        }
        return 0;
    }
    case VIDIOC_DQBUF: {
        struct v4l2_buffer *buf = arg;
        if (V4L2_TYPE_IS_OUTPUT(buf->type)) {
            if (st->out_done_avail <= 0) {
                errno = EAGAIN;
                return -1;
            }
            st->out_done_avail--;
            buf->index = 0;
            buf->flags = 0;
            if (st->out_err_pending > 0) {
                st->out_err_pending--;
                buf->flags = V4L2_BUF_FLAG_ERROR;
            }
            return 0;
        } else {
            if (st->cap_err_pending > 0 && st->cap_in_driver > 0) {
                st->cap_err_pending--;
                st->cap_in_driver--;
                buf->index = (uint32_t)(st->cap_next_idx++ & 1);
                buf->flags = V4L2_BUF_FLAG_ERROR;
                if (V4L2_TYPE_IS_MULTIPLANAR(buf->type) && buf->m.planes) {
                    buf->length = 1;
                    buf->m.planes[0].bytesused = 0;
                    buf->m.planes[0].length = 16384;
                }
                return 0;
            }
            if (st->cap_ready > 0 && st->cap_in_driver > 0) {
                st->cap_ready--;
                st->cap_in_driver--;
                buf->index = (uint32_t)(st->cap_next_idx++ & 1);
                buf->flags = (st->stop_sent && !g_mjpeg_eos_only_no_last &&
                              st->cap_ready == 0) ? V4L2_BUF_FLAG_LAST : 0;
                if (V4L2_TYPE_IS_MULTIPLANAR(buf->type) && buf->m.planes) {
                    buf->length = 1;
                    buf->m.planes[0].bytesused = g_dec_undersized_cap ? 100 : 6144;
                    buf->m.planes[0].length = g_dec_undersized_cap ? 100 : 16384;
                }
                return 0;
            }
            if (st->stop_sent && !g_mjpeg_eos_only_no_last) {
                st->stop_sent = 0;
                if (st->kind == DEV_H264_DEC && g_dec_eos_with_backlog) {
                    errno = EPIPE;
                    return -1;
                }
                buf->index = 0;
                buf->flags = V4L2_BUF_FLAG_LAST;
                if (V4L2_TYPE_IS_MULTIPLANAR(buf->type) && buf->m.planes) {
                    buf->length = 1;
                    buf->m.planes[0].bytesused = 0;
                }
                return 0;
            }
            errno = EAGAIN;
            return -1;
        }
    }
    case VIDIOC_STREAMON: {
        int type = *(int *)arg;
        if (V4L2_TYPE_IS_OUTPUT(type)) st->out_streamon = 1;
        else st->cap_streamon = 1;
        return 0;
    }
    case VIDIOC_STREAMOFF: {
        int type = *(int *)arg;
        if (V4L2_TYPE_IS_OUTPUT(type)) st->out_streamon = 0;
        else st->cap_streamon = 0;
        return 0;
    }
    case VIDIOC_DECODER_CMD: {
        struct v4l2_decoder_cmd *cmd = arg;
        if (st->kind == DEV_MJPEG_DEC && cmd->cmd == V4L2_DEC_CMD_STOP) {
            g_mjpeg_stop_attempts++;
            if (g_mjpeg_stop_einval) {
                errno = EINVAL;
                return -1;
            }
            st->stop_sent = 1;
            if (g_mjpeg_eos_before_frame || g_mjpeg_eos_only_no_last)
                st->eos_event_pending = 1;
        } else if (st->kind == DEV_H264_DEC && cmd->cmd == V4L2_DEC_CMD_STOP &&
                   g_dec_eos_with_backlog) {
            st->stop_sent = 1;
            st->eos_event_pending = 1;
        }
        return 0;
    }
    case VIDIOC_SUBSCRIBE_EVENT: {
        struct v4l2_event_subscription *sub = arg;
        if (st->kind == DEV_MJPEG_DEC && sub && sub->type == V4L2_EVENT_EOS)
            g_mjpeg_eos_sub_hits++;
        return 0;
    }
    case VIDIOC_DQEVENT: {
        struct v4l2_event *ev = arg;
        memset(ev, 0, sizeof(*ev));
        if (st->eos_event_pending) {
            st->eos_event_pending = 0;
            ev->type = V4L2_EVENT_EOS;
            return 0;
        }
        errno = ENOENT;
        return -1;
    }
    case VIDIOC_S_PARM:
        return 0;
    case VIDIOC_S_EXT_CTRLS: {
        struct v4l2_ext_controls *ctrls = arg;
        if (ctrls->count == 1) {
#ifdef V4L2_CID_MPEG_VIDEO_HEVC_PROFILE
            if (st->kind == DEV_APPLE_AVE &&
                ctrls->controls[0].id == V4L2_CID_MPEG_VIDEO_HEVC_PROFILE) {
                g_ave_hevc_profile_set = 1;
                g_ave_hevc_profile_val = ctrls->controls[0].value;
            }
#endif
            if (st->kind == DEV_APPLE_JPEG &&
                ctrls->controls[0].id == V4L2_CID_JPEG_COMPRESSION_QUALITY) {
                g_jpeg_quality_set = 1;
                g_jpeg_quality_val = ctrls->controls[0].value;
            }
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
        if (ranges[i] == AVCOL_RANGE_MPEG) has_mpeg = 1;
        if (ranges[i] == AVCOL_RANGE_JPEG) has_jpeg = 1;
    }
    CHECK(has_mpeg == want_mpeg && has_jpeg == want_jpeg,
          "%s color_ranges mismatch: got mpeg=%d jpeg=%d, expected mpeg=%d jpeg=%d",
          codec_name, has_mpeg, has_jpeg, want_mpeg, want_jpeg);
    return 0;
}

static int test_h264_untagged_after_stale_probe(void)
{
    reset_observations();
    const AVCodec *codec = avcodec_find_encoder_by_name("h264_v4l2m2m");
    CHECK(codec != NULL, "h264_v4l2m2m not found");

    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};

    int ret = avcodec_open2(ctx, codec, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "untagged h264_v4l2m2m open failed: %s", av_err2str(ret));
    CHECK(g_ave_probe_try_fmt_hits > 0, "apple-ave was not probed");
    CHECK(g_ave_first_try_in.fmt.pix_mp.colorspace == 0 &&
          g_ave_first_try_in.fmt.pix_mp.ycbcr_enc == 0 &&
          g_ave_first_try_in.fmt.pix_mp.xfer_func == 0 &&
          g_ave_first_try_in.fmt.pix_mp.quantization == 0 &&
          g_ave_first_try_in.fmt.pix_mp.plane_fmt[0].bytesperline == 0,
          "stale format leaked into apple-ave probe TRY_FMT: cs=%u ycbcr=%u xfer=%u qt=%u stride=%u",
          g_ave_first_try_in.fmt.pix_mp.colorspace,
          g_ave_first_try_in.fmt.pix_mp.ycbcr_enc,
          g_ave_first_try_in.fmt.pix_mp.xfer_func,
          g_ave_first_try_in.fmt.pix_mp.quantization,
          g_ave_first_try_in.fmt.pix_mp.plane_fmt[0].bytesperline);
    CHECK(g_ave_s_fmt_out_hits > 0 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_DEFAULT &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc == V4L2_YCBCR_ENC_DEFAULT &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func == V4L2_XFER_FUNC_DEFAULT &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_DEFAULT,
          "untagged h264 S_FMT sent non-default colorimetry");
    printf("PASS: test_h264_untagged_after_stale_probe\n");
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
          "h264 bt709 S_FMT mismatch");
    printf("PASS: test_h264_bt709_limited\n");
    return 0;
}

static int test_h264_full_range_preserves_stock_sfmt(void)
{
    /* Direct API callers opening h264_v4l2m2m with AVCOL_RANGE_JPEG must remain
     * identical to upstream FFmpeg 9.1: open succeeds (no regression for callers)
     * and S_FMT(OUTPUT) does NOT inject V4L2_QUANTIZATION_FULL_RANGE (avoiding
     * unsignaled full-range bitstreams on apple-ave and affected bcm2835-codec
     * firmware) while still clearing stale apple-jpeg probe colorimetry. */
    reset_observations();
    g_ave_accept_full_range = 1;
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
    CHECK(ret == 0, "full-range h264_v4l2m2m on apple-ave unexpectedly failed: %s",
          av_err2str(ret));
    CHECK(g_ave_s_fmt_out_hits > 0 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization != V4L2_QUANTIZATION_FULL_RANGE,
          "full-range h264_v4l2m2m injected FULL_RANGE on apple-ave S_FMT (qt=%u)",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);

    /* Same invariant on single-planar bcm2835-codec (no unverified full-range H.264). */
    reset_observations();
    g_ave_driver_bcm2835 = 1;
    g_ave_mplane = 0;
    g_ave_accept_full_range = 1;
    ctx = avcodec_alloc_context3(codec);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_BT709;
    ctx->colorspace = AVCOL_SPC_BT709;
    ctx->color_trc = AVCOL_TRC_IEC61966_2_1;
    ctx->color_range = AVCOL_RANGE_JPEG;

    ret = avcodec_open2(ctx, codec, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "full-range h264_v4l2m2m on bcm2835-codec unexpectedly failed: %s",
          av_err2str(ret));
    CHECK(g_ave_s_fmt_out_hits > 0 &&
          g_ave_last_s_fmt_out_in.fmt.pix.quantization != V4L2_QUANTIZATION_FULL_RANGE,
          "full-range h264_v4l2m2m injected FULL_RANGE on bcm2835-codec S_FMT (qt=%u)",
          g_ave_last_s_fmt_out_in.fmt.pix.quantization);
    printf("PASS: test_h264_full_range_preserves_stock_sfmt\n");
    return 0;
}

static int test_hevc_and_h264_partial_and_display_p3(void)
{
    /* 1. True DCI-P3 (AVCOL_PRI_SMPTE431) maps to V4L2_COLORSPACE_DCI_P3 */
    reset_observations();
    const AVCodec *hevc = avcodec_find_encoder_by_name("hevc_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(hevc);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_SMPTE431;
    ctx->color_range = AVCOL_RANGE_JPEG;
    int ret = avcodec_open2(ctx, hevc, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "hevc_v4l2m2m DCI-P3 full-range open failed: %s", av_err2str(ret));
    CHECK(g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_DCI_P3 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_FULL_RANGE,
          "hevc_v4l2m2m DCI-P3 mismatch: cs=%u qt=%u",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);

    /* 2. Display P3 (AVCOL_PRI_SMPTE432) + explicit transfer + matrix + full range on HEVC:
     * must send V4L2_COLORSPACE_RAW (unspecified primaries=2) rather than V4L2_COLORSPACE_DCI_P3
     * (which would falsely stamp DCI theater white point code 11) or REC709 (code 1). */
    reset_observations();
    ctx = avcodec_alloc_context3(hevc);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_SMPTE432;
    ctx->color_trc = AVCOL_TRC_IEC61966_2_1;
    ctx->colorspace = AVCOL_SPC_BT709;
    ctx->color_range = AVCOL_RANGE_JPEG;
    ret = avcodec_open2(ctx, hevc, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "hevc_v4l2m2m Display P3 full-range open failed: %s", av_err2str(ret));
    CHECK(g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_RAW &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func == V4L2_XFER_FUNC_SRGB &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc == V4L2_YCBCR_ENC_709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_FULL_RANGE,
          "hevc_v4l2m2m Display P3 mismatch: cs=%u xfer=%u ycbcr=%u qt=%u",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);

    /* 3. Bare Display P3 (-color_primaries smpte432 alone) must NOT stamp DCI-P3 white point */
    reset_observations();
    ctx = avcodec_alloc_context3(hevc);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_SMPTE432;
    ret = avcodec_open2(ctx, hevc, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_DEFAULT,
          "bare Display P3 HEVC sent cs=%u (expected DEFAULT)",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace);

    /* 4. Unspecified primaries + full range AND unmapped FILM primaries + full range
     * (without transfer/matrix tags) on HEVC both preserve negotiated colorspace. */
    reset_observations();
    ctx = avcodec_alloc_context3(hevc);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_range = AVCOL_RANGE_JPEG;
    ret = avcodec_open2(ctx, hevc, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_REC709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_FULL_RANGE,
          "hevc partial full-range mismatch: cs=%u qt=%u",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);

    reset_observations();
    ctx = avcodec_alloc_context3(hevc);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_FILM;
    ctx->color_range = AVCOL_RANGE_JPEG;
    ret = avcodec_open2(ctx, hevc, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_REC709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_FULL_RANGE,
          "hevc FILM full-range without trc/matrix failed: ret=%d cs=%u qt=%u",
          ret, g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);

    /* 5. Display P3 + explicit transfer + matrix + limited range on H.264 -> V4L2_COLORSPACE_RAW */
    reset_observations();
    const AVCodec *h264 = avcodec_find_encoder_by_name("h264_v4l2m2m");
    ctx = avcodec_alloc_context3(h264);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_SMPTE432;
    ctx->color_trc = AVCOL_TRC_IEC61966_2_1;
    ctx->colorspace = AVCOL_SPC_BT709;
    ctx->color_range = AVCOL_RANGE_MPEG;
    ret = avcodec_open2(ctx, h264, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "h264_v4l2m2m Display P3 limited open failed: %s", av_err2str(ret));
    CHECK(g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_RAW &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func == V4L2_XFER_FUNC_SRGB &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc == V4L2_YCBCR_ENC_709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_LIM_RANGE,
          "h264_v4l2m2m Display P3 mismatch: cs=%u xfer=%u ycbcr=%u qt=%u",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.xfer_func,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);

    /* 6. Unspecified primaries + partial tags on H.264 preserves negotiated colorspace */
    reset_observations();
    ctx = avcodec_alloc_context3(h264);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->colorspace = AVCOL_SPC_BT709;
    ctx->color_range = AVCOL_RANGE_MPEG;
    ret = avcodec_open2(ctx, h264, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_REC709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc == V4L2_YCBCR_ENC_709 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization == V4L2_QUANTIZATION_LIM_RANGE,
          "h264_v4l2m2m partial limited mismatch: cs=%u ycbcr=%u qt=%u",
          g_ave_last_s_fmt_out_in.fmt.pix_mp.colorspace,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.ycbcr_enc,
          g_ave_last_s_fmt_out_in.fmt.pix_mp.quantization);
    printf("PASS: test_hevc_and_h264_partial_and_display_p3\n");
    return 0;
}

static int test_hevc_full_range_rejected_fails(void)
{
    reset_observations();
    g_ave_accept_full_range = 0;
    const AVCodec *codec = avcodec_find_encoder_by_name("hevc_v4l2m2m");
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
          "expected EINVAL when no encoder accepts HEVC full range, got %d (%s)",
          ret, av_err2str(ret));
    printf("PASS: test_hevc_full_range_rejected_fails\n");
    return 0;
}

static int test_multi_encoder_skips_limited_and_nv12_only(void)
{
    /* 1. Limited-only HEVC encoder before full-range Apple AVE */
    reset_observations();
    g_enable_limited_first = 1;
    const AVCodec *hevc = avcodec_find_encoder_by_name("hevc_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(hevc);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_BT709;
    ctx->color_range = AVCOL_RANGE_JPEG;
    int ret = avcodec_open2(ctx, hevc, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "full-range hevc skipped compatible encoder: %s", av_err2str(ret));
    CHECK(g_limited_probe_hits > 0 && g_ave_s_fmt_out_hits > 0,
          "did not probe limited encoder first and fall through to apple-ave");
    CHECK(g_ave_first_try_in.fmt.pix_mp.colorspace == 0 &&
          g_ave_first_try_in.fmt.pix_mp.plane_fmt[0].bytesperline == 0,
          "limited encoder stained apple-ave probe TRY_FMT: cs=%u stride=%u",
          g_ave_first_try_in.fmt.pix_mp.colorspace,
          g_ave_first_try_in.fmt.pix_mp.plane_fmt[0].bytesperline);

    /* 2. NV12-only HEVC encoder before P010-capable Apple AVE */
    reset_observations();
    g_enable_limited_first = 1;
    ctx = avcodec_alloc_context3(hevc);
    ctx->width = 1920;
    ctx->height = 1080;
    ctx->pix_fmt = AV_PIX_FMT_P010LE;
    ctx->time_base = (AVRational){1, 30};
    ret = avcodec_open2(ctx, hevc, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "P010 hevc skipped compatible encoder: %s", av_err2str(ret));
    CHECK(g_limited_probe_hits > 0 && g_ave_s_fmt_out_hits > 0 &&
          g_ave_last_s_fmt_out_in.fmt.pix_mp.pixelformat == V4L2_PIX_FMT_P010,
          "P010 hevc did not skip NV12-only encoder to apple-ave");
    printf("PASS: test_multi_encoder_skips_limited_and_nv12_only\n");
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
          "hevc P010 S_FMT mismatch");
#ifdef V4L2_CID_MPEG_VIDEO_HEVC_PROFILE
    CHECK(g_ave_hevc_profile_set && g_ave_hevc_profile_val == V4L2_MPEG_VIDEO_HEVC_PROFILE_MAIN_10,
          "hevc P010 did not select MAIN_10 profile");
#endif

    reset_observations();
    const AVCodec *prores = avcodec_find_encoder_by_name("prores_v4l2m2m");
    CHECK(prores != NULL && avcodec_find_decoder_by_name("prores_v4l2m2m") != NULL, "prores missing");
    CHECK(avcodec_find_encoder_by_name("mjpeg_v4l2m2m") != NULL &&
          avcodec_find_decoder_by_name("mjpeg_v4l2m2m") != NULL, "mjpeg missing");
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
    CHECK(ret == 0 && g_prores_s_fmt_out_hits > 0 &&
          g_prores_last_s_fmt_out_in.fmt.pix_mp.colorspace == V4L2_COLORSPACE_REC709,
          "prores S_FMT mismatch");
    printf("PASS: test_hevc_p010_and_prores_color\n");
    return 0;
}

static int test_splane_ext_pix_format(void)
{
    /* 1. Single-planar H.264 limited range after mplane probe */
    reset_observations();
    g_ave_mplane = 0;
    const AVCodec *h264 = avcodec_find_encoder_by_name("h264_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(h264);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_BT709;
    ctx->colorspace = AVCOL_SPC_BT709;
    ctx->color_trc = AVCOL_TRC_IEC61966_2_1;
    ctx->color_range = AVCOL_RANGE_MPEG;

    int ret = avcodec_open2(ctx, h264, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "h264 splane sRGB limited open failed: %s", av_err2str(ret));
    CHECK(g_ave_first_try_in.fmt.pix.colorspace == 0 &&
          g_ave_first_try_in.fmt.pix.bytesperline == 0,
          "splane h264 probe received stale bytes from mplane device");
    CHECK(g_ave_last_s_fmt_out_in.fmt.pix.priv == V4L2_PIX_FMT_PRIV_MAGIC &&
          g_ave_last_s_fmt_out_in.fmt.pix.colorspace == V4L2_COLORSPACE_REC709 &&
          g_ave_last_s_fmt_out_in.fmt.pix.ycbcr_enc == V4L2_YCBCR_ENC_709 &&
          g_ave_last_s_fmt_out_in.fmt.pix.xfer_func == V4L2_XFER_FUNC_SRGB &&
          g_ave_last_s_fmt_out_in.fmt.pix.quantization == V4L2_QUANTIZATION_LIM_RANGE,
          "splane h264 S_FMT mismatch");

    /* 2. Single-planar HEVC full range after limited-only mplane probe */
    reset_observations();
    g_ave_mplane = 0;
    g_enable_limited_first = 1;
    const AVCodec *hevc = avcodec_find_encoder_by_name("hevc_v4l2m2m");
    ctx = avcodec_alloc_context3(hevc);
    ctx->width = 1280;
    ctx->height = 720;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->color_primaries = AVCOL_PRI_BT709;
    ctx->colorspace = AVCOL_SPC_BT709;
    ctx->color_trc = AVCOL_TRC_IEC61966_2_1;
    ctx->color_range = AVCOL_RANGE_JPEG;

    ret = avcodec_open2(ctx, hevc, NULL);
    avcodec_free_context(&ctx);
    CHECK(ret == 0, "hevc splane sRGB full-range open failed: %s", av_err2str(ret));
    CHECK(g_ave_first_try_in.fmt.pix.colorspace == 0 &&
          g_ave_first_try_in.fmt.pix.bytesperline == 0,
          "splane hevc probe received stale bytes from mplane device");
    CHECK(g_ave_last_s_fmt_out_in.fmt.pix.priv == V4L2_PIX_FMT_PRIV_MAGIC &&
          g_ave_last_s_fmt_out_in.fmt.pix.colorspace == V4L2_COLORSPACE_REC709 &&
          g_ave_last_s_fmt_out_in.fmt.pix.ycbcr_enc == V4L2_YCBCR_ENC_709 &&
          g_ave_last_s_fmt_out_in.fmt.pix.xfer_func == V4L2_XFER_FUNC_SRGB &&
          g_ave_last_s_fmt_out_in.fmt.pix.quantization == V4L2_QUANTIZATION_FULL_RANGE,
          "splane hevc S_FMT mismatch");
    printf("PASS: test_splane_ext_pix_format\n");
    return 0;
}

static int test_nv12m_single_buf_frame_no_crash(void)
{
    reset_observations();
    g_nv12m_only_mode = 1;
    const AVCodec *codec = avcodec_find_encoder_by_name("h264_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->width = 64;
    ctx->height = 64;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};

    int ret = avcodec_open2(ctx, codec, NULL);
    CHECK(ret == 0, "NV12M-only encoder open failed: %s", av_err2str(ret));

    AVFrame *frame = av_frame_alloc();
    frame->format = AV_PIX_FMT_NV12;
    frame->width = 64;
    frame->height = 64;
    CHECK(av_frame_get_buffer(frame, 0) == 0, "av_frame_get_buffer failed");
    CHECK(frame->buf[0] != NULL && frame->buf[1] == NULL && frame->data[1] != NULL,
          "expected single-buf NV12 layout");
    memset(frame->data[0], 0x5A, (size_t)frame->linesize[0] * 64);
    memset(frame->data[1], 0xA5, (size_t)frame->linesize[1] * 32);

    ret = avcodec_send_frame(ctx, frame);
    av_frame_free(&frame);
    avcodec_free_context(&ctx);
    CHECK(ret == 0 && g_nv12m_qbuf_hits == 1,
          "NV12M single-buf send_frame failed: ret=%d qbuf=%d", ret, g_nv12m_qbuf_hits);
    CHECK(g_mmap_planes[0][0] == 0x5A && g_mmap_planes[1][0] == 0xA5,
          "NV12M plane copy mismatch: y=0x%02x uv=0x%02x",
          g_mmap_planes[0][0], g_mmap_planes[1][0]);
    printf("PASS: test_nv12m_single_buf_frame_no_crash\n");
    return 0;
}

static int open_mjpeg_with_quality(int flags, int global_quality, int *out_quality)
{
    reset_observations();
    const AVCodec *codec = avcodec_find_encoder_by_name("mjpeg_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->width = 64;
    ctx->height = 64;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    ctx->time_base = (AVRational){1, 30};
    ctx->flags |= flags;
    ctx->global_quality = global_quality;
    int ret = avcodec_open2(ctx, codec, NULL);
    avcodec_free_context(&ctx);
    if (ret < 0 || !g_jpeg_quality_set)
        return -1;
    *out_quality = g_jpeg_quality_val;
    return 0;
}

static int test_mjpeg_quality_qscale_vs_global(void)
{
    int q_global = 0, q2 = 0, q10 = 0;
    CHECK(open_mjpeg_with_quality(0, 85, &q_global) == 0 && q_global == 85,
          "global_quality=85 gave %d", q_global);
    CHECK(open_mjpeg_with_quality(AV_CODEC_FLAG_QSCALE, 2 * FF_QP2LAMBDA, &q2) == 0,
          "-q:v 2 failed");
    CHECK(open_mjpeg_with_quality(AV_CODEC_FLAG_QSCALE, 10 * FF_QP2LAMBDA, &q10) == 0,
          "-q:v 10 failed");
    CHECK(q2 > q10 && q2 <= 100 && q10 >= 1,
          "expected -q:v 2 quality (%d) > -q:v 10 quality (%d)", q2, q10);
    printf("PASS: test_mjpeg_quality_qscale_vs_global (global=%d q2=%d q10=%d)\n",
           q_global, q2, q10);
    return 0;
}

static void make_minimal_jpeg(uint8_t *buf, size_t *len, uint16_t w, uint16_t h)
{
    static const uint8_t tmpl[] = {
        0xff, 0xd8,             /* SOI */
        0xff, 0xc0, 0x00, 0x11, /* SOF0, len=17 */
        0x08,                   /* precision */
        0x00, 0x40,             /* height */
        0x00, 0x40,             /* width */
        0x03,                   /* components */
        0x01, 0x22, 0x00,
        0x02, 0x11, 0x01,
        0x03, 0x11, 0x01,
        0xff, 0xd9              /* EOI */
    };
    memcpy(buf, tmpl, sizeof(tmpl));
    buf[7] = (uint8_t)(h >> 8);
    buf[8] = (uint8_t)(h & 0xff);
    buf[9] = (uint8_t)(w >> 8);
    buf[10] = (uint8_t)(w & 0xff);
    *len = sizeof(tmpl);
}

static int test_mjpeg_size_change_invalid_sof_and_stop_failure(void)
{
    reset_observations();
    g_mjpeg_stop_einval = 1;
    const AVCodec *codec = avcodec_find_decoder_by_name("mjpeg_v4l2m2m");
    CHECK(codec != NULL, "mjpeg_v4l2m2m decoder not found");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->coded_width = 64;
    ctx->coded_height = 64;
    ctx->max_pixels = 64 * 64;

    int ret = avcodec_open2(ctx, codec, NULL);
    CHECK(ret == 0, "mjpeg_v4l2m2m decoder open failed: %s", av_err2str(ret));
    int initial_opens = g_mjpeg_dec_restarts;

    uint8_t j64[32], jbig[32], j32[32];
    size_t l64, lbig, l32;
    make_minimal_jpeg(j64, &l64, 64, 64);
    make_minimal_jpeg(jbig, &lbig, 256, 256); /* exceeds max_pixels */
    make_minimal_jpeg(j32, &l32, 32, 32);

    AVPacket *pkt = av_packet_alloc();
    AVFrame *frame = av_frame_alloc();

    /* 1. Decode valid 64x64 frame */
    pkt->data = j64;
    pkt->size = (int)l64;
    CHECK(avcodec_send_packet(ctx, pkt) == 0, "send first 64x64 jpeg failed");
    CHECK(avcodec_receive_frame(ctx, frame) == 0, "receive first 64x64 jpeg failed");
    av_frame_unref(frame);

    /* 2. Send oversized SOF (> max_pixels): must fail without tearing down live decoder */
    pkt->data = jbig;
    pkt->size = (int)lbig;
    ret = avcodec_send_packet(ctx, pkt);
    if (ret == 0)
        ret = avcodec_receive_frame(ctx, frame);
    CHECK(ret == AVERROR_INVALIDDATA, "expected INVALIDDATA on oversized SOF, got %d", ret);

    /* 3. Subsequent valid 64x64 frame must still decode on intact context */
    pkt->data = j64;
    pkt->size = (int)l64;
    CHECK(avcodec_send_packet(ctx, pkt) == 0, "send 64x64 after oversized SOF failed");
    CHECK(avcodec_receive_frame(ctx, frame) == 0, "receive 64x64 after oversized SOF failed");
    av_frame_unref(frame);

    /* 4. Valid size change (64x64 -> 32x32) with STOP returning EINVAL while the
     * last 64x64 frame is still decoding asynchronously: must deliver BOTH frames
     * (no dropped 64x64 frame) and restart cleanly without hanging. */
    g_mjpeg_async_delay = 1;
    pkt->data = j64;
    pkt->size = (int)l64;
    CHECK(avcodec_send_packet(ctx, pkt) == 0, "send async 64x64 before size change failed");
    /* 64x64 frame is still async_pending (not ready on timeout=0); now send 32x32 */
    pkt->data = j32;
    pkt->size = (int)l32;
    CHECK(avcodec_send_packet(ctx, pkt) == 0, "send 32x32 jpeg failed");
    CHECK(avcodec_receive_frame(ctx, frame) == 0, "dropped async 64x64 frame before size change");
    CHECK(frame->width == 64 && frame->height == 64,
          "expected drained 64x64 frame before size change, got %dx%d",
          frame->width, frame->height);
    av_frame_unref(frame);

    /* Now receive the 32x32 frame after restart */
    g_mjpeg_async_delay = 0;
    CHECK(avcodec_receive_frame(ctx, frame) == 0, "receive 32x32 jpeg after STOP EINVAL failed");
    CHECK(g_mjpeg_stop_attempts > 0 && g_mjpeg_dec_restarts > initial_opens,
          "expected MJPEG restart after STOP failure (stop=%d opens=%d->%d)",
          g_mjpeg_stop_attempts, initial_opens, g_mjpeg_dec_restarts);

    av_frame_free(&frame);
    av_packet_free(&pkt);
    avcodec_free_context(&ctx);
    printf("PASS: test_mjpeg_size_change_invalid_sof_and_stop_failure\n");
    return 0;
}

static int test_mjpeg_normal_eof_stop_failure(void)
{
    reset_observations();
    g_mjpeg_stop_einval = 1;
    const AVCodec *codec = avcodec_find_decoder_by_name("mjpeg_v4l2m2m");
    CHECK(codec != NULL, "mjpeg_v4l2m2m decoder not found");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->coded_width = 64;
    ctx->coded_height = 64;
    CHECK(avcodec_open2(ctx, codec, NULL) == 0, "mjpeg decoder open failed");

    uint8_t j64[32];
    size_t l64;
    make_minimal_jpeg(j64, &l64, 64, 64);

    AVPacket *pkt = av_packet_alloc();
    AVFrame *frame = av_frame_alloc();
    pkt->data = j64;
    pkt->size = (int)l64;

    /* 1. Send sync frame 1, then send async-delayed frame 2 + immediate EOF while STOP fails */
    CHECK(avcodec_send_packet(ctx, pkt) == 0, "send frame 1 failed");
    CHECK(avcodec_receive_frame(ctx, frame) == 0, "receive frame 1 failed");
    av_frame_unref(frame);

    g_mjpeg_async_delay = 1;
    CHECK(avcodec_send_packet(ctx, pkt) == 0, "send async frame 2 failed");
    CHECK(avcodec_send_packet(ctx, NULL) == 0, "send EOF failed");

    int got_frame2 = 0;
    int eof_ret = 0;
    for (int i = 0; i < 4; i++) {
        int r = avcodec_receive_frame(ctx, frame);
        if (r == 0) {
            got_frame2++;
            av_frame_unref(frame);
            continue;
        }
        eof_ret = r;
        break;
    }
    CHECK(got_frame2 == 1, "lost last async MJPEG frame at EOF when STOP returned EINVAL (got=%d)", got_frame2);
    CHECK(eof_ret == AVERROR_EOF,
          "expected AVERROR_EOF at fixed-size MJPEG stream end when STOP returns EINVAL, got %d (%s)",
          eof_ret, av_err2str(eof_ret));
    CHECK(g_mjpeg_stop_attempts > 0, "STOP was not attempted on normal EOF");
    CHECK(avcodec_receive_frame(ctx, frame) == AVERROR_EOF,
          "subsequent receive_frame after EOF did not return AVERROR_EOF");

    av_frame_free(&frame);
    av_packet_free(&pkt);
    avcodec_free_context(&ctx);
    printf("PASS: test_mjpeg_normal_eof_stop_failure\n");
    return 0;
}

static int test_mjpeg_eos_before_last_frame_and_eos_only(void)
{
    uint8_t j64[32];
    size_t l64;
    make_minimal_jpeg(j64, &l64, 64, 64);

    /* 1. NXP mxc-jpeg / apple-jpeg ordering: V4L2_EVENT_EOS (POLLPRI) arrives
     * BEFORE the final CAPTURE buffer becomes readable (POLLIN). Both drivers
     * subscribe to V4L2_EVENT_EOS, defer EOF while mjpeg_in_flight > 0, deliver
     * the final frame, and return AVERROR_EOF immediately afterward. */
    for (int other = 0; other <= 1; other++) {
        reset_observations();
        g_mjpeg_other_driver = other;
        g_mjpeg_async_delay = 1;
        g_mjpeg_eos_before_frame = 1;
        g_mjpeg_eos_only_no_last = 1;

        const AVCodec *codec = avcodec_find_decoder_by_name("mjpeg_v4l2m2m");
        CHECK(codec != NULL, "mjpeg_v4l2m2m decoder not found");
        AVCodecContext *ctx = avcodec_alloc_context3(codec);
        ctx->coded_width = 64;
        ctx->coded_height = 64;
        CHECK(avcodec_open2(ctx, codec, NULL) == 0, "mjpeg open failed (other=%d)", other);
        CHECK(g_mjpeg_eos_sub_hits == 1,
              "driver (other=%d) did not subscribe to V4L2_EVENT_EOS (hits=%d)",
              other, g_mjpeg_eos_sub_hits);

        AVPacket *pkt = av_packet_alloc();
        AVFrame *frame = av_frame_alloc();
        pkt->data = j64;
        pkt->size = (int)l64;

        CHECK(avcodec_send_packet(ctx, pkt) == 0, "send async jpeg failed (other=%d)", other);
        CHECK(avcodec_send_packet(ctx, NULL) == 0, "send EOF failed (other=%d)", other);
        CHECK(avcodec_receive_frame(ctx, frame) == 0,
              "early V4L2_EVENT_EOS dropped final MJPEG frame (other=%d)", other);
        av_frame_unref(frame);
        CHECK(avcodec_receive_frame(ctx, frame) == AVERROR_EOF,
              "expected AVERROR_EOF after final MJPEG frame (other=%d)", other);

        av_frame_free(&frame);
        av_packet_free(&pkt);
        avcodec_free_context(&ctx);
    }

    /* 2. EOS-only MJPEG driver with 0 frames in flight when V4L2_EVENT_EOS arrives
     * (no V4L2_BUF_FLAG_LAST): still terminates cleanly with AVERROR_EOF. */
    reset_observations();
    g_mjpeg_other_driver = 1;
    g_mjpeg_eos_only_no_last = 1;
    const AVCodec *codec = avcodec_find_decoder_by_name("mjpeg_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->coded_width = 64;
    ctx->coded_height = 64;
    CHECK(avcodec_open2(ctx, codec, NULL) == 0, "eos-only mjpeg open failed");
    AVPacket *pkt = av_packet_alloc();
    AVFrame *frame = av_frame_alloc();
    pkt->data = j64;
    pkt->size = (int)l64;
    CHECK(avcodec_send_packet(ctx, pkt) == 0, "eos-only send frame failed");
    CHECK(avcodec_receive_frame(ctx, frame) == 0, "eos-only receive frame failed");
    av_frame_unref(frame);
    CHECK(avcodec_send_packet(ctx, NULL) == 0, "eos-only send EOF failed");
    CHECK(avcodec_receive_frame(ctx, frame) == AVERROR_EOF,
          "eos-only driver with 0 in-flight frames did not return AVERROR_EOF");
    av_frame_free(&frame);
    av_packet_free(&pkt);
    avcodec_free_context(&ctx);

    printf("PASS: test_mjpeg_eos_before_last_frame_and_eos_only\n");
    return 0;
}

static int test_mjpeg_poll_eintr_timeout_no_hang(void)
{
    /* Stale errno == EINTR before poll() == 0 timeout must NOT loop forever. */
    reset_observations();
    g_mjpeg_stop_einval = 1;
    g_mjpeg_async_delay = 1;
    g_mjpeg_poll_stale_eintr = 1;
    const AVCodec *codec = avcodec_find_decoder_by_name("mjpeg_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->coded_width = 64;
    ctx->coded_height = 64;
    CHECK(avcodec_open2(ctx, codec, NULL) == 0, "mjpeg open failed");

    uint8_t j64[32];
    size_t l64;
    make_minimal_jpeg(j64, &l64, 64, 64);
    AVPacket *pkt = av_packet_alloc();
    AVFrame *frame = av_frame_alloc();
    pkt->data = j64;
    pkt->size = (int)l64;

    CHECK(avcodec_send_packet(ctx, pkt) == 0, "send async jpeg failed");
    CHECK(avcodec_send_packet(ctx, NULL) == 0, "send EOF failed");
    int ret = avcodec_receive_frame(ctx, frame);
    CHECK(ret == AVERROR_EOF,
          "expected AVERROR_EOF on stale-EINTR poll timeout, got %d (%s)",
          ret, av_err2str(ret));
    CHECK(g_mjpeg_poll_timeout_hits == 1,
          "expected exactly 1 bounded poll timeout, got %d",
          g_mjpeg_poll_timeout_hits);

    av_frame_free(&frame);
    av_packet_free(&pkt);
    avcodec_free_context(&ctx);
    printf("PASS: test_mjpeg_poll_eintr_timeout_no_hang\n");
    return 0;
}

static int test_mjpeg_error_empty_cap_does_not_drop_next_frame(void)
{
    /* Failed JPEG #1 produces V4L2_BUF_FLAG_ERROR on BOTH OUTPUT and CAPTURE
     * (CAPTURE bytesused == 0, no V4L2_BUF_FLAG_LAST), followed by valid async
     * JPEG #2. Must NOT double-decrement mjpeg_in_flight or end drain early on
     * bytesused == 0: valid JPEG #2 must be delivered, followed by INVALIDDATA
     * and EOF. Verify both STOP-failure (capture_only_poll) and normal STOP. */
    uint8_t j64[32];
    size_t l64;
    make_minimal_jpeg(j64, &l64, 64, 64);

    for (int stop_fails = 0; stop_fails <= 1; stop_fails++) {
        reset_observations();
        g_mjpeg_stop_einval = stop_fails;
        g_mjpeg_async_delay = 1;

        const AVCodec *codec = avcodec_find_decoder_by_name("mjpeg_v4l2m2m");
        AVCodecContext *ctx = avcodec_alloc_context3(codec);
        ctx->coded_width = 64;
        ctx->coded_height = 64;
        CHECK(avcodec_open2(ctx, codec, NULL) == 0,
              "mjpeg open failed (stop_fails=%d)", stop_fails);

        AVPacket *pkt = av_packet_alloc();
        AVFrame *frame = av_frame_alloc();
        pkt->data = j64;
        pkt->size = (int)l64;

        /* Prime queues with a sync frame first, then queue Bad #1 + Async Valid #2 + EOF. */
        g_mjpeg_async_delay = 0;
        CHECK(avcodec_send_packet(ctx, pkt) == 0, "send prime frame failed");
        CHECK(avcodec_receive_frame(ctx, frame) == 0, "receive prime frame failed");
        av_frame_unref(frame);

        g_mjpeg_async_delay = 1;
        g_mjpeg_next_pkt_error = 1;
        CHECK(avcodec_send_packet(ctx, pkt) == 0,
              "send bad jpeg #1 failed (stop_fails=%d)", stop_fails);
        CHECK(avcodec_send_packet(ctx, pkt) == 0,
              "send valid async jpeg #2 failed (stop_fails=%d)", stop_fails);
        CHECK(avcodec_send_packet(ctx, NULL) == 0,
              "send EOF failed (stop_fails=%d)", stop_fails);

        int got_valid = 0, got_invalid = 0, got_eof = 0;
        for (int i = 0; i < 6; i++) {
            int r = avcodec_receive_frame(ctx, frame);
            if (r == 0) {
                got_valid++;
                av_frame_unref(frame);
            } else if (r == AVERROR_INVALIDDATA) {
                got_invalid++;
            } else if (r == AVERROR_EOF) {
                got_eof = 1;
                break;
            } else {
                CHECK(0, "unexpected receive_frame=%d (%s) (stop_fails=%d)",
                      r, av_err2str(r), stop_fails);
            }
        }
        CHECK(got_valid == 1 && got_invalid == 1 && got_eof == 1,
              "bad+valid drain mismatch (stop_fails=%d): valid=%d invalid=%d eof=%d",
              stop_fails, got_valid, got_invalid, got_eof);

        av_frame_free(&frame);
        av_packet_free(&pkt);
        avcodec_free_context(&ctx);
    }

    printf("PASS: test_mjpeg_error_empty_cap_does_not_drop_next_frame\n");
    return 0;
}

static int test_capture_buffer_too_small_no_stale_buf0(void)
{
    reset_observations();
    g_dec_undersized_cap = 1;
    const AVCodec *codec = avcodec_find_decoder_by_name("h264_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->coded_width = 64;
    ctx->coded_height = 64;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    CHECK(avcodec_open2(ctx, codec, NULL) == 0, "decoder open failed");

    uint8_t dummy[8] = { 0, 0, 0, 1, 0x65, 0x88, 0x84, 0x00 };
    AVPacket *pkt = av_packet_alloc();
    AVFrame *frame = av_frame_alloc();
    pkt->data = dummy;
    pkt->size = sizeof(dummy);

    /* Send 6 undersized frames (> 2 REQBUFS capture slots): every rejected buffer
     * must be requeued immediately so CAPTURE never exhausts or stalls. */
    int qbuf_before = g_dec_cap_qbuf_hits;
    for (int i = 0; i < 6; i++) {
        int r1 = avcodec_send_packet(ctx, pkt);
        int r2 = (r1 == 0) ? avcodec_receive_frame(ctx, frame) : r1;
        CHECK(r2 == AVERROR(EINVAL),
              "iter %d: expected EINVAL on undersized capture buffer, got %d", i, r2);
        CHECK(frame->buf[0] == NULL,
              "iter %d: undersized capture left non-null frame->buf[0]", i);
        int r3 = avcodec_receive_frame(ctx, frame);
        CHECK(r3 != AVERROR_BUG,
              "iter %d: next receive_frame hit AVERROR_BUG from stale buffer_frame", i);
    }
    /* Initial 2 capture buffers + 6 requeues = >= 8 total capture QBUFs */
    CHECK(g_dec_cap_qbuf_hits >= qbuf_before + 8,
          "rejected capture buffers were not requeued (qbuf hits %d -> %d)",
          qbuf_before, g_dec_cap_qbuf_hits);

    av_frame_free(&frame);
    av_packet_free(&pkt);
    avcodec_free_context(&ctx);
    printf("PASS: test_capture_buffer_too_small_no_stale_buf0 (requeued=%d)\n",
           g_dec_cap_qbuf_hits - qbuf_before);
    return 0;
}

static int test_rgb_vs_ycbcr_srgb_601_colorspace(void)
{
    uint8_t dummy[8] = { 0, 0, 0, 1, 0x65, 0x88, 0x84, 0x00 };
    AVPacket *pkt = av_packet_alloc();
    AVFrame *frame = av_frame_alloc();
    pkt->data = dummy;
    pkt->size = sizeof(dummy);

    /* 1. RGB24 with V4L2_COLORSPACE_SRGB + V4L2_YCBCR_ENC_601 must stay AVCOL_SPC_RGB */
    reset_observations();
    g_rgb_dec_mode = 1;
    const AVCodec *codec = avcodec_find_decoder_by_name("h264_v4l2m2m");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->coded_width = 64;
    ctx->coded_height = 64;
    ctx->pix_fmt = AV_PIX_FMT_RGB24;
    CHECK(avcodec_open2(ctx, codec, NULL) == 0, "rgb decoder open failed");
    CHECK(avcodec_send_packet(ctx, pkt) == 0 && avcodec_receive_frame(ctx, frame) == 0,
          "rgb decode failed");
    CHECK(frame->colorspace == AVCOL_SPC_RGB,
          "RGB24 with SRGB+601 mislabeled as colorspace=%d (expected AVCOL_SPC_RGB=%d)",
          frame->colorspace, AVCOL_SPC_RGB);
    av_frame_unref(frame);
    avcodec_free_context(&ctx);

    /* 2. NV12 with V4L2_COLORSPACE_SRGB + V4L2_YCBCR_ENC_601 must map to AVCOL_SPC_BT470BG */
    reset_observations();
    g_dec_srgb_601 = 1;
    ctx = avcodec_alloc_context3(codec);
    ctx->coded_width = 64;
    ctx->coded_height = 64;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    CHECK(avcodec_open2(ctx, codec, NULL) == 0, "nv12 srgb decoder open failed");
    CHECK(avcodec_send_packet(ctx, pkt) == 0 && avcodec_receive_frame(ctx, frame) == 0,
          "nv12 srgb decode failed");
    CHECK(frame->colorspace == AVCOL_SPC_BT470BG,
          "NV12 with SRGB+601 got colorspace=%d (expected AVCOL_SPC_BT470BG=%d)",
          frame->colorspace, AVCOL_SPC_BT470BG);
    av_frame_free(&frame);
    av_packet_free(&pkt);
    avcodec_free_context(&ctx);

    printf("PASS: test_rgb_vs_ycbcr_srgb_601_colorspace\n");
    return 0;
}

static int test_h264_drain_eos_with_backlog_frames(void)
{
    /* Simulates Raspberry Pi bcm2835-codec H.264 draining: STOP emits
     * V4L2_EVENT_EOS (POLLPRI | POLLIN together) while 2 completed CAPTURE
     * frames remain queued. First dequeue sets ctx->done on EOS and returns
     * frame 1; next receive MUST still dequeue frame 2 before returning EOF. */
    reset_observations();
    g_dec_eos_with_backlog = 1;
    const AVCodec *codec = avcodec_find_decoder_by_name("h264_v4l2m2m");
    CHECK(codec != NULL, "h264_v4l2m2m decoder not found");
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    ctx->coded_width = 64;
    ctx->coded_height = 64;
    ctx->pix_fmt = AV_PIX_FMT_NV12;
    CHECK(avcodec_open2(ctx, codec, NULL) == 0, "h264 decoder open failed");

    uint8_t dummy[8] = { 0, 0, 0, 1, 0x65, 0x88, 0x84, 0x00 };
    AVPacket *pkt = av_packet_alloc();
    AVFrame *frame = av_frame_alloc();
    pkt->data = dummy;
    pkt->size = sizeof(dummy);

    /* Prime decoder so output + capture are streaming, then build a 2-frame backlog. */
    CHECK(avcodec_send_packet(ctx, pkt) == 0, "prime H264 send failed");
    CHECK(avcodec_receive_frame(ctx, frame) == 0, "prime H264 receive failed");
    av_frame_unref(frame);

    /* Enqueue 2 more frames into the mock's capture backlog, then send EOF. */
    struct mock_fd_state *h264_st = NULL;
    for (int i = 0; i < MOCK_MAX_FDS; i++) {
        if (g_fds[i].in_use && g_fds[i].kind == DEV_H264_DEC) {
            h264_st = &g_fds[i];
            break;
        }
    }
    CHECK(h264_st != NULL, "active H264 mock fd not found");
    h264_st->cap_ready = 2;

    CHECK(avcodec_send_packet(ctx, NULL) == 0, "H264 send EOF failed");

    int got_frames = 0, got_eof = 0;
    for (int i = 0; i < 4; i++) {
        int r = avcodec_receive_frame(ctx, frame);
        if (r == 0) {
            got_frames++;
            av_frame_unref(frame);
        } else if (r == AVERROR_EOF) {
            got_eof = 1;
            break;
        } else {
            CHECK(0, "unexpected H264 drain receive_frame=%d (%s)", r, av_err2str(r));
        }
    }
    CHECK(got_frames == 2 && got_eof == 1,
          "H264 EOS+backlog drain dropped frames: got_frames=%d got_eof=%d",
          got_frames, got_eof);

    av_frame_free(&frame);
    av_packet_free(&pkt);
    avcodec_free_context(&ctx);
    printf("PASS: test_h264_drain_eos_with_backlog_frames\n");
    return 0;
}

int main(void)
{
    int failed = 0;

    if (check_color_ranges("h264_v4l2m2m", 1, 0)) failed++;
    else printf("PASS: check_color_ranges(h264_v4l2m2m)\n");

    if (check_color_ranges("hevc_v4l2m2m", 1, 1)) failed++;
    else printf("PASS: check_color_ranges(hevc_v4l2m2m)\n");

    if (check_color_ranges("mjpeg_v4l2m2m", 0, 1)) failed++;
    else printf("PASS: check_color_ranges(mjpeg_v4l2m2m)\n");

    failed += test_h264_untagged_after_stale_probe();
    failed += test_h264_bt709_limited();
    failed += test_h264_full_range_preserves_stock_sfmt();
    failed += test_hevc_and_h264_partial_and_display_p3();
    failed += test_hevc_full_range_rejected_fails();
    failed += test_multi_encoder_skips_limited_and_nv12_only();
    failed += test_decoder_probe_resets_stale_format();
    failed += test_hevc_p010_and_prores_color();
    failed += test_splane_ext_pix_format();
    failed += test_nv12m_single_buf_frame_no_crash();
    failed += test_mjpeg_quality_qscale_vs_global();
    failed += test_mjpeg_size_change_invalid_sof_and_stop_failure();
    failed += test_mjpeg_normal_eof_stop_failure();
    failed += test_mjpeg_eos_before_last_frame_and_eos_only();
    failed += test_mjpeg_poll_eintr_timeout_no_hang();
    failed += test_mjpeg_error_empty_cap_does_not_drop_next_frame();
    failed += test_capture_buffer_too_small_no_stale_buf0();
    failed += test_rgb_vs_ycbcr_srgb_601_colorspace();
    failed += test_h264_drain_eos_with_backlog_frames();

    if (failed) {
        fprintf(stderr, "FAILED: %d test(s)\n", failed);
        return 1;
    }
    printf("ALL 22 V4L2 M2M BEHAVIORAL TESTS PASSED\n");
    return 0;
}
