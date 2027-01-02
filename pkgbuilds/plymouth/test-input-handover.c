/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Regression test: evdev keystrokes arriving while no renderer is attached
 * (e.g. during simpledrm -> apple-drm handover while keyboards are activated)
 * must be buffered in strict FIFO order with XKB modifier state preserved,
 * flushed once a replacement renderer attaches, capped in size, and cleared
 * immediately when keyboards are deactivated. */
#include "config.h"

#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input-event-codes.h>
#include <linux/input.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <libevdev-1.0/libevdev/libevdev.h>
#include <xkbcommon/xkbcommon.h>

#define MOCK_EVDEV_PATH "/dev/input/mock-handover-kbd"

static int mock_read_fd = -1;

struct mock_evdev
{
        int fd;
};

static int
mock_open (const char *path, int flags, ...)
{
        if (strcmp (path, MOCK_EVDEV_PATH) == 0) {
                int dup_fd = fcntl (mock_read_fd, F_DUPFD_CLOEXEC, 0);
                assert (dup_fd >= 0);
                assert (fcntl (dup_fd, F_SETFL, flags & O_NONBLOCK) == 0);
                return dup_fd;
        }
        return open (path, flags);
}

static struct libevdev *
mock_libevdev_new (void)
{
        struct mock_evdev *m = calloc (1, sizeof(*m));
        assert (m != NULL);
        m->fd = -1;
        return (struct libevdev *) m;
}

static int
mock_libevdev_set_fd (struct libevdev *dev, int fd)
{
        ((struct mock_evdev *) dev)->fd = fd;
        return 0;
}

static void
mock_libevdev_free (struct libevdev *dev)
{
        free (dev);
}

static int
mock_libevdev_next_event (struct libevdev *dev, unsigned int flags, struct input_event *ev)
{
        struct mock_evdev *m = (struct mock_evdev *) dev;
        ssize_t n;

        (void) flags;
        n = read (m->fd, ev, sizeof(*ev));
        if (n == (ssize_t) sizeof(*ev))
                return LIBEVDEV_READ_STATUS_SUCCESS;
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK))
                return -EAGAIN;
        if (n == 0)
                return -EAGAIN;
        return -errno;
}

static const char *
mock_libevdev_get_name (const struct libevdev *dev)
{
        (void) dev;
        return "Mock Apple SPI Keyboard";
}

static int
mock_libevdev_has_event_type (const struct libevdev *dev, unsigned int type)
{
        (void) dev;
        return type == EV_KEY;
}

#define open mock_open
#define libevdev_new mock_libevdev_new
#define libevdev_set_fd mock_libevdev_set_fd
#define libevdev_free mock_libevdev_free
#define libevdev_next_event mock_libevdev_next_event
#define libevdev_get_name mock_libevdev_get_name
#define libevdev_has_event_type mock_libevdev_has_event_type

#include "src/libply-splash-core/ply-input-device.c"

#undef open
#undef libevdev_new
#undef libevdev_set_fd
#undef libevdev_free
#undef libevdev_next_event
#undef libevdev_get_name
#undef libevdev_has_event_type

typedef struct
{
        char   received[8192];
        size_t len;
} sink_t;

static ply_input_device_input_result_t
on_sink_key (void               *user_data,
             ply_input_device_t *dev,
             const char         *text)
{
        sink_t *sink = user_data;
        size_t n = strlen (text);

        (void) dev;
        assert (sink->len + n < sizeof(sink->received));
        memcpy (sink->received + sink->len, text, n);
        sink->len += n;
        sink->received[sink->len] = '\0';
        return PLY_INPUT_RESULT_CONSUMED;
}

static void
on_sink_leds (void               *user_data,
              ply_input_device_t *dev)
{
        (void) user_data;
        (void) dev;
}

static void
send_ev (int write_fd, uint16_t code, int32_t value)
{
        struct input_event ev = { 0 };

        ev.type = EV_KEY;
        ev.code = code;
        ev.value = value;
        assert (write (write_fd, &ev, sizeof(ev)) == (ssize_t) sizeof(ev));
}

static void
tap_key (int write_fd, uint16_t code)
{
        send_ev (write_fd, code, 1);
        send_ev (write_fd, code, 0);
}

static void
on_pump_done (void             *user_data,
              ply_event_loop_t *loop)
{
        bool *done = user_data;

        (void) loop;
        *done = true;
}

static void
pump_for (ply_event_loop_t *loop, double seconds)
{
        bool done = false;

        ply_event_loop_watch_for_timeout (loop, seconds, on_pump_done, &done);
        while (!done)
                ply_event_loop_process_pending_events (loop);
}

int
main (void)
{
        int pfd[2];
        struct xkb_context *xkb_ctx;
        struct xkb_keymap *xkb_map;
        struct xkb_rule_names names = { .layout = "us" };
        ply_event_loop_t *loop = ply_event_loop_get_default ();
        ply_input_device_t *dev;
        sink_t sink_a = { 0 };
        sink_t sink_b = { 0 };
        sink_t sink_c = { 0 };
        sink_t sink_d = { 0 };

        assert (pipe2 (pfd, O_NONBLOCK | O_CLOEXEC) == 0);
        mock_read_fd = pfd[0];

        xkb_ctx = xkb_context_new (XKB_CONTEXT_NO_FLAGS);
        assert (xkb_ctx != NULL);
        xkb_map = xkb_keymap_new_from_names (xkb_ctx, &names, XKB_MAP_COMPILE_NO_FLAGS);
        assert (xkb_map != NULL);

        dev = ply_input_device_open (xkb_ctx, xkb_map, MOCK_EVDEV_PATH, XKB_KEY_NoSymbol);
        assert (dev != NULL);

        /* 1. Active renderer A receives initial passphrase prefix. */
        ply_input_device_set_buffering (dev, true);
        ply_input_device_watch_for_input (dev, on_sink_key, on_sink_leds, &sink_a);
        tap_key (pfd[1], KEY_P);
        tap_key (pfd[1], KEY_A);
        pump_for (loop, 0.01);
        assert (strcmp (sink_a.received, "pa") == 0);

        /* 2. Renderer A is removed (simpledrm gone); keys typed during the gap
         * (including Shift, Backspace, and Enter) must be buffered and flushed
         * once replacement renderer B attaches without needing another key. */
        ply_input_device_stop_watching_for_input (dev, on_sink_key, on_sink_leds, &sink_a);
        send_ev (pfd[1], KEY_LEFTSHIFT, 1);
        tap_key (pfd[1], KEY_S);
        tap_key (pfd[1], KEY_1);
        send_ev (pfd[1], KEY_LEFTSHIFT, 0);
        tap_key (pfd[1], KEY_X);
        tap_key (pfd[1], KEY_BACKSPACE);
        tap_key (pfd[1], KEY_W);
        tap_key (pfd[1], KEY_ENTER);
        pump_for (loop, 0.01);
        assert (strcmp (sink_a.received, "pa") == 0);
        assert (ply_buffer_get_size (dev->pending_input) == 6);

        ply_input_device_watch_for_input (dev, on_sink_key, on_sink_leds, &sink_b);
        pump_for (loop, 0.02);
        assert (strcmp (sink_b.received, "S!x\177w\n") == 0);
        assert (ply_buffer_get_size (dev->pending_input) == 0);

        /* 3. Strict FIFO ordering when a new key arrives before the 1 ms flush timer. */
        ply_input_device_stop_watching_for_input (dev, on_sink_key, on_sink_leds, &sink_b);
        tap_key (pfd[1], KEY_O);
        tap_key (pfd[1], KEY_K);
        pump_for (loop, 0.01);
        assert (ply_buffer_get_size (dev->pending_input) == 2);

        ply_input_device_watch_for_input (dev, on_sink_key, on_sink_leds, &sink_c);
        tap_key (pfd[1], KEY_1);
        ply_event_loop_process_pending_events (loop);
        pump_for (loop, 0.01);
        assert (strcmp (sink_c.received, "ok1") == 0);
        assert (ply_buffer_get_size (dev->pending_input) == 0);

        /* 4. Deactivation clears buffered input and discards unwatched keys so
         * nothing typed in a desktop/TTY session replays on reactivate. */
        ply_input_device_stop_watching_for_input (dev, on_sink_key, on_sink_leds, &sink_c);
        tap_key (pfd[1], KEY_Q);
        pump_for (loop, 0.01);
        assert (ply_buffer_get_size (dev->pending_input) == 1);

        ply_input_device_set_buffering (dev, false);
        assert (ply_buffer_get_size (dev->pending_input) == 0);
        tap_key (pfd[1], KEY_Z);
        pump_for (loop, 0.01);
        assert (ply_buffer_get_size (dev->pending_input) == 0);

        ply_input_device_set_buffering (dev, true);
        ply_input_device_watch_for_input (dev, on_sink_key, on_sink_leds, &sink_d);
        pump_for (loop, 0.01);
        assert (sink_d.len == 0);
        tap_key (pfd[1], KEY_Y);
        pump_for (loop, 0.01);
        assert (strcmp (sink_d.received, "y") == 0);

        /* 5. Bounded pending buffer cap and clean teardown with pending timer. */
        ply_input_device_stop_watching_for_input (dev, on_sink_key, on_sink_leds, &sink_d);
        for (int i = 0; i < 4500; i++) {
                tap_key (pfd[1], KEY_A);
                if ((i & 63) == 63)
                        pump_for (loop, 0.001);
        }
        pump_for (loop, 0.01);
        assert (ply_buffer_get_size (dev->pending_input) == PLY_INPUT_DEVICE_MAX_PENDING_BYTES);

        ply_input_device_watch_for_input (dev, on_sink_key, on_sink_leds, &sink_d);
        ply_input_device_free (dev);

        xkb_keymap_unref (xkb_map);
        xkb_context_unref (xkb_ctx);
        close (pfd[0]);
        close (pfd[1]);
        puts ("PASS: evdev input preserved in FIFO order across renderer handover and cleared on deactivate");
        return EXIT_SUCCESS;
}
