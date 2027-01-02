#!/usr/bin/env bash
# Self-contained behavioral regression test for the xorg-xwayland aarch64
# direct-scanout resize pixmap patch. Stages minimal upstream xwayland-26.1.0
# excerpts in a temporary directory (read-only /workspace safe, zero network),
# applies the real checked-in patch with --fuzz=0, compiles the patched C code
# with gcc -Wall -Wextra -Werror, and verifies all resize/feedback/commit cases.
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
};
__XW_H__

cat >"$scratch/hw/xwayland/xwayland-dmabuf.c" <<'__XW_DMABUF__'
static void
xwl_window_dmabuf_feedback_done(void *data,
                                struct zwp_linux_dmabuf_feedback_v1 *dmabuf_feedback)
{
    struct xwl_window *xwl_window = data;
    (void) dmabuf_feedback;

    /* If the linux-dmabuf v4 per-surface feedback changed, make sure the
     * window buffers get re-created with appropriate parameters.
     */
    xwl_window_buffers_dispose(xwl_window, FALSE);
    xwl_window_realloc_pixmap(xwl_window);
}

static void
xwl_dmabuf_test_dummy(void) {}
__XW_DMABUF__

cat >"$scratch/hw/xwayland/xwayland-window-buffers.c" <<'__XW_BUF__'
PixmapPtr
xwl_window_swap_pixmap(struct xwl_window *xwl_window, Bool handle_sync)
{
    struct xwl_screen *xwl_screen = xwl_window->xwl_screen;
    WindowPtr surface_window = xwl_window->surface_window;
    struct xwl_window_buffer *xwl_window_buffer;
    PixmapPtr window_pixmap;
    (void) handle_sync;

    window_pixmap = (*xwl_screen->screen->GetWindowPixmap) (surface_window);

    xwl_window_buffer_add_damage_region(xwl_window);

    xwl_window_buffer = xwl_window_buffer_get_available(xwl_window);
    (void) xwl_window_buffer;
    return window_pixmap;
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
#include <stdio.h>

typedef int Bool;
#define FALSE 0
#define TRUE 1

struct zwp_linux_dmabuf_feedback_v1 {};
struct wp_tearing_control_v1 {};
struct wp_fractional_scale_v1 {};
struct xwl_dmabuf_feedback { int dummy; };
struct xwl_window_buffer { int dummy; };

typedef struct { int width, height; } DrawableRec;
typedef struct _Pixmap { DrawableRec drawable; int is_client; int scanout; } PixmapRec, *PixmapPtr;
typedef struct _Screen ScreenRec, *ScreenPtr;
typedef struct _Window {
    struct { ScreenPtr pScreen; } drawable;
    int winSize;
    PixmapPtr pixmap;
} WindowRec, *WindowPtr;

struct _Screen {
    PixmapPtr (*GetWindowPixmap)(WindowPtr);
    void (*SetWindowPixmap)(WindowPtr, PixmapPtr);
};

struct xwl_screen {
    ScreenPtr screen;
    void (*SetWindowPixmap)(WindowPtr, PixmapPtr);
};

#include "hw/xwayland/xwayland-window.h"

static struct xwl_window *g_xwl_win = NULL;
static struct xwl_screen *g_xwl_screen = NULL;
static int g_dispose_calls = 0;
static int g_realloc_calls = 0;
static PixmapRec g_scanout_pix = { .drawable = { 1920, 1080 }, .is_client = 0, .scanout = 1 };

static PixmapPtr mock_get_window_pixmap(WindowPtr w) { return w->pixmap; }
static void mock_set_window_pixmap(WindowPtr w, PixmapPtr p) { w->pixmap = p; }
static struct xwl_screen *xwl_screen_get(ScreenPtr s) { (void) s; return g_xwl_screen; }
static Bool RegionNotEmpty(int *r) { return *r != 0; }
static struct xwl_window *ensure_surface_for_window(WindowPtr w) { (void) w; return g_xwl_win; }
static void xwl_window_buffers_dispose(struct xwl_window *w, Bool force) {
    (void) w; (void) force; g_dispose_calls++;
}
static void xwl_window_buffer_add_damage_region(struct xwl_window *w) { (void) w; }
static struct xwl_window_buffer *xwl_window_buffer_get_available(struct xwl_window *w) {
    (void) w; return NULL;
}
static Bool xwl_is_client_pixmap(PixmapPtr p) { return p->is_client; }

void xwl_window_set_window_pixmap(WindowPtr window, PixmapPtr pixmap);

static void xwl_window_realloc_pixmap(struct xwl_window *w) {
    g_realloc_calls++;
    g_scanout_pix.drawable = w->surface_window->pixmap->drawable;
    /* Realloc replaces the window pixmap with a same-sized scanout pixmap. */
    xwl_window_set_window_pixmap(w->surface_window, &g_scanout_pix);
}

#include "hw/xwayland/xwayland-dmabuf.c"
#include "hw/xwayland/xwayland-window.c"
#include "hw/xwayland/xwayland-window-buffers.c"

int main(void) {
    ScreenRec screen = {
        .GetWindowPixmap = mock_get_window_pixmap,
        .SetWindowPixmap = xwl_window_set_window_pixmap,
    };
    struct xwl_screen xscreen = {
        .screen = &screen,
        .SetWindowPixmap = mock_set_window_pixmap,
    };
    PixmapRec orig_pix = { .drawable = { 800, 600 }, .is_client = 0, .scanout = 1 };
    PixmapRec resized_non_scanout = { .drawable = { 1920, 1080 }, .is_client = 0, .scanout = 0 };
    PixmapRec resized_client = { .drawable = { 1280, 720 }, .is_client = 1, .scanout = 0 };
    WindowRec win = { .drawable = { .pScreen = &screen }, .winSize = 1, .pixmap = &orig_pix };
    struct xwl_window xwin = { .xwl_screen = &xscreen, .surface_window = &win };

    g_xwl_win = &xwin;
    g_xwl_screen = &xscreen;

    /* 1. Resize marks window_pixmap_needs_realloc; first swap reallocates to scanout pixmap. */
    xwl_window_set_window_pixmap(&win, &resized_non_scanout);
    assert(g_dispose_calls == 1);
    assert(xwin.window_pixmap_needs_realloc == TRUE);

    PixmapPtr committed = xwl_window_swap_pixmap(&xwin, TRUE);
    assert(g_realloc_calls == 1);
    assert(xwin.window_pixmap_needs_realloc == FALSE);
    assert(committed == &g_scanout_pix && committed->scanout == 1);

    /* 2. Subsequent swap without another resize does not reallocate again. */
    committed = xwl_window_swap_pixmap(&xwin, TRUE);
    assert(g_realloc_calls == 1);
    assert(committed == &g_scanout_pix);

    /* 3. Feedback arriving after resize clears window_pixmap_needs_realloc so swap does not double-realloc. */
    PixmapRec resized_again = { .drawable = { 2560, 1440 }, .is_client = 0, .scanout = 0 };
    xwl_window_set_window_pixmap(&win, &resized_again);
    assert(xwin.window_pixmap_needs_realloc == TRUE);
    xwl_window_dmabuf_feedback_done(&xwin, NULL);
    assert(g_realloc_calls == 2);
    assert(xwin.window_pixmap_needs_realloc == FALSE);
    committed = xwl_window_swap_pixmap(&xwin, TRUE);
    assert(g_realloc_calls == 2);
    assert(committed->scanout == 1);

    /* 4. Client pixmap is not reallocated on swap and still clears the flag. */
    xwl_window_set_window_pixmap(&win, &resized_client);
    assert(xwin.window_pixmap_needs_realloc == TRUE);
    committed = xwl_window_swap_pixmap(&xwin, TRUE);
    assert(g_realloc_calls == 2);
    assert(xwin.window_pixmap_needs_realloc == FALSE);
    assert(committed == &resized_client);

    puts("PASS: 0001 xorg-xwayland resize pixmap direct-scanout reallocation");
    (void) xwl_dmabuf_test_dummy;
    return 0;
}
__TEST_C__

gcc -O2 -Wall -Wextra -Werror -I"$scratch" "$scratch/test_xwayland_resize.c" -o "$scratch/test_xwayland_resize"
out=$("$scratch/test_xwayland_resize")
printf '%s\n' "$out"
grep -Fq 'PASS:' <<<"$out"
