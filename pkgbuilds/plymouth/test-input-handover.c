/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Regression test: evdev keystrokes arriving while no renderer is attached
 * (e.g. during simpledrm -> apple-drm handover while keyboards are activated)
 * must be queued in strict global FIFO order across all devices with per-read
 * boundaries preserved (so separate ESC / '[' / 'a' reads do not merge into a
 * CSI sequence, and Enter on a second keyboard cannot overtake earlier keys),
 * compose sequences must not embed a NUL terminator, pending bytes must be
 * capped, and deactivation/free must wipe and clear queued input immediately. */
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

#define MOCK_EVDEV_PATH_0 "/dev/input/mock-handover-kbd0"
#define MOCK_EVDEV_PATH_1 "/dev/input/mock-handover-kbd1"

static int mock_read_fd[2] = { -1, -1 };

struct mock_evdev
{
        int fd;
};

static int
mock_open (const char *path, int flags, ...)
{
        int slot = -1;

        if (strcmp (path, MOCK_EVDEV_PATH_0) == 0)
                slot = 0;
        else if (strcmp (path, MOCK_EVDEV_PATH_1) == 0)
                slot = 1;

        if (slot >= 0) {
                int dup_fd = fcntl (mock_read_fd[slot], F_DUPFD_CLOEXEC, 0);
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
        char   chunks[32][32];
        size_t chunk_count;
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

        if (sink->chunk_count < 32 && n < sizeof(sink->chunks[0])) {
                memcpy (sink->chunks[sink->chunk_count], text, n + 1);
                sink->chunk_count++;
        }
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
        int pfd0[2], pfd1[2];
        struct xkb_context *xkb_ctx;
        struct xkb_keymap *xkb_map;
        struct xkb_rule_names names = { .layout = "us" };
        ply_event_loop_t *loop = ply_event_loop_get_default ();
        ply_input_device_t *dev;
        sink_t sink_a = { 0 };
        sink_t sink_b = { 0 };
        sink_t sink_c = { 0 };
        sink_t sink_d = { 0 };
        sink_t sink_esc = { 0 };

        assert (pipe2 (pfd0, O_NONBLOCK | O_CLOEXEC) == 0);
        assert (pipe2 (pfd1, O_NONBLOCK | O_CLOEXEC) == 0);
        mock_read_fd[0] = pfd0[0];
        mock_read_fd[1] = pfd1[0];

        xkb_ctx = xkb_context_new (XKB_CONTEXT_NO_FLAGS);
        assert (xkb_ctx != NULL);
        xkb_map = xkb_keymap_new_from_names (xkb_ctx, &names, XKB_MAP_COMPILE_NO_FLAGS);
        assert (xkb_map != NULL);

        dev = ply_input_device_open (xkb_ctx, xkb_map, MOCK_EVDEV_PATH_0, XKB_KEY_NoSymbol);
        assert (dev != NULL);

        /* 1. Active renderer A receives initial passphrase prefix. */
        ply_input_device_set_buffering (dev, true);
        ply_input_device_watch_for_input (dev, on_sink_key, on_sink_leds, &sink_a);
        tap_key (pfd0[1], KEY_P);
        tap_key (pfd0[1], KEY_A);
        pump_for (loop, 0.01);
        assert (strcmp (sink_a.received, "pa") == 0);

        /* 2. Renderer A is removed (simpledrm gone); keys typed during the gap
         * (including Shift, Backspace, and Enter) must be buffered and flushed
         * once replacement renderer B attaches without needing another key. */
        ply_input_device_stop_watching_for_input (dev, on_sink_key, on_sink_leds, &sink_a);
        send_ev (pfd0[1], KEY_LEFTSHIFT, 1);
        tap_key (pfd0[1], KEY_S);
        tap_key (pfd0[1], KEY_1);
        send_ev (pfd0[1], KEY_LEFTSHIFT, 0);
        tap_key (pfd0[1], KEY_X);
        tap_key (pfd0[1], KEY_BACKSPACE);
        tap_key (pfd0[1], KEY_W);
        tap_key (pfd0[1], KEY_ENTER);
        pump_for (loop, 0.01);
        assert (strcmp (sink_a.received, "pa") == 0);
        assert (pending_input_queue.total_bytes == 6);

        ply_input_device_watch_for_input (dev, on_sink_key, on_sink_leds, &sink_b);
        pump_for (loop, 0.02);
        assert (strcmp (sink_b.received, "S!x\177w\n") == 0);
        assert (pending_input_queue.total_bytes == 0);
        assert (pending_input_queue.chunks == NULL);

        /* 3. Strict FIFO ordering when a new key arrives before the 1 ms flush timer. */
        ply_input_device_stop_watching_for_input (dev, on_sink_key, on_sink_leds, &sink_b);
        tap_key (pfd0[1], KEY_O);
        tap_key (pfd0[1], KEY_K);
        pump_for (loop, 0.01);
        assert (pending_input_queue.total_bytes == 2);

        ply_input_device_watch_for_input (dev, on_sink_key, on_sink_leds, &sink_c);
        tap_key (pfd0[1], KEY_1);
        ply_event_loop_process_pending_events (loop);
        pump_for (loop, 0.01);
        assert (strcmp (sink_c.received, "ok1") == 0);
        assert (pending_input_queue.total_bytes == 0);

        /* 4. Deactivation clears buffered input and discards unwatched keys so
         * nothing typed in a desktop/TTY session replays on reactivate. */
        ply_input_device_stop_watching_for_input (dev, on_sink_key, on_sink_leds, &sink_c);
        tap_key (pfd0[1], KEY_Q);
        pump_for (loop, 0.01);
        assert (pending_input_queue.total_bytes == 1);

        ply_input_device_set_buffering (dev, false);
        assert (pending_input_queue.total_bytes == 0);
        tap_key (pfd0[1], KEY_Z);
        pump_for (loop, 0.01);
        assert (pending_input_queue.total_bytes == 0);

        ply_input_device_set_buffering (dev, true);
        ply_input_device_watch_for_input (dev, on_sink_key, on_sink_leds, &sink_d);
        pump_for (loop, 0.01);
        assert (sink_d.len == 0);
        tap_key (pfd0[1], KEY_Y);
        pump_for (loop, 0.01);
        assert (strcmp (sink_d.received, "y") == 0);

        /* 5. Separate ESC, '[', and 'a' evdev reads during handover must replay
         * as three discrete trigger deliveries so ply-keyboard.c handles ESC
         * separately instead of swallowing ESC [ a as a CSI escape sequence. */
        ply_input_device_stop_watching_for_input (dev, on_sink_key, on_sink_leds, &sink_d);
        tap_key (pfd0[1], KEY_ESC);
        pump_for (loop, 0.005);
        tap_key (pfd0[1], KEY_LEFTBRACE);
        pump_for (loop, 0.005);
        tap_key (pfd0[1], KEY_A);
        pump_for (loop, 0.005);
        assert (pending_input_queue.total_bytes == 3);

        ply_input_device_watch_for_input (dev, on_sink_key, on_sink_leds, &sink_esc);
        pump_for (loop, 0.02);
        assert (sink_esc.chunk_count == 3);
        assert (strcmp (sink_esc.chunks[0], "\033") == 0);
        assert (strcmp (sink_esc.chunks[1], "[") == 0);
        assert (strcmp (sink_esc.chunks[2], "a") == 0);
        assert (pending_input_queue.total_bytes == 0);

        /* 6. Bounded pending buffer cap and clean teardown with pending timer. */
        ply_input_device_stop_watching_for_input (dev, on_sink_key, on_sink_leds, &sink_esc);
        for (int i = 0; i < 4500; i++) {
                tap_key (pfd0[1], KEY_A);
                if ((i & 63) == 63)
                        pump_for (loop, 0.001);
        }
        pump_for (loop, 0.01);
        assert (pending_input_queue.total_bytes == PLY_INPUT_DEVICE_MAX_PENDING_BYTES);

        ply_input_device_watch_for_input (dev, on_sink_key, on_sink_leds, &sink_d);
        ply_input_device_free (dev);
        assert (pending_input_queue.total_bytes == 0);
        assert (pending_input_queue.chunks == NULL);

        /* 7. US-International dead-key compose must not embed a NUL terminator
         * either within one read (dead_acute + 'e' + 'a') or across separate
         * reads (dead_acute + 'e', then 'a'). */
        {
                struct xkb_rule_names intl_names = { .layout = "us", .variant = "intl" };
                struct xkb_keymap *intl_map = xkb_keymap_new_from_names (xkb_ctx,
                                                                         &intl_names,
                                                                         XKB_MAP_COMPILE_NO_FLAGS);
                static const char compose_rules[] = "<dead_acute> <e> : \"\xc3\xa9\" eacute\n";
                ply_input_device_t *intl_dev;
                sink_t sink_intl_same = { 0 };
                sink_t sink_intl_split = { 0 };

                assert (intl_map != NULL);
                intl_dev = ply_input_device_open (xkb_ctx, intl_map, MOCK_EVDEV_PATH_0, XKB_KEY_NoSymbol);
                assert (intl_dev != NULL);

                if (intl_dev->compose_state == NULL) {
                        intl_dev->compose_table = xkb_compose_table_new_from_buffer (
                                xkb_ctx,
                                compose_rules,
                                sizeof(compose_rules) - 1,
                                "C",
                                XKB_COMPOSE_FORMAT_TEXT_V1,
                                XKB_COMPOSE_COMPILE_NO_FLAGS);
                        assert (intl_dev->compose_table != NULL);
                        intl_dev->compose_state = xkb_compose_state_new (
                                intl_dev->compose_table,
                                XKB_COMPOSE_STATE_NO_FLAGS);
                }
                assert (intl_dev->compose_state != NULL);

                ply_input_device_set_buffering (intl_dev, true);
                /* 7a. Same evdev read: dead_acute + 'e' + 'a' -> "éa" (3 bytes, no NUL). */
                tap_key (pfd0[1], KEY_APOSTROPHE);
                tap_key (pfd0[1], KEY_E);
                tap_key (pfd0[1], KEY_A);
                pump_for (loop, 0.01);
                assert (pending_input_queue.total_bytes == 3);

                ply_input_device_watch_for_input (intl_dev, on_sink_key, on_sink_leds, &sink_intl_same);
                pump_for (loop, 0.02);
                assert (sink_intl_same.len == 3);
                assert (memcmp (sink_intl_same.received, "\xc3\xa9" "a", 3) == 0);
                assert (pending_input_queue.total_bytes == 0);

                /* 7b. Separate evdev reads: dead_acute + 'e', then 'a'. */
                ply_input_device_stop_watching_for_input (intl_dev, on_sink_key, on_sink_leds, &sink_intl_same);
                tap_key (pfd0[1], KEY_APOSTROPHE);
                tap_key (pfd0[1], KEY_E);
                pump_for (loop, 0.01);
                assert (pending_input_queue.total_bytes == 2);
                tap_key (pfd0[1], KEY_A);
                pump_for (loop, 0.01);
                assert (pending_input_queue.total_bytes == 3);

                ply_input_device_watch_for_input (intl_dev, on_sink_key, on_sink_leds, &sink_intl_split);
                pump_for (loop, 0.02);
                assert (sink_intl_split.len == 3);
                assert (memcmp (sink_intl_split.received, "\xc3\xa9" "a", 3) == 0);
                assert (pending_input_queue.total_bytes == 0);

                ply_input_device_free (intl_dev);
                xkb_keymap_unref (intl_map);
        }

        /* 8. Multi-device global arrival order: typing passphrase on dev0 then
         * pressing Enter on dev1 (e.g. USB keypad) must replay in arrival order
         * ("ok\n") even when add_input_devices_to_renderer() attaches dev1 before
         * dev0 in hash-table order; disconnecting dev0 must not strand dev1. */
        {
                ply_input_device_t *dev0 = ply_input_device_open (xkb_ctx, xkb_map, MOCK_EVDEV_PATH_0, XKB_KEY_NoSymbol);
                ply_input_device_t *dev1 = ply_input_device_open (xkb_ctx, xkb_map, MOCK_EVDEV_PATH_1, XKB_KEY_NoSymbol);
                sink_t sink_multi = { 0 };
                sink_t sink_after_disc = { 0 };

                assert (dev0 != NULL && dev1 != NULL);
                ply_input_device_set_buffering (dev0, true);
                ply_input_device_set_buffering (dev1, true);

                tap_key (pfd0[1], KEY_O);
                tap_key (pfd0[1], KEY_K);
                pump_for (loop, 0.005);
                tap_key (pfd1[1], KEY_ENTER);
                pump_for (loop, 0.005);
                assert (pending_input_queue.total_bytes == 3);

                /* Attach dev1 FIRST (reverse order): Enter must NOT jump ahead of dev0. */
                ply_input_device_watch_for_input (dev1, on_sink_key, on_sink_leds, &sink_multi);
                pump_for (loop, 0.01);
                assert (sink_multi.len == 0);

                /* Attach dev0 SECOND: drains strictly as "ok", then "\n". */
                ply_input_device_watch_for_input (dev0, on_sink_key, on_sink_leds, &sink_multi);
                pump_for (loop, 0.02);
                assert (strcmp (sink_multi.received, "ok\n") == 0);
                assert (sink_multi.chunk_count == 2);
                assert (strcmp (sink_multi.chunks[0], "ok") == 0);
                assert (strcmp (sink_multi.chunks[1], "\n") == 0);
                assert (pending_input_queue.total_bytes == 0);

                /* Disconnecting unwatched dev0 unblocks dev1 queued behind it. */
                ply_input_device_stop_watching_for_input (dev0, on_sink_key, on_sink_leds, &sink_multi);
                ply_input_device_stop_watching_for_input (dev1, on_sink_key, on_sink_leds, &sink_multi);
                tap_key (pfd0[1], KEY_X);
                pump_for (loop, 0.005);
                tap_key (pfd1[1], KEY_Z);
                pump_for (loop, 0.005);
                ply_input_device_watch_for_input (dev1, on_sink_key, on_sink_leds, &sink_after_disc);
                pump_for (loop, 0.01);
                assert (sink_after_disc.len == 0);

                ply_input_device_free (dev0);
                pump_for (loop, 0.02);
                assert (strcmp (sink_after_disc.received, "z") == 0);
                assert (pending_input_queue.total_bytes == 0);
                assert (pending_input_queue.chunks == NULL);

                ply_input_device_free (dev1);
        }

        xkb_keymap_unref (xkb_map);
        xkb_context_unref (xkb_ctx);
        close (pfd0[0]);
        close (pfd0[1]);
        close (pfd1[0]);
        close (pfd1[1]);
        puts ("PASS: evdev input preserved in FIFO order across renderer handover, read boundaries, compose sequences, and multiple devices");
        return EXIT_SUCCESS;
}
