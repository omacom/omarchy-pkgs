# SPDX-License-Identifier: LGPL-2.1-or-later
"""Compile and exercise the patched Synaptics ThinkPad LED state machine."""
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path


def extract_led_block(source):
    start_marker = "#define SYNAPTICS_LED_STEPS 6"
    end_marker = "\nstatic void\ncmd_receive_cb ("
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


HARNESS = r'''
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <glib.h>

#define SENSOR_FW_CMD_HEADER_LEN 1
#define SENSOR_CMD_LED_EX2 57
#define USB_EP_REQUEST 0x01
#define USB_EP_REPLY 0x81
#define MAX_TRANSFER_LEN 256

#define FP_DEVICE_ERROR 1
#define FP_DEVICE_ERROR_PROTO 1

#define FP_WRITE_UINT32_LE(buf, val) do { \
  guint32 _v = (guint32)(val);            \
  (buf)[0] = (guint8)(_v & 0xff);         \
  (buf)[1] = (guint8)((_v >> 8) & 0xff);  \
  (buf)[2] = (guint8)((_v >> 16) & 0xff); \
  (buf)[3] = (guint8)((_v >> 24) & 0xff); \
} while (0)

#define fp_info(...) do { (void)0; } while (0)

typedef enum {
  SYNAPTICS_CMD_SEND_PENDING,
  SYNAPTICS_CMD_GET_RESP,
  SYNAPTICS_CMD_WAIT_INTERRUPT,
  SYNAPTICS_CMD_SEND_ASYNC,
  SYNAPTICS_CMD_SUSPENDED,
  SYNAPTICS_CMD_RESUME,
} SynapticsCmdState;

typedef struct _FpDevice FpDevice;
typedef struct _FpiSsm {
  int cur_state;
  int jumps;
  int last_jump_state;
} FpiSsm;

typedef struct _GUsbDevice {
  guint16 pid;
} GUsbDevice;

typedef struct _FpiUsbTransfer FpiUsbTransfer;

typedef struct _FpiDeviceSynaptics {
  GUsbDevice      usb_dev;
  FpiSsm         *cmd_ssm;
  FpiUsbTransfer *cmd_cancel_transfer;
  gboolean        cmd_cancelling;

  gboolean        led_enabled;
  gboolean        led_waiting;
  gboolean        led_ready_shown;
  gboolean        led_in_flight;
  gboolean        led_ssm_held;
  GQueue          led_queue;
  GSource        *led_rearm_source;
  gint64          led_busy_until;
  guint8          led_green_duty;
  guint8          led_amber_duty;
} FpiDeviceSynaptics;

#define FP_DEVICE(x) ((FpDevice *)(x))
#define FPI_DEVICE_SYNAPTICS(x) ((FpiDeviceSynaptics *)(x))

typedef void (*FpiUsbTransferCallback)(FpiUsbTransfer *transfer,
                                       FpDevice       *device,
                                       gpointer        user_data,
                                       GError         *error);
typedef void (*FpTimeoutFunc)(FpDevice *device, gpointer user_data);

struct _FpiUsbTransfer {
  FpDevice              *device;
  guint8                 endpoint;
  gsize                  length;
  gsize                  actual_length;
  guint8                 buffer[MAX_TRANSFER_LEN];
  gboolean               short_is_error;
  FpiUsbTransferCallback callback;
  gpointer               user_data;
};

typedef struct {
  guint32        timeout_ms;
  FpTimeoutFunc  callback;
  gpointer       user_data;
  gboolean       destroyed;
} FakeSource;

typedef struct {
  const guint8 *data;
  gsize         size;
  gsize         pos;
} FpiByteReader;

static gint64 fake_now_us = 10 * G_TIME_SPAN_SECOND;
static gboolean fake_emulation = FALSE;
static const gchar *fake_sys_vendor = "LENOVO\n";
static const gchar *fake_bios_version = "N3AET91W (1.56 )\n";

static gboolean hold_transfers = FALSE;
static FpiUsbTransfer *pending_req = NULL;
static FpiUsbTransfer *pending_reply = NULL;
static guint16 next_reply_status = 0;
static gboolean fail_next_reply_short = FALSE;
static gboolean fail_next_req_timeout = FALSE;

static int sent_count = 0;
static guint8 sent_pkts[32][125];
static int cancel_submitted_count = 0;
static int cancel_unreffed_count = 0;
static int rearm_created = 0;
static int rearm_destroyed = 0;
static FakeSource *active_source = NULL;

static void
reset_harness (void)
{
  fake_now_us = 10 * G_TIME_SPAN_SECOND;
  fake_emulation = FALSE;
  fake_sys_vendor = "LENOVO\n";
  fake_bios_version = "N3AET91W (1.56 )\n";
  hold_transfers = FALSE;
  g_clear_pointer (&pending_req, g_free);
  g_clear_pointer (&pending_reply, g_free);
  next_reply_status = 0;
  fail_next_reply_short = FALSE;
  fail_next_req_timeout = FALSE;
  sent_count = 0;
  memset (sent_pkts, 0, sizeof (sent_pkts));
  cancel_submitted_count = 0;
  cancel_unreffed_count = 0;
  rearm_created = 0;
  rearm_destroyed = 0;
  g_clear_pointer (&active_source, g_free);
}

static gint64
fake_monotonic_time (void)
{
  return fake_now_us;
}

static gboolean
fake_file_get_contents (const gchar  *filename,
                        gchar       **contents,
                        gsize        *length,
                        GError      **error)
{
  const gchar *val = NULL;

  (void) length;
  (void) error;
  if (strcmp (filename, "/sys/class/dmi/id/sys_vendor") == 0)
    val = fake_sys_vendor;
  else if (strcmp (filename, "/sys/class/dmi/id/bios_version") == 0)
    val = fake_bios_version;

  if (!val)
    return FALSE;

  *contents = g_strdup (val);
  return TRUE;
}

static GUsbDevice *
fpi_device_get_usb_device (FpDevice *dev)
{
  return &FPI_DEVICE_SYNAPTICS (dev)->usb_dev;
}

static guint16
g_usb_device_get_pid (GUsbDevice *dev)
{
  return dev->pid;
}

static gboolean
fpi_device_emulation_mode_enabled (FpDevice *dev)
{
  (void) dev;
  return fake_emulation;
}

static int
fpi_ssm_get_cur_state (FpiSsm *ssm)
{
  return ssm->cur_state;
}

static void
fpi_ssm_jump_to_state (FpiSsm *ssm, int state)
{
  ssm->cur_state = state;
  ssm->jumps += 1;
  ssm->last_jump_state = state;
}

static GError *
fpi_device_error_new_msg (int code, const gchar *fmt, ...)
{
  va_list ap;
  g_autofree gchar *msg = NULL;

  va_start (ap, fmt);
  msg = g_strdup_vprintf (fmt, ap);
  va_end (ap);
  return g_error_new_literal (1, code, msg);
}

static void
fpi_byte_reader_init (FpiByteReader *r, const guint8 *data, gsize size)
{
  r->data = data;
  r->size = size;
  r->pos = 0;
}

static gboolean
fpi_byte_reader_get_uint16_le (FpiByteReader *r, guint16 *val)
{
  if (r->pos + 2 > r->size)
    return FALSE;
  *val = (guint16)(r->data[r->pos] | (r->data[r->pos + 1] << 8));
  r->pos += 2;
  return TRUE;
}

static FpiUsbTransfer *
fpi_usb_transfer_new (FpDevice *device)
{
  FpiUsbTransfer *t = g_new0 (FpiUsbTransfer, 1);

  t->device = device;
  return t;
}

static void
fpi_usb_transfer_unref (FpiUsbTransfer *t)
{
  cancel_unreffed_count += 1;
  g_free (t);
}

static void
cmd_forget_cb (FpiUsbTransfer *transfer,
               FpDevice       *device,
               gpointer        user_data,
               GError         *error)
{
  (void) transfer;
  (void) device;
  (void) user_data;
  if (error)
    g_error_free (error);
}

static void
fpi_usb_transfer_fill_bulk (FpiUsbTransfer *t, guint8 ep, gsize len)
{
  t->endpoint = ep;
  t->length = len;
}

static void
complete_transfer (FpiUsbTransfer *t)
{
  GError *err = NULL;

  if (t->endpoint == USB_EP_REQUEST)
    {
      if (t->callback == cmd_forget_cb)
        {
          cancel_submitted_count += 1;
        }
      else
        {
          assert (sent_count < 32);
          assert (t->length == 125);
          memcpy (sent_pkts[sent_count++], t->buffer, 125);
          if (fail_next_req_timeout)
            {
              fail_next_req_timeout = FALSE;
              err = g_error_new_literal (1, 1, "USB transfer timed out");
            }
        }
    }
  else
    {
      if (fail_next_reply_short)
        {
          fail_next_reply_short = FALSE;
          t->actual_length = 1;
        }
      else
        {
          t->buffer[0] = (guint8)(next_reply_status & 0xff);
          t->buffer[1] = (guint8)((next_reply_status >> 8) & 0xff);
          t->actual_length = 2;
        }
    }

  t->callback (t, t->device, t->user_data, err);
  g_free (t);
}

static void
fpi_usb_transfer_submit (FpiUsbTransfer        *t,
                         guint                  timeout_ms,
                         gpointer               cancellable,
                         FpiUsbTransferCallback cb,
                         gpointer               user_data)
{
  (void) timeout_ms;
  (void) cancellable;
  t->callback = cb;
  t->user_data = user_data;

  if (hold_transfers && cb != cmd_forget_cb)
    {
      if (t->endpoint == USB_EP_REQUEST)
        {
          assert (pending_req == NULL);
          pending_req = t;
        }
      else
        {
          assert (pending_reply == NULL);
          pending_reply = t;
        }
      return;
    }

  complete_transfer (t);
}

static GSource *
fpi_device_add_timeout (FpDevice      *device,
                        int            interval,
                        FpTimeoutFunc  func,
                        gpointer       user_data,
                        GDestroyNotify destroy)
{
  FakeSource *src = g_new0 (FakeSource, 1);

  (void) device;
  (void) destroy;
  src->timeout_ms = (guint32) interval;
  src->callback = func;
  src->user_data = user_data;
  rearm_created += 1;
  g_free (active_source);
  active_source = src;
  return (GSource *) src;
}

static void
fake_source_destroy (GSource *source)
{
  FakeSource *src = (FakeSource *) source;

  src->destroyed = TRUE;
  rearm_destroyed += 1;
}

#define g_get_monotonic_time fake_monotonic_time
#define g_file_get_contents fake_file_get_contents
#define g_source_destroy fake_source_destroy

@LED_BLOCK@

#undef g_get_monotonic_time
#undef g_file_get_contents
#undef g_source_destroy

static guint32
read_u32_le (const guint8 *p)
{
  return (guint32) p[0] | ((guint32) p[1] << 8) |
         ((guint32) p[2] << 16) | ((guint32) p[3] << 24);
}

static gboolean
pkt_is_off (const guint8 *pkt)
{
  const guint8 *step0 = pkt + 5;
  return pkt[0] == SENSOR_CMD_LED_EX2 &&
         read_u32_le (pkt + 1) == 0 &&
         read_u32_le (step0) == 0 &&
         step0[4] == 0 && step0[5] == 0 && step0[7] == 0x20;
}

static gboolean
pkt_is_ready (const guint8 *pkt, guint8 green_duty)
{
  const guint8 *step0 = pkt + 5;
  return pkt[0] == SENSOR_CMD_LED_EX2 &&
         read_u32_le (pkt + 1) == 0 &&
         read_u32_le (step0) == 0xffff &&
         step0[4] == 0x07 && step0[5] == green_duty &&
         step0[8] == green_duty && step0[9] == green_duty &&
         step0[12] == 0 && step0[13] == 0;
}

static gboolean
pkt_is_amber (const guint8 *pkt, guint8 amber_duty)
{
  const guint8 *step0 = pkt + 5;
  const guint8 *step1 = pkt + 25;
  return pkt[0] == SENSOR_CMD_LED_EX2 &&
         read_u32_le (pkt + 1) == 1000 &&
         read_u32_le (step0) == 166 && step0[4] == 0x01 &&
         step0[5] == amber_duty && step0[12] == amber_duty &&
         read_u32_le (step1) == 166 && step1[4] == 0x01 && step1[5] == 0;
}

static void
test_init_and_duties (void)
{
  FpiDeviceSynaptics dev;
  guint8 cmd[SYNAPTICS_LED_CMD_LEN];

  /* Emulation disables LED even on Lenovo + 06cb:00fc */
  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  fake_emulation = TRUE;
  synaptics_led_init (&dev);
  assert (!dev.led_enabled);

  /* Non-Lenovo vendor disables LED */
  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  fake_sys_vendor = "Dell Inc.\n";
  synaptics_led_init (&dev);
  assert (!dev.led_enabled);

  /* Unknown PID disables LED */
  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00BD;
  synaptics_led_init (&dev);
  assert (!dev.led_enabled);

  /* Excluded BIOS R39ET disables LED */
  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  fake_bios_version = "R39ET12W (1.01 )\n";
  synaptics_led_init (&dev);
  assert (!dev.led_enabled);

  /* Supported ThinkPad X1 Carbon Gen 10 gets default duties */
  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  synaptics_led_init (&dev);
  assert (dev.led_enabled);
  assert (dev.led_green_duty == 0x96 && dev.led_amber_duty == 0x3c);

  assert (synaptics_led_build_cmd (&dev, SYNAPTICS_LED_OFF, cmd) == 0);
  assert (pkt_is_off (cmd));
  assert (synaptics_led_build_cmd (&dev, SYNAPTICS_LED_READY, cmd) == 0);
  assert (pkt_is_ready (cmd, 0x96));
  assert (synaptics_led_build_cmd (&dev, SYNAPTICS_LED_ENROLL_ACCEPTED, cmd) == 500);
  assert (read_u32_le (cmd + 1) == 500);
  assert (synaptics_led_build_cmd (&dev, SYNAPTICS_LED_ENROLL_REJECTED, cmd) == 1000);
  assert (pkt_is_amber (cmd, 0x3c));

  /* Per-BIOS duty override */
  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x0126;
  fake_bios_version = "N4KET20W (1.10 )\n";
  synaptics_led_init (&dev);
  assert (dev.led_enabled);
  assert (dev.led_green_duty == 0xff && dev.led_amber_duty == 0xff);
}

static void
test_retry_dedup_and_rearm (void)
{
  FpiDeviceSynaptics dev;

  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  synaptics_led_init (&dev);

  /* Repeated READY calls while already showing green send only once */
  synaptics_led_finger_needed (&dev);
  synaptics_led_finger_needed (&dev);
  assert (sent_count == 1);
  assert (pkt_is_ready (sent_pkts[0], 0x96));

  /* Rejected sample plays 1000 ms amber; READY during it is dropped and schedules one rearm */
  synaptics_led_set (&dev, SYNAPTICS_LED_ENROLL_REJECTED);
  assert (sent_count == 2);
  assert (pkt_is_amber (sent_pkts[1], 0x3c));

  fake_now_us += 200 * G_TIME_SPAN_MILLISECOND;
  synaptics_led_set (&dev, SYNAPTICS_LED_READY);
  assert (sent_count == 2);
  assert (dev.led_rearm_source != NULL);
  assert (rearm_created == 1);
  assert (active_source->timeout_ms == 800);

  /* A second READY while timer is active does not create another timer */
  fake_now_us += 100 * G_TIME_SPAN_MILLISECOND;
  synaptics_led_set (&dev, SYNAPTICS_LED_READY);
  assert (rearm_created == 1);

  /* Once the timed feedback finishes, the rearm callback restores green */
  fake_now_us += 700 * G_TIME_SPAN_MILLISECOND;
  synaptics_led_rearm_cb (FP_DEVICE (&dev), NULL);
  assert (dev.led_rearm_source == NULL);
  assert (sent_count == 3);
  assert (pkt_is_ready (sent_pkts[2], 0x96));
}

static void
test_suspend_during_timed_pattern_sends_off (void)
{
  FpiDeviceSynaptics dev;
  FpiSsm ssm = { .cur_state = SYNAPTICS_CMD_WAIT_INTERRUPT };

  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  dev.cmd_ssm = &ssm;
  synaptics_led_init (&dev);

  /* Start enroll/verify, then hit a 1000 ms amber rejection while still waiting */
  synaptics_led_finger_needed (&dev);
  synaptics_led_set (&dev, SYNAPTICS_LED_ENROLL_REJECTED);
  synaptics_led_set (&dev, SYNAPTICS_LED_READY);
  assert (sent_count == 2);
  assert (dev.led_waiting);
  assert (dev.led_rearm_source != NULL);

  /* 200 ms into the 1000 ms amber blink, suspend() runs with delayed USB reply */
  fake_now_us += 200 * G_TIME_SPAN_MILLISECOND;
  hold_transfers = TRUE;
  synaptics_led_stop_rearm (&dev);
  synaptics_led_set (&dev, SYNAPTICS_LED_OFF);

  /* OFF must NOT be dropped, and must NOT recreate the green rearm timer */
  assert (dev.led_rearm_source == NULL);
  assert (dev.led_in_flight);
  assert (pending_req != NULL);

  /* SYNAPTICS_CMD_SUSPENDED holds until the in-flight OFF finishes */
  ssm.cur_state = SYNAPTICS_CMD_SUSPENDED;
  assert (synaptics_led_hold_ssm (&dev, TRUE) == TRUE);

  /* Complete delayed request + reply */
  FpiUsbTransfer *req = pending_req;
  pending_req = NULL;
  complete_transfer (req);
  assert (sent_count == 3);
  assert (pkt_is_off (sent_pkts[2]));
  assert (pending_reply != NULL);

  FpiUsbTransfer *rep = pending_reply;
  pending_reply = NULL;
  complete_transfer (rep);
  assert (!dev.led_in_flight);
  assert (ssm.jumps == 1 && ssm.last_jump_state == SYNAPTICS_CMD_SUSPENDED);
  assert (synaptics_led_hold_ssm (&dev, TRUE) == FALSE);

  /* On resume, led_waiting is still TRUE: RESUME queues green and WAIT_INTERRUPT flushes it */
  hold_transfers = FALSE;
  ssm.cur_state = SYNAPTICS_CMD_RESUME;
  if (dev.led_waiting)
    synaptics_led_set (&dev, SYNAPTICS_LED_READY);
  assert (sent_count == 3);
  assert (g_queue_get_length (&dev.led_queue) == 1);
  ssm.cur_state = SYNAPTICS_CMD_WAIT_INTERRUPT;
  synaptics_led_flush (&dev);
  assert (sent_count == 4);
  assert (pkt_is_ready (sent_pkts[3], 0x96));
}

static void
test_usb_ordering_cancel_and_close_during_timed (void)
{
  FpiDeviceSynaptics dev;
  FpiSsm ssm = { .cur_state = SYNAPTICS_CMD_GET_RESP };

  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  dev.cmd_ssm = &ssm;
  synaptics_led_init (&dev);

  /* While sensor waits for its reply (GET_RESP), LED command stays queued */
  synaptics_led_finger_needed (&dev);
  assert (sent_count == 0);
  assert (g_queue_get_length (&dev.led_queue) == 1);
  assert (synaptics_led_hold_ssm (&dev, FALSE) == FALSE);

  /* Entering WAIT_INTERRUPT flushes the queued LED command */
  ssm.cur_state = SYNAPTICS_CMD_WAIT_INTERRUPT;
  synaptics_led_flush (&dev);
  assert (sent_count == 1);
  assert (pkt_is_ready (sent_pkts[0], 0x96));

  /* Start timed amber feedback, then cancel while busy */
  synaptics_led_set (&dev, SYNAPTICS_LED_NO_MATCH);
  assert (sent_count == 2);

  /* During cancel, cmd_cancelling blocks LED traffic until cancel reply arrives */
  dev.led_waiting = FALSE;
  synaptics_led_stop_rearm (&dev);
  dev.cmd_cancelling = TRUE;
  assert (synaptics_led_hold_ssm (&dev, TRUE) == FALSE);

  /* Cancel reply arrives 100 ms into amber blink: OFF must bypass busy window */
  fake_now_us += 100 * G_TIME_SPAN_MILLISECOND;
  synaptics_led_finish (&dev, SYNAPTICS_LED_OFF);
  assert (sent_count == 2); /* still held until cmd_ssm_done clears cmd_cancelling */

  dev.cmd_cancelling = FALSE;
  dev.cmd_ssm = NULL;
  synaptics_led_flush (&dev);
  assert (sent_count == 3);
  assert (pkt_is_off (sent_pkts[2]));

  /* Stale queued command before OFF is dropped so only OFF is transmitted */
  dev.cmd_ssm = &ssm;
  ssm.cur_state = SYNAPTICS_CMD_GET_RESP;
  synaptics_led_set (&dev, SYNAPTICS_LED_READY);
  assert (g_queue_get_length (&dev.led_queue) == 1);
  synaptics_led_finish (&dev, SYNAPTICS_LED_OFF);
  assert (g_queue_get_length (&dev.led_queue) == 1);
  ssm.cur_state = SYNAPTICS_CMD_WAIT_INTERRUPT;
  synaptics_led_flush (&dev);
  assert (sent_count == 4);
  assert (pkt_is_off (sent_pkts[3]));
}

static void
test_error_disables_led (void)
{
  FpiDeviceSynaptics dev;

  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  synaptics_led_init (&dev);

  /* Non-zero status from sensor disables LED and drops subsequent events */
  next_reply_status = 7;
  synaptics_led_finger_needed (&dev);
  assert (sent_count == 1);
  assert (!dev.led_enabled);
  assert (!dev.led_waiting);
  assert (g_queue_is_empty (&dev.led_queue));

  synaptics_led_set (&dev, SYNAPTICS_LED_OFF);
  assert (sent_count == 1);

  /* Timeout error also disables LED cleanly */
  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  synaptics_led_init (&dev);
  fail_next_req_timeout = TRUE;
  synaptics_led_finger_needed (&dev);
  assert (!dev.led_enabled);
}

static void
test_cancel_defers_while_led_in_flight (void)
{
  FpiDeviceSynaptics dev;
  FpiSsm ssm = { .cur_state = SYNAPTICS_CMD_WAIT_INTERRUPT };
  FpiUsbTransfer *cancel_xfer;

  /* 1. Cancel during WAIT_INTERRUPT while an LED reply is still pending */
  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  dev.cmd_ssm = &ssm;
  synaptics_led_init (&dev);

  hold_transfers = TRUE;
  synaptics_led_finger_needed (&dev);
  assert (dev.led_in_flight);
  assert (pending_req != NULL);

  /* LED request sent, reply now owed by the sensor */
  FpiUsbTransfer *req = pending_req;
  pending_req = NULL;
  complete_transfer (req);
  assert (sent_count == 1);
  assert (pending_reply != NULL);

  /* cancel() runs while LED reply is still outstanding */
  dev.led_waiting = FALSE;
  synaptics_led_stop_rearm (&dev);
  g_queue_clear_full (&dev.led_queue, g_free);
  dev.cmd_cancelling = TRUE;

  cancel_xfer = fpi_usb_transfer_new (FP_DEVICE (&dev));
  fpi_usb_transfer_fill_bulk (cancel_xfer, USB_EP_REQUEST, 10);
  synaptics_led_submit_cancel (&dev, cancel_xfer);

  /* Cancel must NOT be submitted on USB_EP_REQUEST while LED reply is owed */
  assert (cancel_submitted_count == 0);
  assert (dev.cmd_cancel_transfer == cancel_xfer);

  /* Interrupt cancellation moves SSM to GET_RESP, which holds until LED reply completes */
  ssm.cur_state = SYNAPTICS_CMD_GET_RESP;
  assert (synaptics_led_hold_ssm (&dev, FALSE) == TRUE);
  assert (ssm.jumps == 0);

  /* LED reply completes: flush submits deferred cancel FIRST, then resumes GET_RESP */
  FpiUsbTransfer *rep = pending_reply;
  pending_reply = NULL;
  complete_transfer (rep);
  assert (!dev.led_in_flight);
  assert (dev.cmd_cancel_transfer == NULL);
  assert (cancel_submitted_count == 1);
  assert (ssm.jumps == 1 && ssm.last_jump_state == SYNAPTICS_CMD_GET_RESP);
  assert (synaptics_led_hold_ssm (&dev, FALSE) == FALSE);

  /* 2. Even if the in-flight LED exchange fails with an error, deferred cancel still runs */
  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  dev.cmd_ssm = &ssm;
  ssm.cur_state = SYNAPTICS_CMD_WAIT_INTERRUPT;
  ssm.jumps = 0;
  synaptics_led_init (&dev);

  hold_transfers = TRUE;
  synaptics_led_finger_needed (&dev);
  req = pending_req;
  pending_req = NULL;
  complete_transfer (req);
  assert (pending_reply != NULL);

  dev.led_waiting = FALSE;
  dev.cmd_cancelling = TRUE;
  cancel_xfer = fpi_usb_transfer_new (FP_DEVICE (&dev));
  fpi_usb_transfer_fill_bulk (cancel_xfer, USB_EP_REQUEST, 10);
  synaptics_led_submit_cancel (&dev, cancel_xfer);
  assert (cancel_submitted_count == 0);

  ssm.cur_state = SYNAPTICS_CMD_GET_RESP;
  assert (synaptics_led_hold_ssm (&dev, FALSE) == TRUE);

  next_reply_status = 7;
  rep = pending_reply;
  pending_reply = NULL;
  complete_transfer (rep);
  assert (!dev.led_enabled);
  assert (!dev.led_in_flight);
  assert (dev.cmd_cancel_transfer == NULL);
  assert (cancel_submitted_count == 1);
  assert (ssm.jumps == 1 && ssm.last_jump_state == SYNAPTICS_CMD_GET_RESP);

  /* 3. When no LED exchange is in flight, cancel submits immediately */
  reset_harness ();
  memset (&dev, 0, sizeof (dev));
  dev.usb_dev.pid = 0x00FC;
  synaptics_led_init (&dev);
  cancel_xfer = fpi_usb_transfer_new (FP_DEVICE (&dev));
  fpi_usb_transfer_fill_bulk (cancel_xfer, USB_EP_REQUEST, 10);
  synaptics_led_submit_cancel (&dev, cancel_xfer);
  assert (cancel_submitted_count == 1);
  assert (dev.cmd_cancel_transfer == NULL);
}

int
main (void)
{
  test_init_and_duties ();
  test_retry_dedup_and_rearm ();
  test_suspend_during_timed_pattern_sends_off ();
  test_usb_ordering_cancel_and_close_during_timed ();
  test_error_disables_led ();
  test_cancel_defers_while_led_in_flight ();
  puts ("synaptics-thinkpad-led-test: all tests passed");
  return 0;
}
'''


def main():
    source = Path(sys.argv[1]).read_text()
    led_block = extract_led_block(source)
    code = HARNESS.replace("@LED_BLOCK@", led_block)
    cflags = shlex.split(
        subprocess.check_output(["pkg-config", "--cflags", "glib-2.0"], text=True)
    )
    libs = shlex.split(
        subprocess.check_output(["pkg-config", "--libs", "glib-2.0"], text=True)
    )
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        (path / "test.c").write_text(code)
        subprocess.run(
            ["cc", "-std=c11", "-Wall", "-Werror", "test.c", "-o", "test", *cflags, *libs],
            cwd=path,
            check=True,
        )
        subprocess.run([str(path / "test")], check=True)


if __name__ == "__main__":
    main()
