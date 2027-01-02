# SPDX-License-Identifier: GPL-2.0-or-later
"""Compile the actual enrollment callbacks and action teardown state machine
with a fake storage device and event loop.

No libfprint, D-Bus service or biometric hardware is needed. --aurora also
connects the real driver's ioctl error mapping to the callback.
"""
import argparse
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile


def function(source, name, result):
    match = re.search(r'^' + name + r' \(', source, re.M)
    if match is None:
        raise AssertionError(f'missing {name}')
    opening = source.index('{', match.start())
    depth, end = 1, opening + 1
    while depth:
        depth += (source[end] == '{') - (source[end] == '}')
        end += 1
    return f'static {result}\n' + source[match.start():end]


HARNESS = r'''
#include <assert.h>
#include <errno.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
typedef int gboolean;
typedef int gint;
typedef unsigned int guint;
typedef void *gpointer;
typedef struct { int domain, code; const char *message; } GError;
typedef struct { const char *driver; unsigned features; } FpDevice;
typedef struct { gboolean device_stored; } FpPrint;
typedef struct { int unused; } GAsyncResult;
typedef struct { int unused; } GObject;
typedef struct { int unused; } GDBusConnection;
typedef struct { int completed; } GDBusMethodInvocation;
typedef struct { int unused; } FprintDBusDevice;
typedef struct { int cancelled; } GCancellable;
typedef struct { int fd; } FpiDeviceAurora;
typedef enum {
  ACTION_NONE = 0,
  ACTION_IDENTIFY,
  ACTION_VERIFY,
  ACTION_ENROLL,
  ACTION_OPEN,
  ACTION_CLOSE,
  ACTION_DELETE,
} FprintDeviceAction;
typedef struct {
  const char *sender;
  const char *username;
  gboolean verify_status_reported;
} SessionData;
typedef struct {
  FpDevice *dev;
  SessionData *session;
  int enroll_data;
  FprintDeviceAction current_action;
  GCancellable *current_cancellable;
  GDBusMethodInvocation *current_cancel_invocation;
  int clients;
} FprintDevicePrivate;
typedef struct {
  int refcount;
  FprintDevicePrivate priv;
} FprintDevice;
typedef void (*GAsyncReadyCallback)(FpDevice *, GAsyncResult *, void *);

#define FALSE 0
#define TRUE 1
#define FPRINT_DBUS_DEVICE(x) ((FprintDBusDevice *)(x))
#define G_OBJECT(x) ((GObject *)(x))
#define g_debug(...) ((void)0)
#define g_warning(...) ((void)0)
#define g_critical(...) ((void)0)
#define g_str_equal(a,b) (strcmp((a),(b)) == 0)
#define g_strcmp0(a,b) (((a) == (b)) ? 0 : (!(a) ? -1 : (!(b) ? 1 : strcmp((a),(b)))))
#define g_strerror strerror
#define g_assert assert
#define g_assert_not_reached() assert(0)
#define g_clear_object(p) do { *(p) = NULL; } while (0)
#define g_clear_pointer(p, fn) do { if (*(p)) { fn(*(p)); *(p) = NULL; } } while (0)
#define g_steal_pointer(p) ({ __typeof__(*(p)) _t = *(p); *(p) = NULL; _t; })

static void autoptr_cleanup_GError(GError **p) { (void)p; }
static void autoptr_cleanup_FpPrint(FpPrint **p) { (void)p; }
static void autoptr_cleanup_SessionData(SessionData **p) { (void)p; }
static void autoptr_cleanup_FprintDevice(FprintDevice **p)
{
  if (*p) {
    assert((*p)->refcount > 0);
    (*p)->refcount--;
    *p = NULL;
  }
}
#define g_autoptr(type) __attribute__((cleanup(autoptr_cleanup_##type))) type *

static FprintDevice *g_object_ref(FprintDevice *rdev)
{
  assert(rdev && rdev->refcount > 0);
  rdev->refcount++;
  return rdev;
}

#define FP_DEVICE_ERROR 100
#define FP_DEVICE_RETRY 101
#define G_IO_ERROR 102
#define G_IO_ERROR_CANCELLED 1
enum {
  FP_DEVICE_ERROR_GENERAL, FP_DEVICE_ERROR_NOT_SUPPORTED,
  FP_DEVICE_ERROR_NOT_OPEN, FP_DEVICE_ERROR_REMOVED,
  FP_DEVICE_ERROR_DATA_FULL, FP_DEVICE_ERROR_DATA_NOT_FOUND,
  FP_DEVICE_ERROR_DATA_INVALID, FP_DEVICE_ERROR_PROTO,
  FP_DEVICE_ERROR_TOO_HOT, FP_DEVICE_ERROR_DATA_DUPLICATE
};
enum {
  FP_DEVICE_RETRY_TOO_SHORT, FP_DEVICE_RETRY_CENTER_FINGER,
  FP_DEVICE_RETRY_REMOVE_FINGER, FP_DEVICE_RETRY_TOO_FAST
};
#define FP_DEVICE_FEATURE_STORAGE_LIST 1
#define FP_DEVICE_FEATURE_STORAGE_DELETE 2
#define SIGNAL_ENROLL_STATUS 0
static const int signals[] = {42};
static GError injected_error;
static GError rollback_error = {FP_DEVICE_ERROR, FP_DEVICE_ERROR_PROTO, "rollback failed"};
static GError *finish_error;
static FpPrint successful_print = {TRUE};
static FpPrint *finish_print;
static GCancellable active_cancellable;
static SessionData active_session;
static GDBusMethodInvocation stop_invocation;
static unsigned device_prints, host_prints;
static unsigned list_calls, delete_calls, rollback_start_calls, rollback_finish_calls;
static unsigned retry_calls, saved, emitted, stop_completed_calls, close_calls;
static unsigned seq_counter, rollback_finish_seq, close_seq, main_loop_iters;
static int save_result, rollback_fail, terminal;
static const char *status;

/* Queued async fp_device_delete_print callback (dispatched by main loop) */
static gboolean pending_delete;
static FpDevice *pending_delete_dev;
static GAsyncReadyCallback pending_delete_cb;
static void *pending_delete_user;

static const char *fp_device_get_driver(FpDevice *dev) { return dev->driver; }
static gboolean fp_device_has_feature(FpDevice *dev, unsigned feature)
{ return (dev->features & feature) != 0; }
static gboolean fp_print_get_device_stored(FpPrint *print)
{ return print && print->device_stored; }
static gboolean g_error_matches(GError *e, int domain, int code)
{ return e && e->domain == domain && e->code == code; }
static FprintDevicePrivate *fprint_device_get_instance_private(FprintDevice *rdev)
{ return &rdev->priv; }
static SessionData *session_data_get(FprintDevicePrivate *priv) { return priv->session; }
static void session_data_unref(SessionData *s) { (void)s; }
static void session_data_set_new(FprintDevicePrivate *priv, const char *s, const char *u)
{
  (void)u;
  if (!s) priv->session = NULL;
}
static void g_cancellable_cancel(GCancellable *c) { if (c) c->cancelled = 1; }
static gboolean g_cancellable_is_cancelled(GCancellable *c) { return c && c->cancelled; }
static void fprint_dbus_device_complete_verify_stop(FprintDBusDevice *d, GDBusMethodInvocation *inv)
{ (void)d; if (inv) inv->completed++; stop_completed_calls++; }
static void fprint_dbus_device_complete_enroll_stop(FprintDBusDevice *d, GDBusMethodInvocation *inv)
{ (void)d; if (inv) inv->completed++; stop_completed_calls++; }
static void g_hash_table_remove(int clients, const char *name) { (void)clients; (void)name; }
static guint g_hash_table_size(int clients) { return (guint)clients; }
static void g_object_notify(GObject *obj, const char *prop) { (void)obj; (void)prop; }

static gboolean fp_device_close_sync(FpDevice *dev, void *cancel, GError **error)
{
  (void)dev; (void)cancel; (void)error;
  /* Closing while an async rollback delete is still pending would fail on hardware. */
  assert(!pending_delete);
  close_calls++;
  close_seq = ++seq_counter;
  return TRUE;
}

static gboolean g_main_context_iteration(void *ctx, gboolean may_block)
{
  (void)ctx; (void)may_block;
  main_loop_iters++;
  /* Guard against deadlock: _fprint_device_client_vanished must converge promptly. */
  assert(main_loop_iters <= 8);
  if (pending_delete) {
    FpDevice *dev = pending_delete_dev;
    GAsyncReadyCallback cb = pending_delete_cb;
    void *user = pending_delete_user;
    pending_delete = FALSE;
    pending_delete_dev = NULL;
    pending_delete_cb = NULL;
    pending_delete_user = NULL;
    cb(dev, NULL, user);
    return TRUE;
  }
  return FALSE;
}

static FpPrint *fp_device_enroll_finish(FpDevice *dev, GAsyncResult *res, GError **error)
{ (void)dev; (void)res; *error = finish_error; return finish_print; }

static void fp_device_delete_print(FpDevice *dev, FpPrint *print, void *cancel,
                                   GAsyncReadyCallback callback, void *user)
{
  assert(print == &successful_print);
  /* Rollback must pass NULL cancellable so client cancellation cannot orphan the SEP slot. */
  assert(cancel == NULL);
  assert(!pending_delete);
  rollback_start_calls++;
  pending_delete = TRUE;
  pending_delete_dev = dev;
  pending_delete_cb = callback;
  pending_delete_user = user;
}

static gboolean fp_device_delete_print_finish(FpDevice *dev, GAsyncResult *res, GError **error)
{
  (void)dev; (void)res;
  rollback_finish_calls++;
  rollback_finish_seq = ++seq_counter;
  if (rollback_fail) {
    if (error) *error = &rollback_error;
    return FALSE;
  }
  return TRUE;
}

/* Model the dangerous operation: collect a device print missing from the host.
 * The callback must not even enter it for apple-sep. The control driver does. */
static gboolean try_delete_print(FprintDevice *rdev)
{
  unsigned unknown = device_prints & ~host_prints;
  (void)rdev;
  list_calls++;
  if (!unknown) return FALSE;
  device_prints &= ~(unknown & (0u - unknown));
  delete_calls++;
  return TRUE;
}
static FpPrint *fprint_device_create_enroll_template(FprintDevice *rdev, int finger)
{ (void)rdev; (void)finger; return &successful_print; }
static void enroll_progress_cb(void) {}
static void fp_device_enroll(FpDevice *dev, FpPrint *print, void *cancel,
                            void (*progress)(void), void *data, void *destroy,
                            GAsyncReadyCallback callback, void *user)
{
  (void)dev; (void)print; (void)cancel; (void)progress; (void)data;
  (void)destroy; (void)callback; (void)user;
  retry_calls++;
}
static int print_data_save(FpPrint *print)
{ assert(print == &successful_print); saved++; return save_result; }
static struct { int (*print_data_save)(FpPrint *); } store = {print_data_save};
static void g_signal_emit(FprintDevice *rdev, int signal, int detail,
                          const char *name, gboolean done)
{ (void)rdev; (void)signal; (void)detail; emitted++; status = name; terminal = done; }
@STOPPABLE_COMPLETED@
@STOPPABLE_STOP@
@CLIENT_VANISHED@
@IOCTL@
@RESULT@
@ROLLBACK_CB@
@CALLBACK@
@UTILS@
static void reset(FprintDevice *rdev, int code)
{
  injected_error = (GError){FP_DEVICE_ERROR, code, "injected device error"};
  finish_error = &injected_error;
  finish_print = NULL;
  device_prints = 7; host_prints = 0;
  list_calls = delete_calls = rollback_start_calls = rollback_finish_calls = 0;
  retry_calls = saved = emitted = stop_completed_calls = close_calls = 0;
  seq_counter = rollback_finish_seq = close_seq = main_loop_iters = 0;
  save_result = rollback_fail = terminal = 0; status = NULL;
  pending_delete = FALSE;
  pending_delete_dev = NULL;
  pending_delete_cb = NULL;
  pending_delete_user = NULL;
  active_cancellable.cancelled = 0;
  active_session = (SessionData){":1.42", "alice", FALSE};
  stop_invocation.completed = 0;
  rdev->refcount = 1;
  rdev->priv.session = &active_session;
  rdev->priv.current_action = ACTION_ENROLL;
  rdev->priv.current_cancellable = &active_cancellable;
  rdev->priv.current_cancel_invocation = NULL;
  rdev->priv.clients = 1;
}
int main(void)
{
  FpDevice dev = {"apple-sep", 0};
  FprintDevice rdev = {1, {&dev, &active_session, 0, ACTION_ENROLL, &active_cancellable, NULL, 1}};
  /* All three identities must survive, including every possible mix of prints
   * known to fprintd and unknown (for example enrolled by another OS). */
  for (unsigned features = 0; features < 4; features++) {
    dev.features = features;
    for (unsigned known = 0; known < 8; known++) {
      reset(&rdev, FP_DEVICE_ERROR_DATA_FULL);
      host_prints = known;
      @INJECT_ENOSPC@
      enroll_cb(&dev, NULL, &rdev);
      assert(device_prints == 7 && host_prints == known);
      assert(list_calls == 0 && delete_calls == 0 && rollback_start_calls == 0 && retry_calls == 0);
      assert(saved == 0 && emitted == 1 && terminal);
      assert(rdev.priv.current_cancellable == NULL);
      assert(strcmp(status, "enroll-data-full") == 0);
    }
  }
  /* Positive control: the same DATA_FULL still collects an unknown print and
   * retries for other listing-capable drivers. This detects a vacuous fake. */
  dev.driver = "virtual_device_storage";
  for (unsigned features = 0; features < 4; features++) {
    reset(&rdev, FP_DEVICE_ERROR_DATA_FULL);
    dev.features = features;
    host_prints = 6;
    enroll_cb(&dev, NULL, &rdev);
    if (features & FP_DEVICE_FEATURE_STORAGE_LIST) {
      assert(list_calls == 1 && delete_calls == 1 && retry_calls == 1);
      assert(device_prints == 6 && host_prints == 6);
      assert(emitted == 0 && rdev.priv.current_cancellable != NULL);
    } else {
      assert(list_calls == 0 && delete_calls == 0 && retry_calls == 0);
      assert(device_prints == 7 && terminal && rdev.priv.current_cancellable == NULL);
      assert(strcmp(status, "enroll-data-full") == 0);
    }
  }
  dev.driver = "apple-sep";
  dev.features = FP_DEVICE_FEATURE_STORAGE_LIST | FP_DEVICE_FEATURE_STORAGE_DELETE;
  reset(&rdev, FP_DEVICE_ERROR_GENERAL);
  enroll_cb(&dev, NULL, &rdev);
  assert(strcmp(status, "enroll-unknown-error") == 0 && rdev.priv.current_cancellable == NULL);
  reset(&rdev, FP_DEVICE_ERROR_GENERAL);
  finish_error = NULL; finish_print = &successful_print;
  enroll_cb(&dev, NULL, &rdev);
  assert(strcmp(status, "enroll-completed") == 0 && saved == 1 && terminal && rollback_start_calls == 0);
  assert(rdev.priv.current_cancellable == NULL);

  /* When saving to /var/lib/fprint fails (e.g. ENOSPC), apple-sep must roll back
   * the newly created SEP identity asynchronously instead of orphaning the slot. */
  reset(&rdev, FP_DEVICE_ERROR_GENERAL);
  finish_error = NULL; finish_print = &successful_print; save_result = -ENOSPC;
  enroll_cb(&dev, NULL, &rdev);
  assert(saved == 1 && rollback_start_calls == 1 && rollback_finish_calls == 0);
  assert(emitted == 0 && rdev.priv.current_cancellable != NULL && rdev.refcount == 2);
  assert(g_main_context_iteration(NULL, TRUE));
  assert(rollback_finish_calls == 1 && emitted == 1 && terminal);
  assert(strcmp(status, "enroll-failed") == 0);
  assert(rdev.priv.current_cancellable == NULL && rdev.refcount == 1);
  assert(list_calls == 0 && delete_calls == 0 && retry_calls == 0);
  /* Client then calls EnrollStop to transition back to ACTION_NONE. */
  stoppable_action_stop(&rdev, &stop_invocation);
  assert(stop_invocation.completed == 1 && rdev.priv.current_action == ACTION_NONE);

  /* Regression test: client vanishes (e.g. fprintd-enroll killed by cancellation
   * handler) while the async SEP rollback is in-flight. _fprint_device_client_vanished
   * must converge without deadlocking, complete the rollback before closing the device,
   * and release the extra rdev reference cleanly. */
  reset(&rdev, FP_DEVICE_ERROR_GENERAL);
  finish_error = NULL; finish_print = &successful_print; save_result = -ENOSPC;
  enroll_cb(&dev, NULL, &rdev);
  assert(pending_delete && rdev.priv.current_action == ACTION_ENROLL);
  _fprint_device_client_vanished(NULL, ":1.42", &rdev);
  assert(!pending_delete && rollback_finish_calls == 1 && close_calls == 1);
  assert(rollback_finish_seq < close_seq);
  assert(rdev.priv.current_action == ACTION_NONE && rdev.priv.current_cancellable == NULL);
  assert(rdev.priv.session == NULL && rdev.refcount == 1);
  assert(strcmp(status, "enroll-failed") == 0 && terminal);

  /* Client vanishes AND rollback delete returns an error: still converges cleanly. */
  reset(&rdev, FP_DEVICE_ERROR_GENERAL);
  finish_error = NULL; finish_print = &successful_print; save_result = -ENOSPC; rollback_fail = 1;
  enroll_cb(&dev, NULL, &rdev);
  _fprint_device_client_vanished(NULL, ":1.42", &rdev);
  assert(!pending_delete && rollback_finish_calls == 1 && close_calls == 1);
  assert(rollback_finish_seq < close_seq);
  assert(rdev.priv.current_action == ACTION_NONE && rdev.priv.current_cancellable == NULL);
  assert(rdev.priv.session == NULL && rdev.refcount == 1);
  assert(strcmp(status, "enroll-failed") == 0 && terminal);

  /* Client calls EnrollStop while rollback is in-flight: stop completes once rollback ends. */
  reset(&rdev, FP_DEVICE_ERROR_GENERAL);
  finish_error = NULL; finish_print = &successful_print; save_result = -ENOSPC;
  enroll_cb(&dev, NULL, &rdev);
  stoppable_action_stop(&rdev, &stop_invocation);
  assert(stop_invocation.completed == 0 && rdev.priv.current_action == ACTION_ENROLL);
  assert(g_main_context_iteration(NULL, TRUE));
  assert(rollback_finish_calls == 1 && stop_invocation.completed == 1);
  assert(rdev.priv.current_action == ACTION_NONE && rdev.priv.current_cancellable == NULL);
  assert(rdev.refcount == 1 && strcmp(status, "enroll-failed") == 0);

  /* Client calls EnrollStop and then immediately vanishes while rollback is in-flight. */
  reset(&rdev, FP_DEVICE_ERROR_GENERAL);
  finish_error = NULL; finish_print = &successful_print; save_result = -ENOSPC;
  enroll_cb(&dev, NULL, &rdev);
  stoppable_action_stop(&rdev, &stop_invocation);
  _fprint_device_client_vanished(NULL, ":1.42", &rdev);
  assert(!pending_delete && rollback_finish_calls == 1 && stop_invocation.completed == 1);
  assert(close_calls == 1 && rollback_finish_seq < close_seq);
  assert(rdev.priv.current_action == ACTION_NONE && rdev.priv.current_cancellable == NULL);
  assert(rdev.priv.session == NULL && rdev.refcount == 1);

  /* Cancellable was already cancelled before enroll_cb ran: rollback still executes. */
  reset(&rdev, FP_DEVICE_ERROR_GENERAL);
  active_cancellable.cancelled = 1;
  finish_error = NULL; finish_print = &successful_print; save_result = -ENOSPC;
  enroll_cb(&dev, NULL, &rdev);
  assert(pending_delete && rollback_start_calls == 1);
  assert(g_main_context_iteration(NULL, TRUE));
  assert(rollback_finish_calls == 1 && rdev.priv.current_action == ACTION_NONE);
  assert(rdev.priv.current_cancellable == NULL && rdev.refcount == 1);

  @TEST_UTILS@
  puts("PASS: capacity status, 32 SEP storage cases, other-driver controls, async rollback & client-vanished teardown");
  return 0;
}
'''

IOCTL_STUBS = r'''
static int ioctl(int fd, unsigned long req, void *arg)
{ (void)fd; (void)req; (void)arg; errno = ENOSPC; return -1; }
static void g_set_error_literal(GError **error, int domain, int code, const char *message)
{ injected_error = (GError){domain, code, message}; *error = &injected_error; }
static void g_set_error(GError **error, int domain, int code, const char *format, ...)
{ g_set_error_literal(error, domain, code, format); }
'''

UTILS_STUBS = r'''
typedef enum { ENROLL_INCOMPLETE, ENROLL_COMPLETED, ENROLL_FAILED } FprintEnrollStatus;
static char output[512];
static void g_print(const char *format, ...)
{
  va_list args;
  va_start(args, format);
  vsnprintf(output + strlen(output), sizeof output - strlen(output), format, args);
  va_end(args);
}
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('device', type=Path)
    parser.add_argument('--aurora', type=Path)
    parser.add_argument('--enroll-utils', type=Path)
    args = parser.parse_args()
    source = args.device.read_text()
    code = HARNESS.replace('@STOPPABLE_COMPLETED@', function(source, 'stoppable_action_completed', 'void'))
    code = code.replace('@STOPPABLE_STOP@', function(source, 'stoppable_action_stop', 'void'))
    code = code.replace('@CLIENT_VANISHED@', function(source, '_fprint_device_client_vanished', 'void'))
    code = code.replace('@RESULT@', function(source, 'enroll_result_to_name', 'const char *'))
    code = code.replace('@ROLLBACK_CB@', function(source, 'enroll_rollback_delete_cb', 'void'))
    code = code.replace('@CALLBACK@', function(source, 'enroll_cb', 'void'))
    ioctl, inject, utils, test_utils = '', '', '', ''
    if args.aurora:
        ioctl = IOCTL_STUBS + function(args.aurora.read_text(), 'aurora_ioctl', 'gboolean')
        inject = '''FpiDeviceAurora sensor = {5};
      GError *error = NULL;
      assert(!aurora_ioctl(&sensor, 0, NULL, &error));
      assert(error->code == FP_DEVICE_ERROR_DATA_FULL);
      assert(strstr(error->message, "remove an enrolled fingerprint") != NULL);
      finish_error = error;'''
    if args.enroll_utils:
        utils = UTILS_STUBS + function(args.enroll_utils.read_text(), 'enroll_result', 'void')
        test_utils = '''FprintEnrollStatus state = ENROLL_INCOMPLETE;
  enroll_result(NULL, "enroll-data-full", TRUE, &state);
  assert(state == ENROLL_FAILED);
  assert(strstr(output, "Enroll result: enroll-data-full\\n"));
  assert(strstr(output, "Remove an enrolled fingerprint before trying again."));'''
    code = (code.replace('@IOCTL@', ioctl).replace('@INJECT_ENOSPC@', inject)
            .replace('@UTILS@', utils).replace('@TEST_UTILS@', test_utils))
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        (path / 'test.c').write_text(code)
        subprocess.run(shlex.split(os.environ.get('CC', 'cc')) +
                       ['-std=c11', '-Wall', '-Werror', 'test.c', '-o', 'test'],
                       cwd=path, check=True)
        subprocess.run([str(path / 'test')], check=True)


if __name__ == '__main__':
    main()
