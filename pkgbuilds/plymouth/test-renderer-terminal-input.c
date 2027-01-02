/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Regression test: without evdev, drm and frame-buffer renderer terminal
 * input sources must use ply_terminal's nonblocking input fd so draining the
 * PTY between ply_fd_has_data() and read() never stalls plymouthd, and
 * terminal input recovers cleanly after a hangup and delayed reopen without
 * leaving a dangling fd watch pointer on close_input_source(). */
#include "config.h"
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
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
static int g_last_read_fd = -1;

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

#define ply_buffer_append_from_fd test_append_from_fd

#include RENDERER_PLUGIN_SOURCE

#undef ply_buffer_append_from_fd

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

static int
open_pty_master (char *slave_out, size_t slave_len)
{
        int fd;
        const char *name;

        fd = posix_openpt (O_RDWR | O_NOCTTY | O_CLOEXEC);
        assert (fd >= 0);
        assert (grantpt (fd) == 0);
        assert (unlockpt (fd) == 0);
        name = ptsname (fd);
        assert (name != NULL && strlen (name) < slave_len);
        strcpy (slave_out, name);
        return fd;
}

static void
retarget_symlink (const char *link_path, const char *target)
{
        char tmp_link[PATH_MAX];
        int n = snprintf (tmp_link, sizeof (tmp_link), "%s.new", link_path);

        assert (n > 0 && (size_t) n < sizeof (tmp_link));
        unlink (tmp_link);
        assert (symlink (target, tmp_link) == 0);
        assert (rename (tmp_link, link_path) == 0);
}

int
main (void)
{
        ply_event_loop_t *loop;
        ply_terminal_t *terminal;
        ply_renderer_backend_t backend = { 0 };
        key_ctx_t ctx = { 0 };
        struct pollfd pfd;
        char dir_tmpl[] = "/tmp/ply-renderer-tty-XXXXXX";
        char *tmp_dir;
        char link_path[PATH_MAX];
        char dev_link_path[PATH_MAX];
        char slave1[128], slave2[128];
        int master1, master2, input_fd, output_fd;
        int n;

        alarm (10);

        tmp_dir = mkdtemp (dir_tmpl);
        assert (tmp_dir != NULL);
        n = snprintf (link_path, sizeof (link_path), "%s/tty", tmp_dir);
        assert (n > 0 && (size_t) n < sizeof (link_path));
        /* Prefix with /dev/.. so ply_terminal_new() preserves the path verbatim. */
        n = snprintf (dev_link_path, sizeof (dev_link_path), "/dev/..%s", link_path);
        assert (n > 0 && (size_t) n < sizeof (dev_link_path));

        master1 = open_pty_master (slave1, sizeof (slave1));
        assert (symlink (slave1, link_path) == 0);

        loop = ply_event_loop_get_default ();
        terminal = ply_terminal_new (dev_link_path, NULL);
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
        assert (backend.input_source.is_watching_terminal_input);
        set_handler_for_input_source (&backend, &backend.input_source, on_key, &ctx);

        /* 1. Race test: byte arrives, readiness fires, another reader drains it
         * before read() inside on_terminal_key_event(). Must return EAGAIN
         * instead of hanging on the blocking output fd. */
        g_drain_fd = output_fd;
        g_drain_next_read = true;
        g_hit_eagain = false;
        assert (write (master1, "x", 1) == 1);
        pfd = (struct pollfd) { .fd = input_fd, .events = POLLIN };
        assert (poll (&pfd, 1, 1000) == 1 && (pfd.revents & POLLIN));
        on_terminal_key_event (&backend.input_source, terminal);
        assert (g_last_read_fd == input_fd);
        assert (g_hit_eagain);
        assert (!ctx.received);

        /* 2. Normal delivery through ply_terminal's event-loop watch works end-to-end. */
        assert (write (master1, "q", 1) == 1);
        ply_event_loop_watch_for_timeout (loop, 1.0, on_timeout, &ctx);
        while (!ctx.received && !ctx.timed_out)
                ply_event_loop_process_pending_events (loop);
        ply_event_loop_stop_watching_for_timeout (loop, on_timeout, &ctx);
        assert (ctx.received && !ctx.timed_out && ctx.ch == 'q');

        /* 3. Terminal hangup + delayed reopen: point the symlink at master2
         * before closing master1 so the delayed reopen cannot race ENOENT
         * under load, while the open FDs still refer to master1. Closing
         * master1 triggers real EPOLLHUP, on_tty_disconnected() sets
         * input_fd = -1 and schedules a delayed reopen, and renderer input
         * must automatically resume once ply_terminal_reopen_device() runs. */
        master2 = open_pty_master (slave2, sizeof (slave2));
        retarget_symlink (link_path, slave2);
        close (master1);
        master1 = -1;

        ctx = (key_ctx_t) { 0 };
        ply_event_loop_watch_for_timeout (loop, 1.0, on_timeout, &ctx);
        while (ply_terminal_get_input_fd (terminal) >= 0 && !ctx.timed_out)
                ply_event_loop_process_pending_events (loop);
        ply_event_loop_stop_watching_for_timeout (loop, on_timeout, &ctx);
        assert (!ctx.timed_out);
        assert (ply_terminal_get_input_fd (terminal) == -1);
        assert (ply_terminal_get_fd (terminal) == -1);

        ctx = (key_ctx_t) { 0 };
        ply_event_loop_watch_for_timeout (loop, 2.0, on_timeout, &ctx);
        while (ply_terminal_get_input_fd (terminal) < 0 && !ctx.timed_out)
                ply_event_loop_process_pending_events (loop);
        ply_event_loop_stop_watching_for_timeout (loop, on_timeout, &ctx);
        assert (!ctx.timed_out);
        input_fd = ply_terminal_get_input_fd (terminal);
        output_fd = ply_terminal_get_fd (terminal);
        assert (input_fd >= 0 && output_fd >= 0 && input_fd != output_fd);
        assert ((fcntl (input_fd, F_GETFL) & O_NONBLOCK) != 0);
        assert ((fcntl (output_fd, F_GETFL) & O_NONBLOCK) == 0);

        ctx = (key_ctx_t) { 0 };
        assert (write (master2, "r", 1) == 1);
        ply_event_loop_watch_for_timeout (loop, 1.0, on_timeout, &ctx);
        while (!ctx.received && !ctx.timed_out)
                ply_event_loop_process_pending_events (loop);
        ply_event_loop_stop_watching_for_timeout (loop, on_timeout, &ctx);
        assert (ctx.received && !ctx.timed_out && ctx.ch == 'r');

        /* 4. Teardown while disconnected (reopen timer pending, input_fd == -1):
         * close_input_source() must stop watching cleanly with no dangling
         * fd watch pointer or UAF. */
        close (master2);
        master2 = -1;
        ctx = (key_ctx_t) { 0 };
        ply_event_loop_watch_for_timeout (loop, 1.0, on_timeout, &ctx);
        while (ply_terminal_get_input_fd (terminal) >= 0 && !ctx.timed_out)
                ply_event_loop_process_pending_events (loop);
        ply_event_loop_stop_watching_for_timeout (loop, on_timeout, &ctx);
        assert (!ctx.timed_out);
        assert (ply_terminal_get_input_fd (terminal) == -1);

        close_input_source (&backend, &backend.input_source);
        assert (!backend.input_source.is_watching_terminal_input);
        ply_buffer_free (backend.input_source.key_buffer);
        ply_list_free (backend.input_source.input_devices);
        ply_terminal_free (terminal);

        unlink (link_path);
        rmdir (tmp_dir);

        printf ("PASS: %s terminal input uses nonblocking fd and survives hangup/reopen\n",
                RENDERER_PLUGIN_SOURCE);
        return 0;
}
