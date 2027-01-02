#!/usr/bin/env bash
# Self-contained behavioral regression test for the xorg-xwayland aarch64
# direct-scanout resize pixmap patch. Stages minimal upstream xwayland-26.1.0
# excerpts in a temporary directory (read-only /workspace safe, zero network),
# applies the real checked-in patch with --fuzz=0, compiles the patched C code
# with gcc -Wall -Wextra -Werror, and verifies resize, feedback, failed
# reallocation, buffer pooling/release, and window disposal cases.
set -euo pipefail

pkg_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

mkdir -p "$scratch/hw/xwayland"

cat >"$scratch/hw/xwayland/xwayland-window.h" <<'__XW_H__'
struct xwl_window {
    struct xwl_screen *xwl_screen;
    WindowPtr surface_window;
    struct xwl_dmabuf_feedback feedback;
    /* If TRUE, the window buffer format supports scanout with implicit modifier */
    Bool has_implicit_scanout_support;
    struct wp_tearing_control_v1 *tearing_control;
    struct wp_fractional_scale_v1 *fractional_scale;
    int fractional_scale_numerator;
    struct xorg_list window_buffers_available;
    struct xorg_list window_buffers_unavailable;
    OsTimerPtr window_buffers_timer;
    void *surface_sync;
};
__XW_H__

cat >"$scratch/hw/xwayland/xwayland-window-buffers.c" <<'__XW_BUF__'
struct xwl_window_buffer {
    struct xwl_window *xwl_window;
    PixmapPtr pixmap;
    RegionPtr damage_region;
    int refcnt;
    uint32_t time;
    struct xorg_list link_buffer;
};

static struct xwl_window_buffer *
xwl_window_buffer_new(struct xwl_window *xwl_window)
{
    struct xwl_window_buffer *xwl_window_buffer;

    xwl_window_buffer = calloc (1, sizeof(struct xwl_window_buffer));
    if (!xwl_window_buffer)
        return NULL;

    xwl_window_buffer->xwl_window = xwl_window;
    xwl_window_buffer->damage_region = RegionCreate(NullBox, 1);
    xwl_window_buffer->pixmap = NullPixmap;
    xwl_window_buffer->refcnt = 1;

    xorg_list_init(&xwl_window_buffer->link_buffer);

    return xwl_window_buffer;
}

static void
xwl_window_buffer_destroy_pixmap(struct xwl_window_buffer *xwl_window_buffer)
{
    ScreenPtr pScreen = xwl_window_buffer->pixmap->drawable.pScreen;

    xwl_pixmap_del_buffer_release_cb(xwl_window_buffer->pixmap);
    (*pScreen->DestroyPixmap) (xwl_window_buffer->pixmap);
    xwl_window_buffer->pixmap = NullPixmap;
}

static void
xwl_window_buffer_dispose(struct xwl_window_buffer *xwl_window_buffer)
{
    RegionDestroy(xwl_window_buffer->damage_region);

    if (xwl_window_buffer->pixmap) {
        xwl_window_buffer_destroy_pixmap (xwl_window_buffer);
    }

    xorg_list_del(&xwl_window_buffer->link_buffer);
    free(xwl_window_buffer);
}

static Bool
xwl_window_buffer_maybe_dispose(struct xwl_window_buffer *xwl_window_buffer)
{
    assert(xwl_window_buffer->refcnt > 0);

    if (--xwl_window_buffer->refcnt)
        return FALSE;

    xwl_window_buffer_dispose(xwl_window_buffer);

    return TRUE;
}

static struct xwl_window_buffer *
xwl_window_buffer_get_available(struct xwl_window *xwl_window)
{
    if (xorg_list_is_empty(&xwl_window->window_buffers_available))
        return NULL;

    return xorg_list_last_entry(&xwl_window->window_buffers_available,
                                struct xwl_window_buffer,
                                link_buffer);
}

static void
xwl_window_buffer_release_callback(void *data)
{
    struct xwl_window_buffer *xwl_window_buffer = data;
    struct xwl_window *xwl_window = xwl_window_buffer->xwl_window;
    struct xwl_window_buffer *oldest_available_buffer;

    /* Drop the reference on the buffer we took in get_pixmap. If that
     * frees the window buffer, we're done.
     */
    if (xwl_window_buffer_maybe_dispose(xwl_window_buffer))
        return;

    /* We append the buffers to the end of the list, as we pick the last
     * entry again when looking for new available buffers, that means the
     * least used buffers will remain at the beginning of the list so that
     * they can be garbage collected automatically after some time unused.
     */

    xorg_list_del(&xwl_window_buffer->link_buffer);
    xorg_list_append(&xwl_window_buffer->link_buffer,
                     &xwl_window->window_buffers_available);
    xwl_window_buffer->time = (uint32_t) GetTimeInMillis();

    oldest_available_buffer =
        xorg_list_first_entry(&xwl_window->window_buffers_available,
                             struct xwl_window_buffer,
                             link_buffer);

    /* Schedule next timer based on time of the oldest buffer */
    xwl_window->window_buffers_timer =
        TimerSet(xwl_window->window_buffers_timer,
                 TimerAbsolute,
                 oldest_available_buffer->time + BUFFER_TIMEOUT,
                 &xwl_window_buffer_timer_callback,
                 xwl_window);
}

static void
xwl_window_buffer_disposal(struct xwl_window_buffer *xwl_window_buffer, Bool force)
{
    if (force)
        xwl_window_buffer_dispose(xwl_window_buffer);
    else
        xwl_window_buffer_maybe_dispose(xwl_window_buffer);
}

void
xwl_window_buffers_dispose(struct xwl_window *xwl_window, Bool force)
{
    struct xwl_window_buffer *xwl_window_buffer, *tmp;

    xorg_list_for_each_entry_safe(xwl_window_buffer, tmp,
                                  &xwl_window->window_buffers_available,
                                  link_buffer) {
        xorg_list_del(&xwl_window_buffer->link_buffer);
        xwl_window_buffer_disposal(xwl_window_buffer, force);
    }

    xorg_list_for_each_entry_safe(xwl_window_buffer, tmp,
                                  &xwl_window->window_buffers_unavailable,
                                  link_buffer) {
        xorg_list_del(&xwl_window_buffer->link_buffer);
        xwl_window_buffer_disposal(xwl_window_buffer, force);
    }

    if (xwl_window->window_buffers_timer)
        TimerCancel(xwl_window->window_buffers_timer);
}

void
xwl_window_realloc_pixmap(struct xwl_window *xwl_window)
{
    PixmapPtr window_pixmap, new_window_pixmap;
    WindowPtr window;
    ScreenPtr screen;

    new_window_pixmap = xwl_window_allocate_pixmap(xwl_window);
    if (!new_window_pixmap)
        return;

    window = xwl_window->surface_window;
    screen = window->drawable.pScreen;
    window_pixmap = screen->GetWindowPixmap(window);
    copy_pixmap_area(window_pixmap,
                     new_window_pixmap,
                     0, 0,
                     window_pixmap->drawable.width,
                     window_pixmap->drawable.height);
    xwl_window_set_pixmap(xwl_window->surface_window, new_window_pixmap);
    screen->DestroyPixmap(window_pixmap);
}

PixmapPtr
xwl_window_swap_pixmap(struct xwl_window *xwl_window, Bool handle_sync)
{
    struct xwl_screen *xwl_screen = xwl_window->xwl_screen;
    WindowPtr surface_window = xwl_window->surface_window;
    struct xwl_window_buffer *xwl_window_buffer;
    PixmapPtr window_pixmap;

    window_pixmap = (*xwl_screen->screen->GetWindowPixmap) (surface_window);

    xwl_window_buffer_add_damage_region(xwl_window);

    xwl_window_buffer = xwl_window_buffer_get_available(xwl_window);
    if (xwl_window_buffer) {
        RegionPtr full_damage = xwl_window_buffer->damage_region;
        BoxPtr pBox = RegionRects(full_damage);
        int nBox = RegionNumRects(full_damage);
        while (nBox--) {
            copy_pixmap_area(window_pixmap,
                             xwl_window_buffer->pixmap,
                             pBox->x1 + surface_window->borderWidth,
                             pBox->y1 + surface_window->borderWidth,
                             pBox->x2 - pBox->x1,
                             pBox->y2 - pBox->y1);

            pBox++;
        }

        RegionEmpty(xwl_window_buffer->damage_region);
        xorg_list_del(&xwl_window_buffer->link_buffer);
        xwl_window_set_pixmap(surface_window, xwl_window_buffer->pixmap);

        /* Can't re-use client pixmap as a window buffer */
        if (xwl_is_client_pixmap(window_pixmap)) {
            xwl_window_buffer->pixmap = NULL;
            xwl_window_buffer_maybe_dispose(xwl_window_buffer);
            if (handle_sync)
                xwl_window_handle_pixmap_sync(xwl_window, window_pixmap, NULL);
            return window_pixmap;
        }
    } else {
        /* Can't re-use client pixmap as a window buffer */
        if (!xwl_is_client_pixmap(window_pixmap))
            xwl_window_buffer = xwl_window_buffer_new(xwl_window);

        window_pixmap->refcnt++;
        xwl_window_realloc_pixmap(xwl_window);

        if (!xwl_window_buffer) {
            if (handle_sync)
                xwl_window_handle_pixmap_sync(xwl_window, window_pixmap, NULL);
            return window_pixmap;
        }
    }

    xwl_window_buffer->pixmap = window_pixmap;

    /* Hold a reference on the buffer until it's released by the compositor */
    xwl_window_buffer->refcnt++;

    if (handle_sync &&
        xwl_window_handle_pixmap_sync(xwl_window, window_pixmap, xwl_window_buffer)) {
        xwl_pixmap_set_buffer_release_cb(xwl_window_buffer->pixmap,
                                         xwl_window_buffer_release_callback,
                                         xwl_window_buffer);

        if (xwl_window->surface_sync) {
            wp_linux_drm_syncobj_surface_v1_destroy(xwl_window->surface_sync);
            xwl_window->surface_sync = NULL;
        }
    }

    xorg_list_append(&xwl_window_buffer->link_buffer,
                     &xwl_window->window_buffers_unavailable);

    if (xorg_list_is_empty(&xwl_window->window_buffers_available))
        TimerCancel(xwl_window->window_buffers_timer);

    return xwl_window_buffer->pixmap;
}
__XW_BUF__

cat >"$scratch/hw/xwayland/xwayland-window.c" <<'__XW_WIN__'
void
xwl_window_set_window_pixmap(WindowPtr window,
                             PixmapPtr pixmap)
{
    ScreenPtr screen = window->drawable.pScreen;
    struct xwl_screen *xwl_screen;
    struct xwl_window *xwl_window;
    PixmapPtr old_pixmap;

    old_pixmap = (*screen->GetWindowPixmap) (window);
    xwl_screen = xwl_screen_get(screen);

    screen->SetWindowPixmap = xwl_screen->SetWindowPixmap;
    (*screen->SetWindowPixmap) (window, pixmap);
    xwl_screen->SetWindowPixmap = screen->SetWindowPixmap;
    screen->SetWindowPixmap = xwl_window_set_window_pixmap;

    if (!RegionNotEmpty(&window->winSize))
        return;

    xwl_window = ensure_surface_for_window(window);

    if (!xwl_window ||
        (old_pixmap->drawable.width == pixmap->drawable.width &&
         old_pixmap->drawable.height == pixmap->drawable.height))
       return;

    xwl_window_buffers_dispose(xwl_window, FALSE);
}

Bool
xwl_win_test_dummy(void) { return TRUE; }
__XW_WIN__

patch_out=$(patch -d "$scratch" -Np1 --fuzz=0 --no-backup-if-mismatch \
  -i "$pkg_dir/0001-xwayland-Replace-the-window-pixmap-composite-allocates-on-resize.patch" 2>&1) || {
  printf '%s\n' "$patch_out" >&2
  exit 1
}

cat >"$scratch/test_xwayland_resize.c" <<'__TEST_C__'
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

typedef int Bool;
typedef uint32_t CARD32;
typedef void *OsTimerPtr;
#define FALSE 0
#define TRUE 1
#define NullBox NULL
#define NullPixmap NULL
#define TimerAbsolute 0
#define BUFFER_TIMEOUT 1000

struct xorg_list {
    struct xorg_list *prev;
    struct xorg_list *next;
};

static void xorg_list_init(struct xorg_list *list) {
    list->prev = list;
    list->next = list;
}
static bool xorg_list_is_empty(const struct xorg_list *list) {
    return list->next == list;
}
static void xorg_list_del(struct xorg_list *entry) {
    entry->next->prev = entry->prev;
    entry->prev->next = entry->next;
    xorg_list_init(entry);
}
static void xorg_list_append(struct xorg_list *entry, struct xorg_list *head) {
    entry->next = head;
    entry->prev = head->prev;
    head->prev->next = entry;
    head->prev = entry;
}

#define xorg_container_of(ptr, type, member) \
    ((type *)((char *)(ptr) - offsetof(type, member)))
#define xorg_list_first_entry(head, type, member) \
    xorg_container_of((head)->next, type, member)
#define xorg_list_last_entry(head, type, member) \
    xorg_container_of((head)->prev, type, member)
#define xorg_list_for_each_entry_safe(pos, tmp, head, member) \
    for ((pos) = xorg_container_of((head)->next, typeof(*(pos)), member), \
         (tmp) = xorg_container_of((pos)->member.next, typeof(*(pos)), member); \
         &(pos)->member != (head); \
         (pos) = (tmp), \
         (tmp) = xorg_container_of((tmp)->member.next, typeof(*(pos)), member))

struct zwp_linux_dmabuf_feedback_v1 {};
struct wp_tearing_control_v1 {};
struct wp_fractional_scale_v1 {};
struct xwl_dmabuf_feedback { int dummy; };

typedef struct { int x1, y1, x2, y2; } BoxRec, *BoxPtr;
typedef struct { int num; } RegionRec, *RegionPtr;
typedef struct _Screen ScreenRec, *ScreenPtr;
typedef struct { ScreenPtr pScreen; int width, height; } DrawableRec;
typedef struct _Pixmap {
    DrawableRec drawable;
    int refcnt;
    int is_client;
    int scanout;
    int destroyed;
    void (*release_cb)(void *);
    void *release_data;
} PixmapRec, *PixmapPtr;

typedef struct _Window {
    struct { ScreenPtr pScreen; } drawable;
    int borderWidth;
    int winSize;
    PixmapPtr pixmap;
} WindowRec, *WindowPtr;

struct _Screen {
    PixmapPtr (*GetWindowPixmap)(WindowPtr);
    void (*SetWindowPixmap)(WindowPtr, PixmapPtr);
    Bool (*DestroyPixmap)(PixmapPtr);
};

struct xwl_screen {
    ScreenPtr screen;
    void (*SetWindowPixmap)(WindowPtr, PixmapPtr);
};

#include "hw/xwayland/xwayland-window.h"

static struct xwl_window *g_xwl_win = NULL;
static struct xwl_screen *g_xwl_screen = NULL;
static int g_alloc_calls = 0;
static int g_fail_allocs = 0;
static PixmapRec g_pool_pix[32];
static int g_pool_next = 0;

static PixmapPtr mock_get_window_pixmap(WindowPtr w) { return w->pixmap; }
static void mock_set_window_pixmap(WindowPtr w, PixmapPtr p) { w->pixmap = p; }
static Bool mock_destroy_pixmap(PixmapPtr p) {
    assert(p->refcnt > 0);
    if (--p->refcnt == 0)
        p->destroyed++;
    return TRUE;
}
static struct xwl_screen *xwl_screen_get(ScreenPtr s) { (void) s; return g_xwl_screen; }
static Bool RegionNotEmpty(int *r) { return *r != 0; }
static RegionPtr RegionCreate(void *b, int n) {
    (void) b; (void) n;
    return calloc(1, sizeof(RegionRec));
}
static void RegionDestroy(RegionPtr r) { free(r); }
static BoxPtr RegionRects(RegionPtr r) { (void) r; return NULL; }
static int RegionNumRects(RegionPtr r) { return r->num; }
static void RegionEmpty(RegionPtr r) { r->num = 0; }
static struct xwl_window *ensure_surface_for_window(WindowPtr w) { (void) w; return g_xwl_win; }
static void xwl_window_buffer_add_damage_region(struct xwl_window *w) { (void) w; }
static Bool xwl_is_client_pixmap(PixmapPtr p) { return p->is_client; }
static void copy_pixmap_area(PixmapPtr s, PixmapPtr d, int x, int y, int w, int h) {
    (void) s; (void) d; (void) x; (void) y; (void) w; (void) h;
}
static Bool xwl_window_handle_pixmap_sync(struct xwl_window *w, PixmapPtr p, void *b) {
    (void) w; (void) p; (void) b; return TRUE;
}
static void xwl_pixmap_set_buffer_release_cb(PixmapPtr p, void (*cb)(void *), void *data) {
    p->release_cb = cb;
    p->release_data = data;
}
static void xwl_pixmap_del_buffer_release_cb(PixmapPtr p) {
    p->release_cb = NULL;
    p->release_data = NULL;
}
static void wp_linux_drm_syncobj_surface_v1_destroy(void *s) { (void) s; }
static CARD32 GetTimeInMillis(void) { return 100; }
static CARD32 xwl_window_buffer_timer_callback(OsTimerPtr t, CARD32 time, void *arg) {
    (void) t; (void) time; (void) arg; return 0;
}
static OsTimerPtr TimerSet(OsTimerPtr t, int flags, CARD32 millis,
                           CARD32 (*cb)(OsTimerPtr, CARD32, void *), void *arg) {
    (void) t; (void) flags; (void) millis; (void) cb; (void) arg; return NULL;
}
static void TimerCancel(OsTimerPtr t) { (void) t; }

void xwl_window_set_window_pixmap(WindowPtr window, PixmapPtr pixmap);

static void xwl_window_set_pixmap(WindowPtr window, PixmapPtr pixmap) {
    window->drawable.pScreen->SetWindowPixmap(window, pixmap);
}

static PixmapPtr xwl_window_allocate_pixmap(struct xwl_window *w) {
    g_alloc_calls++;
    if (g_fail_allocs > 0) {
        g_fail_allocs--;
        return NULL;
    }
    assert(g_pool_next < 32);
    PixmapPtr p = &g_pool_pix[g_pool_next++];
    *p = (PixmapRec){
        .drawable = w->surface_window->pixmap->drawable,
        .refcnt = 1,
        .is_client = 0,
        .scanout = 1,
    };
    return p;
}

#include "hw/xwayland/xwayland-window-buffers.c"
#include "hw/xwayland/xwayland-window.c"

static void release_pixmap(PixmapPtr p) {
    if (p->release_cb) {
        void (*cb)(void *) = p->release_cb;
        void *data = p->release_data;
        p->release_cb = NULL;
        p->release_data = NULL;
        cb(data);
    }
}

int main(void) {
    ScreenRec screen = {
        .GetWindowPixmap = mock_get_window_pixmap,
        .SetWindowPixmap = xwl_window_set_window_pixmap,
        .DestroyPixmap = mock_destroy_pixmap,
    };
    struct xwl_screen xscreen = {
        .screen = &screen,
        .SetWindowPixmap = mock_set_window_pixmap,
    };
    PixmapRec orig_pix = { .drawable = { &screen, 800, 600 }, .refcnt = 1, .scanout = 1 };
    WindowRec win = { .drawable = { .pScreen = &screen }, .winSize = 1, .pixmap = &orig_pix };
    struct xwl_window xwin = { .xwl_screen = &xscreen, .surface_window = &win };
    xorg_list_init(&xwin.window_buffers_available);
    xorg_list_init(&xwin.window_buffers_unavailable);
    g_xwl_win = &xwin;
    g_xwl_screen = &xscreen;

    /* 1. Normal resize: replaced on first swap before commit; 0/6 swaps see resize pixmap. */
    PixmapRec resize_ok = { .drawable = { &screen, 1920, 1080 }, .refcnt = 1, .scanout = 0 };
    xwl_window_set_window_pixmap(&win, &resize_ok);
    assert(xwin.window_pixmap_needs_realloc == TRUE);
    for (int i = 0; i < 6; i++) {
        PixmapPtr p = xwl_window_swap_pixmap(&xwin, TRUE);
        assert(p != &resize_ok && p->scanout == 1);
        release_pixmap(p);
    }
    assert(resize_ok.destroyed == 1 && resize_ok.refcnt == 0);
    assert(xwin.window_pixmap_needs_realloc == FALSE);

    /* 2. Single allocator failure on resize swap: resize pixmap is presented ONCE,
     * never pooled, destroyed on release, and NEVER reappears on the next 5 swaps. */
    PixmapRec resize_fail1 = { .drawable = { &screen, 2560, 1440 }, .refcnt = 1, .scanout = 0 };
    xwl_window_set_window_pixmap(&win, &resize_fail1);
    assert(xwin.window_pixmap_needs_realloc == TRUE);
    g_fail_allocs = 1;

    PixmapPtr frame1 = xwl_window_swap_pixmap(&xwin, TRUE);
    assert(frame1 == &resize_fail1);
    assert(xwin.window_pixmap_needs_realloc == FALSE);
    release_pixmap(frame1);
    assert(resize_fail1.destroyed == 1 && resize_fail1.refcnt == 0);
    assert(xorg_list_is_empty(&xwin.window_buffers_available));

    for (int i = 0; i < 5; i++) {
        PixmapPtr p = xwl_window_swap_pixmap(&xwin, TRUE);
        assert(p != &resize_fail1 && p->scanout == 1);
        release_pixmap(p);
    }

    /* 3. Persistent failure across Frame 1 (both pre-swap and backbuffer realloc fail):
     * window_pixmap_needs_realloc stays TRUE so Frame 2 retries, replaces, and frees it. */
    PixmapRec resize_fail2 = { .drawable = { &screen, 1600, 900 }, .refcnt = 1, .scanout = 0 };
    xwl_window_set_window_pixmap(&win, &resize_fail2);
    g_fail_allocs = 2;

    frame1 = xwl_window_swap_pixmap(&xwin, TRUE);
    assert(frame1 == &resize_fail2);
    assert(xwin.window_pixmap_needs_realloc == TRUE);
    release_pixmap(frame1);
    assert(resize_fail2.refcnt == 1 && resize_fail2.destroyed == 0);
    assert(xorg_list_is_empty(&xwin.window_buffers_available));

    for (int i = 0; i < 5; i++) {
        PixmapPtr p = xwl_window_swap_pixmap(&xwin, TRUE);
        assert(p != &resize_fail2 && p->scanout == 1);
        release_pixmap(p);
    }
    assert(resize_fail2.destroyed == 1 && resize_fail2.refcnt == 0);
    assert(xwin.window_pixmap_needs_realloc == FALSE);

    /* 4. Failed dmabuf_feedback_done realloc leaves window_pixmap_needs_realloc TRUE
     * so the next swap still replaces the resize pixmap. */
    PixmapRec resize_fb = { .drawable = { &screen, 1920, 1200 }, .refcnt = 1, .scanout = 0 };
    xwl_window_set_window_pixmap(&win, &resize_fb);
    g_fail_allocs = 1;
    xwl_window_buffers_dispose(&xwin, FALSE);
    xwl_window_realloc_pixmap(&xwin);
    assert(xwin.window_pixmap_needs_realloc == TRUE);
    PixmapPtr p_fb = xwl_window_swap_pixmap(&xwin, TRUE);
    assert(p_fb != &resize_fb && p_fb->scanout == 1);
    assert(xwin.window_pixmap_needs_realloc == FALSE);
    release_pixmap(p_fb);

    /* 5. Client pixmap clears the flag without reallocating or pooling. */
    PixmapRec resize_client = { .drawable = { &screen, 1280, 720 }, .refcnt = 1, .is_client = 1, .scanout = 0 };
    xwl_window_set_window_pixmap(&win, &resize_client);
    assert(xwin.window_pixmap_needs_realloc == TRUE);
    int allocs_before = g_alloc_calls;
    PixmapPtr p_cli = xwl_window_swap_pixmap(&xwin, TRUE);
    assert(p_cli == &resize_client);
    assert(xwin.window_pixmap_needs_realloc == FALSE);
    /* Only the post-swap server backbuffer realloc runs (not a pre-swap realloc). */
    assert(g_alloc_calls == allocs_before + 1);

    /* 6. Force-dispose while a discard buffer is still unreleased frees cleanly. */
    PixmapRec resize_destroy = { .drawable = { &screen, 1024, 768 }, .refcnt = 1, .scanout = 0 };
    xwl_window_set_window_pixmap(&win, &resize_destroy);
    g_fail_allocs = 1;
    PixmapPtr p_d = xwl_window_swap_pixmap(&xwin, TRUE);
    assert(p_d == &resize_destroy);
    xwl_window_buffers_dispose(&xwin, TRUE);
    assert(resize_destroy.destroyed == 1 && resize_destroy.refcnt == 0);

    puts("PASS: 0001 xorg-xwayland resize pixmap reallocation and failed-alloc discard");
    (void) xwl_win_test_dummy;
    return 0;
}
__TEST_C__

gcc -O2 -Wall -Wextra -Werror -I"$scratch" "$scratch/test_xwayland_resize.c" -o "$scratch/test_xwayland_resize"
out=$("$scratch/test_xwayland_resize")
printf '%s\n' "$out"
grep -Fq 'PASS:' <<<"$out"
