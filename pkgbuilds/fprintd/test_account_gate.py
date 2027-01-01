# SPDX-License-Identifier: GPL-2.0-or-later
"""Compile fprintd's actual Aurora account gate, enroll_identify_cb, and
delete_enrolled_fingers against mock libfprint and store stubs.
"""

import re
import subprocess
import sys
import tempfile
from pathlib import Path


def function(source, name, ret_type):
    match = re.search(r"^" + name + r" \(", source, re.M)
    if match is None:
        raise AssertionError(f"missing {name}")
    opening = source.index("{", match.start())
    depth, end = 1, opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return f"static {ret_type}\n" + source[match.start():end]


HARNESS = r'''
#include <assert.h>
#include <pwd.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>

typedef int gboolean;
typedef unsigned int guint;
typedef void *gpointer;
typedef struct { int domain; int code; char *message; } GError;
typedef struct { const char *driver; unsigned features; } FpDevice;
typedef enum {
  FP_FINGER_UNKNOWN = 0,
  FP_FINGER_LEFT_THUMB = 1,
  FP_FINGER_LEFT_INDEX = 2,
  FP_FINGER_RIGHT_INDEX = 7,
  FP_FINGER_FIRST = 1,
  FP_FINGER_LAST = 10,
} FpFinger;
typedef struct { FpFinger finger; gboolean device_stored; } FpPrint;
typedef struct { int unused; } GAsyncResult;
typedef struct _GSList { void *data; struct _GSList *next; } GSList;
typedef struct { int dummy; } GPtrArray;
typedef struct {
  FpDevice *dev;
  void *current_cancellable;
} FprintDevicePrivate;
typedef struct { FprintDevicePrivate priv; } FprintDevice;

#define FALSE 0
#define TRUE 1
#define GUINT_TO_POINTER(u) ((gpointer)(uintptr_t)(u))
#define GPOINTER_TO_UINT(p) ((guint)(uintptr_t)(p))
#define g_autoptr(type) type *
#define g_debug(...) ((void)0)
#define g_warning(...) ((void)0)
#define g_critical(...) ((void)0)
#define g_strcmp0(a,b) strcmp((a),(b))
#define g_clear_object(p) do { *(p) = NULL; } while (0)
#define g_clear_error(e) do { *(e) = NULL; } while (0)
#define g_steal_pointer(p) ({ __typeof__(*(p)) _t = *(p); *(p) = NULL; _t; })

enum {
  FP_DEVICE_ERROR = 100,
  FP_DEVICE_RETRY = 101,
  G_IO_ERROR = 102,
  FPRINT_ERROR = 103,
};
enum { G_IO_ERROR_CANCELLED = 1 };
enum {
  FP_DEVICE_ERROR_GENERAL = 0,
  FP_DEVICE_ERROR_REMOVED = 3,
  FP_DEVICE_ERROR_DATA_NOT_FOUND = 5,
  FP_DEVICE_ERROR_PROTO = 7,
};
enum {
  FPRINT_ERROR_NO_ENROLLED_PRINTS = 1,
  FPRINT_ERROR_PRINTS_NOT_DELETED = 2,
  FPRINT_ERROR_PRINTS_NOT_DELETED_FROM_DEVICE = 3,
};
#define FP_DEVICE_FEATURE_STORAGE 1u
#define SIGNAL_ENROLL_STATUS 0
static const int signals[] = { 42 };

static GError err_slots[8];
static int err_slot_idx;
static void g_set_error(GError **err, int domain, int code, const char *fmt, ...)
{
  (void)fmt;
  if (!err) return;
  GError *e = &err_slots[err_slot_idx++ & 7];
  e->domain = domain;
  e->code = code;
  e->message = (char *)"mock-error";
  *err = e;
}
static void g_set_error_literal(GError **err, int domain, int code, const char *msg)
{
  if (!err) return;
  GError *e = &err_slots[err_slot_idx++ & 7];
  e->domain = domain;
  e->code = code;
  e->message = (char *)msg;
  *err = e;
}
static void g_propagate_error(GError **dest, GError *src)
{
  if (dest) *dest = src;
}
static gboolean g_error_matches(GError *e, int domain, int code)
{
  return e && e->domain == domain && e->code == code;
}

static const char *fp_device_get_driver(FpDevice *dev) { return dev->driver; }
static gboolean fp_device_has_feature(FpDevice *dev, unsigned f) { return (dev->features & f) != 0; }
static FpFinger fp_print_get_finger(FpPrint *p) { return p->finger; }
static gboolean fp_print_get_device_stored(FpPrint *p) { return p->device_stored; }
static const char *fp_finger_to_name(FpFinger f)
{
  if (f == FP_FINGER_RIGHT_INDEX) return "right-index-finger";
  if (f == FP_FINGER_LEFT_THUMB) return "left-thumb";
  return "finger";
}
static FprintDevicePrivate *fprint_device_get_instance_private(FprintDevice *rdev)
{
  return &rdev->priv;
}

/* Mock passwd lookup for aurora_account_resolves */
static int fake_getpwnam_r(const char *name, struct passwd *entry,
                           char *buffer, size_t length, struct passwd **found)
{
  (void)buffer; (void)length;
  if (strcmp(name, "missing") == 0) { *found = NULL; return 0; }
  if (strcmp(name, "lookup-error") == 0) { *found = NULL; return 5; }
  entry->pw_name = strcmp(name, "mismatch") == 0 ? "other" : (char *)name;
  entry->pw_uid = strcmp(name, "no-uid") == 0 ? (uid_t)-1 : (uid_t)1000;
  *found = entry;
  return 0;
}

/* Mock store & device hooks for delete_enrolled_fingers and enroll_identify_cb */
static gboolean host_has[FP_FINGER_LAST + 1];
static FpPrint host_prints[FP_FINGER_LAST + 1];
static int dev_delete_rc[FP_FINGER_LAST + 1]; /* 0 = ok, >0 = FP_DEVICE_ERROR_* */
static int dev_delete_calls;
static GSList list_nodes[FP_FINGER_LAST + 1];

static GSList *mock_discover_prints(FpDevice *dev, const char *user)
{
  (void)dev; (void)user;
  GSList *head = NULL;
  for (int i = FP_FINGER_LAST; i >= FP_FINGER_FIRST; i--) {
    if (host_has[i]) {
      list_nodes[i].data = GUINT_TO_POINTER((guint)i);
      list_nodes[i].next = head;
      head = &list_nodes[i];
    }
  }
  return head;
}
static int mock_print_data_load(FpDevice *dev, FpFinger finger, const char *user, FpPrint **out)
{
  (void)dev; (void)user;
  if (finger >= FP_FINGER_FIRST && finger <= FP_FINGER_LAST && host_has[finger]) {
    host_prints[finger].finger = finger;
    host_prints[finger].device_stored = TRUE;
    *out = &host_prints[finger];
    return 0;
  }
  *out = NULL;
  return -1;
}
static int mock_print_data_delete(FpDevice *dev, FpFinger finger, const char *user)
{
  (void)dev; (void)user;
  if (finger >= FP_FINGER_FIRST && finger <= FP_FINGER_LAST && host_has[finger]) {
    host_has[finger] = FALSE;
    return 0;
  }
  return -1;
}
static struct {
  GSList *(*discover_prints)(FpDevice *, const char *);
  int (*print_data_load)(FpDevice *, FpFinger, const char *, FpPrint **);
  int (*print_data_delete)(FpDevice *, FpFinger, const char *);
} store = { mock_discover_prints, mock_print_data_load, mock_print_data_delete };

static gboolean user_has_print_enrolled(FprintDevice *rdev, const char *user, FpFinger finger)
{
  (void)rdev; (void)user;
  if (finger != FP_FINGER_UNKNOWN)
    return finger >= FP_FINGER_FIRST && finger <= FP_FINGER_LAST && host_has[finger];
  for (int i = FP_FINGER_FIRST; i <= FP_FINGER_LAST; i++)
    if (host_has[i]) return TRUE;
  return FALSE;
}

static gboolean fp_device_delete_print_sync(FpDevice *dev, FpPrint *print, void *cancel, GError **error)
{
  (void)dev; (void)cancel;
  dev_delete_calls++;
  int rc = dev_delete_rc[print->finger];
  if (rc == 0)
    return TRUE;
  g_set_error_literal(error, FP_DEVICE_ERROR, rc, "mock device delete error");
  return FALSE;
}

/* Hooks for enroll_identify_cb */
static FpPrint *id_matched_print;
static FpPrint *id_found_print;
static GError *id_error;
static const char *last_emitted_status;
static gboolean last_emitted_done;
static int enroll_start_calls;
static int stoppable_completed_calls;

static void fp_device_identify_finish(FpDevice *dev, GAsyncResult *res,
                                      FpPrint **matched, FpPrint **found, GError **err)
{
  (void)dev; (void)res;
  *matched = id_matched_print;
  *found = id_found_print;
  *err = id_error;
}
static const char *enroll_result_to_name(gboolean done, gboolean ok, GError *err)
{
  (void)done; (void)ok; (void)err;
  return "enroll-unknown-error";
}
static GPtrArray *load_all_prints(FprintDevice *rdev) { (void)rdev; return NULL; }
static void fp_device_identify(FpDevice *dev, GPtrArray *prints, void *c,
                               void *a, void *b, void *d, void *cb, void *u)
{
  (void)dev; (void)prints; (void)c; (void)a; (void)b; (void)d; (void)cb; (void)u;
}
static void g_signal_emit(FprintDevice *rdev, int sig, int det, const char *name, gboolean done)
{
  (void)rdev; (void)sig; (void)det;
  last_emitted_status = name;
  last_emitted_done = done;
}
static void enroll_start(FprintDevice *rdev) { (void)rdev; enroll_start_calls++; }
static void stoppable_action_completed(FprintDevice *rdev) { (void)rdev; stoppable_completed_calls++; }
typedef void (*GAsyncReadyCallback)(FpDevice *, GAsyncResult *, void *);

#define getpwnam_r fake_getpwnam_r
@ACCOUNT_GATE@
#undef getpwnam_r

@ENROLL_IDENTIFY@
@DELETE_FINGERS@

static void reset_store(void)
{
  memset(host_has, 0, sizeof host_has);
  memset(dev_delete_rc, 0, sizeof dev_delete_rc);
  dev_delete_calls = 0;
}

int main(void)
{
  /* 1. aurora_account_resolves */
  assert(aurora_account_resolves("existing"));
  assert(!aurora_account_resolves("missing"));
  assert(!aurora_account_resolves("lookup-error"));
  assert(!aurora_account_resolves("mismatch"));
  assert(!aurora_account_resolves("no-uid"));
  assert(!aurora_account_resolves(""));
  assert(!aurora_account_resolves(NULL));

  /* 2. delete_enrolled_fingers: apple-sep partial disconnect keeps ONLY failed finger */
  {
    FpDevice dev = { "apple-sep", FP_DEVICE_FEATURE_STORAGE };
    FprintDevice rdev = { { &dev, NULL } };
    GError *err = NULL;

    reset_store();
    host_has[FP_FINGER_LEFT_THUMB] = TRUE;
    host_has[FP_FINGER_RIGHT_INDEX] = TRUE;
    dev_delete_rc[FP_FINGER_LEFT_THUMB] = 0;
    dev_delete_rc[FP_FINGER_RIGHT_INDEX] = FP_DEVICE_ERROR_REMOVED;

    assert(!delete_enrolled_fingers(&rdev, "user", FP_FINGER_UNKNOWN, &err));
    assert(err && err->domain == FPRINT_ERROR && err->code == FPRINT_ERROR_PRINTS_NOT_DELETED_FROM_DEVICE);
    assert(!host_has[FP_FINGER_LEFT_THUMB]);
    assert(host_has[FP_FINGER_RIGHT_INDEX]);
  }

  /* 3. delete_enrolled_fingers: apple-sep DATA_NOT_FOUND (ENOENT) cleans stale host record */
  {
    FpDevice dev = { "apple-sep", FP_DEVICE_FEATURE_STORAGE };
    FprintDevice rdev = { { &dev, NULL } };
    GError *err = NULL;

    reset_store();
    host_has[FP_FINGER_RIGHT_INDEX] = TRUE;
    dev_delete_rc[FP_FINGER_RIGHT_INDEX] = FP_DEVICE_ERROR_DATA_NOT_FOUND;

    assert(delete_enrolled_fingers(&rdev, "user", FP_FINGER_RIGHT_INDEX, &err));
    assert(err == NULL);
    assert(!host_has[FP_FINGER_RIGHT_INDEX]);
  }

  /* 4. delete_enrolled_fingers: apple-sep single-finger PROTO error keeps host record */
  {
    FpDevice dev = { "apple-sep", FP_DEVICE_FEATURE_STORAGE };
    FprintDevice rdev = { { &dev, NULL } };
    GError *err = NULL;

    reset_store();
    host_has[FP_FINGER_RIGHT_INDEX] = TRUE;
    dev_delete_rc[FP_FINGER_RIGHT_INDEX] = FP_DEVICE_ERROR_PROTO;

    assert(!delete_enrolled_fingers(&rdev, "user", FP_FINGER_RIGHT_INDEX, &err));
    assert(err && err->domain == FPRINT_ERROR && err->code == FPRINT_ERROR_PRINTS_NOT_DELETED_FROM_DEVICE);
    assert(host_has[FP_FINGER_RIGHT_INDEX]);
  }

  /* 5. delete_enrolled_fingers: non-Apple reader still revokes host record on PROTO error */
  {
    FpDevice dev = { "virtual_device_storage", FP_DEVICE_FEATURE_STORAGE };
    FprintDevice rdev = { { &dev, NULL } };
    GError *err = NULL;

    reset_store();
    host_has[FP_FINGER_RIGHT_INDEX] = TRUE;
    dev_delete_rc[FP_FINGER_RIGHT_INDEX] = FP_DEVICE_ERROR_PROTO;

    assert(!delete_enrolled_fingers(&rdev, "user", FP_FINGER_RIGHT_INDEX, &err));
    assert(err && err->domain == FPRINT_ERROR && err->code == FPRINT_ERROR_PRINTS_NOT_DELETED_FROM_DEVICE);
    assert(!host_has[FP_FINGER_RIGHT_INDEX]);
  }

  /* 6. enroll_identify_cb: apple-sep never deletes an unknown SEP print (e.g. macOS)
   *    and still emits enroll-stage-passed + calls enroll_start */
  {
    FpDevice dev = { "apple-sep", FP_DEVICE_FEATURE_STORAGE };
    FprintDevice rdev = { { &dev, NULL } };
    FpPrint alien = { FP_FINGER_RIGHT_INDEX, TRUE };

    reset_store();
    id_matched_print = NULL;
    id_found_print = &alien;
    id_error = NULL;
    last_emitted_status = NULL;
    enroll_start_calls = 0;
    stoppable_completed_calls = 0;

    enroll_identify_cb(&dev, NULL, &rdev);
    assert(dev_delete_calls == 0);
    assert(strcmp(last_emitted_status, "enroll-stage-passed") == 0 && !last_emitted_done);
    assert(enroll_start_calls == 1);
    assert(stoppable_completed_calls == 0);

    /* Duplicate in host gallery still reports enroll-duplicate */
    id_matched_print = &alien;
    id_found_print = &alien;
    last_emitted_status = NULL;
    enroll_start_calls = 0;
    enroll_identify_cb(&dev, NULL, &rdev);
    assert(strcmp(last_emitted_status, "enroll-duplicate") == 0 && last_emitted_done);
    assert(enroll_start_calls == 0);
    assert(stoppable_completed_calls == 1);

    /* Positive control: non-Apple storage reader still deletes unknown on-device print */
    dev.driver = "virtual_device_storage";
    id_matched_print = NULL;
    id_found_print = &alien;
    dev_delete_calls = 0;
    enroll_start_calls = 0;
    enroll_identify_cb(&dev, NULL, &rdev);
    assert(dev_delete_calls == 1);
    assert(strcmp(last_emitted_status, "enroll-stage-passed") == 0 && !last_emitted_done);
    assert(enroll_start_calls == 1);
  }

  puts("PASS: account gate, per-finger SEP delete retention, ENOENT cleanup, non-Apple revocation, and IDENTIFY preservation");
  return 0;
}
'''


def main():
    source = Path(sys.argv[1]).read_text()
    code = (
        HARNESS
        .replace("@ACCOUNT_GATE@", function(source, "aurora_account_resolves", "gboolean"))
        .replace("@ENROLL_IDENTIFY@", function(source, "enroll_identify_cb", "void"))
        .replace("@DELETE_FINGERS@", function(source, "delete_enrolled_fingers", "gboolean"))
    )
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        (path / "test.c").write_text(code)
        subprocess.run(["cc", "-std=c11", "-Wall", "-Werror", "test.c", "-o", "test"],
                       cwd=path, check=True)
        subprocess.run([str(path / "test")], check=True)


if __name__ == "__main__":
    main()
