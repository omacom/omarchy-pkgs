/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Regression test: without evdev, drm and frame-buffer renderer terminal
 * input sources must watch and read from the nonblocking input fd so draining
 * the PTY between ply_fd_has_data() and read() never stalls plymouthd. */
#include "config.h"
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include "ply-buffer.h"
#include "ply-event-loop.h"
#include "ply-list.h"
#include "ply-terminal.h"
#include "ply-utils.h"

static int g_drain_fd = -1;
static bool g_drain_next_read = false;
static bool g_hit_eagain = false;
static int g_last_watched_fd = -1;
static int g_last_read_fd = -1;

static ply_fd_watch_t *
test_watch_fd (ply_event_loop_t         *loop,
               int                       fd,
               ply_event_loop_fd_status_t status,
               ply_event_handler_t       status_met_handler,
               ply_event_handler_t       disconnected_handler,
               void                     *user_data)
{
        g_last_watched_fd = fd;
        return ply_event_loop_watch_fd (loop, fd, status,
                                        status_met_handler,
                                        disconnected_handler,
                                        user_data);
}

static void
test_append_from_fd (ply_buffer_t *buffer,
                     int           fd)
{
        char bytes[64];
        ssize_t n;

        g_last_read_fd = fd;
        assert (ply_fd_has_data (fd));

        if (g_drain_next_read) {
                char drained = 0;

                g_drain_next_read = false;
                /* Reproduce the race: another reader consumes the byte after
                 * readiness was reported and before read() runs. On a blocking
                 * descriptor, the read() below hangs until alarm() kills us.
                 */
                assert (read (g_drain_fd, &drained, 1) == 1 && drained == 'x');
                n = read (fd, bytes, sizeof (bytes));
                assert (n == -1 && errno == EAGAIN);
                g_hit_eagain = true;
                return;
        }

        n = read (fd, bytes, sizeof (bytes));
        if (n > 0)
                ply_buffer_append_bytes (buffer, bytes, (size_t) n);
}

#define ply_event_loop_watch_fd test_watch_fd
#define ply_buffer_append_from_fd test_append_from_fd

#include RENDERER_PLUGIN_SOURCE

#undef ply_buffer_append_from_fd
#undef ply_event_loop_watch_fd

typedef struct {
        bool received;
        bool timed_out;
        char ch;
} key_ctx_t;

static void
on_key (void                        *user_data,
        ply_buffer_t                *key_buffer,
        ply_renderer_input_source_t *input_source)
{
        key_ctx_t *ctx = user_data;
        size_t size = ply_buffer_get_size (key_buffer);
        const char *bytes = ply_buffer_get_bytes (key_buffer);

        (void) input_source;
        if (size > 0) {
                ctx->received = true;
                ctx->ch = bytes[size - 1];
                ply_buffer_clear (key_buffer);
        }
}

static void
on_timeout (void             *user_data,
            ply_event_loop_t *loop)
{
        key_ctx_t *ctx = user_data;

        (void) loop;
        ctx->timed_out = true;
}

int
main (void)
{
        ply_event_loop_t *loop;
        ply_terminal_t *terminal;
        ply_renderer_backend_t backend = { 0 };
        key_ctx_t ctx = { 0 };
        struct pollfd pfd;
        int master_fd, input_fd, output_fd;

        alarm (5);

        loop = ply_event_loop_get_default ();
        master_fd = posix_openpt (O_RDWR | O_NOCTTY | O_CLOEXEC);
        assert (master_fd >= 0);
        assert (grantpt (master_fd) == 0);
        assert (unlockpt (master_fd) == 0);

        terminal = ply_terminal_new (ptsname (master_fd), NULL);
        assert (ply_terminal_open (terminal));
        input_fd = ply_terminal_get_input_fd (terminal);
        output_fd = ply_terminal_get_fd (terminal);
        assert (input_fd >= 0 && output_fd >= 0 && input_fd != output_fd);
        assert ((fcntl (input_fd, F_GETFL) & O_NONBLOCK) != 0);
        assert ((fcntl (output_fd, F_GETFL) & O_NONBLOCK) == 0);

        backend.loop = loop;
        backend.terminal = terminal;
        backend.input_source.backend = &backend;
        backend.input_source.input_devices = ply_list_new ();
        backend.input_source.key_buffer = ply_buffer_new ();

        assert (open_input_source (&backend, &backend.input_source));
        assert (g_last_watched_fd == input_fd);
        set_handler_for_input_source (&backend, &backend.input_source, on_key, &ctx);

        /* 1. Race test: byte arrives, readiness fires, another reader drains it
         * before read() inside on_terminal_key_event(). Must return EAGAIN
         * instead of hanging on the blocking output fd. */
        g_drain_fd = output_fd;
        g_drain_next_read = true;
        g_hit_eagain = false;
        assert (write (master_fd, "x", 1) == 1);
        pfd = (struct pollfd) { .fd = input_fd, .events = POLLIN };
        assert (poll (&pfd, 1, 1000) == 1 && (pfd.revents & POLLIN));
        on_terminal_key_event (&backend.input_source);
        assert (g_last_read_fd == input_fd);
        assert (g_hit_eagain);
        assert (!ctx.received);

        /* 2. Normal delivery through the real event-loop watch works end-to-end. */
        assert (write (master_fd, "q", 1) == 1);
        ply_event_loop_watch_for_timeout (loop, 1.0, on_timeout, &ctx);
        while (!ctx.received && !ctx.timed_out)
                ply_event_loop_process_pending_events (loop);
        ply_event_loop_stop_watching_for_timeout (loop, on_timeout, &ctx);
        assert (ctx.received && !ctx.timed_out && ctx.ch == 'q');

        close_input_source (&backend, &backend.input_source);
        ply_buffer_free (backend.input_source.key_buffer);
        ply_list_free (backend.input_source.input_devices);
        ply_terminal_free (terminal);
        close (master_fd);

        printf ("PASS: %s terminal input uses nonblocking fd without stalling\n",
                RENDERER_PLUGIN_SOURCE);
        return 0;
}
