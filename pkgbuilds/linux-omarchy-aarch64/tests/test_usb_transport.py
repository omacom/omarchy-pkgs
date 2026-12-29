#!/usr/bin/env python3
"""Host-only regression of the actual cros_ec_usb patch functions.

USB/EC helpers are stubs; no hardware, firmware-wedge or concurrency proof.
Requires a host C compiler. Run via the package's test.sh.
"""
from pathlib import Path
import os
import re
import subprocess
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
patch, = PACKAGE.glob("*-platform-chrome-Add-a-USB-transport-for-the-ChromeOS.patch")
text = patch.read_text()
added = text.split("+++ b/drivers/platform/chrome/cros_ec_usb.c\n", 1)[1]
added = re.split(r"@@ -0,0 \+1,\d+ @@\n", added, maxsplit=1)[1].split("\n-- \n", 1)[0]
source = "\n".join(line[1:] for line in added.splitlines() if line.startswith("+")) + "\n"

def function(name):
    match = re.search(r"static [^;{}]*\b" + re.escape(name) + r"\([^;{]*\)\n\{", source)
    if match is None:
        raise AssertionError(f"Missing function {name}")
    start, pos = match.start(), match.end()
    depth = 1
    while depth:
        depth += (source[pos] == "{") - (source[pos] == "}")
        pos += 1
    return source[start:pos] + "\n"

PREFIX = r"""
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef uint8_t u8;
#define min_t(t,a,b) ((t)(a) < (t)(b) ? (t)(a) : (t)(b))
#define dev_err(...) ((void)0)
#define dev_dbg(...) ((void)0)
typedef bool spinlock_t;
#define spin_lock_irqsave(lock, flags) do { (flags)=0; assert(!*(lock)); *(lock)=true; } while (0)
#define spin_unlock_irqrestore(lock, flags) do { (void)(flags); assert(*(lock)); *(lock)=false; } while (0)
#define EC_HOST_RESPONSE_VERSION 3
#define GFP_KERNEL 0
#define GFP_ATOMIC 1
#define GFP_NOIO 2
#define CROS_EC_USB_BUF_SIZE 2048
#define CROS_EC_USB_INT_SIZE 4
#define CROS_EC_USB_TIMEOUT_MS 1000
#define CROS_EC_USB_INT_TIMEOUT_MS 100
#define CROS_EC_USB_IRQ_EVENT 0
#define CROS_EC_USB_IRQ_RESP_READY 1
struct usb_device { int unused; };
struct usb_interface { int dev; };
struct urb { void *context; int status, actual_length; bool poisoned; };
struct ec_host_response { u8 struct_version, checksum; uint16_t result, data_len, reserved; };
struct cros_ec_command { int result, command, insize; u8 data[2048]; };
struct cros_ec_device { void *priv; u8 *dout, *din; int din_size; bool suspended; };
struct cros_ec_usb {
    struct usb_device *udev; struct usb_interface *intf;
    struct cros_ec_device *ec_dev; unsigned bulk_out, bulk_in, int_pipe;
    struct urb *int_urb; u8 *int_buf, *int_sync_buf, *xfer_buf;
    int event_work; spinlock_t event_lock; bool command_active, desynced;
};
static void cros_ec_usb_int_callback(struct urb *);
enum scenario { SUCCESS, FIRST_TIMEOUT, SECOND_TIMEOUT, SHORT_OUT,
                MALFORMED_LENGTH, BAD_CHECKSUM, RESULT_ERROR, PREPARE_ERROR, OUT_TIMEOUT, SHORT_IN, BAD_VERSION, BAD_RESERVED, ZERO_PACKETS };
static enum scenario mode;
static int bulk_calls, sync_polls, submits, blocked, events, consumed_undrained;
static int unread, response_check_error, in_calls;
static bool queued, active;
static int polls_during_command, reentrant_ret;
static bool inject_poll;
static struct cros_ec_command *current_cmd;
static int cros_ec_pkt_xfer_usb(struct cros_ec_device *, struct cros_ec_command *);
static int cros_ec_prepare_tx(struct cros_ec_device *d, struct cros_ec_command *c)
{ (void)d; (void)c; return mode == PREPARE_ERROR ? -EINVAL : 8; }
static int usb_maxpacket(struct usb_device *d, unsigned p)
{ (void)d; (void)p; return 64; }
static int cros_ec_check_result(struct cros_ec_device *d, struct cros_ec_command *c)
{ (void)d; (void)c; return response_check_error; }
static void inject_during_command(void);
static int usb_bulk_msg(struct usb_device *d, unsigned p, void *buf,
                        int len, int *actual, int timeout)
{
    (void)d; (void)timeout; bulk_calls++;
    if (inject_poll) inject_during_command();
    if (p == 1) {
        in_calls=0;
        *actual = mode == SHORT_OUT ? len-1 : len;
        if (mode != SHORT_OUT) { queued = true; unread = 80; }
        return mode == OUT_TIMEOUT ? -ETIMEDOUT : 0;
    }
    assert(p == 2);
    in_calls++;
    if ((mode == FIRST_TIMEOUT && in_calls == 1) ||
        (mode == SECOND_TIMEOUT && in_calls == 2)) {
        /* Partial completion on timeout is legal; device bytes remain. */
        *actual = 4; unread -= 4; return -ETIMEDOUT;
    }
    if (mode == ZERO_PACKETS) { *actual=0; return 0; }
    memset(buf, 0, len);
    if (in_calls == 1) {
        struct ec_host_response *r = buf;
        r->struct_version = mode == BAD_VERSION ? 2 : 3;
        r->reserved = mode == BAD_RESERVED ? 1 : 0;
        r->data_len = mode == MALFORMED_LENGTH ? 4096 : 72;
        /* 72 == 0x48. Make the full zero-payload response checksum zero. */
        r->checksum = mode == BAD_CHECKSUM ? 0 : (u8)-(72+3);
    }
    *actual = mode == SHORT_IN && in_calls == 2 ? len-1 : len; unread -= *actual;
    return 0;
}
static void usb_kill_urb(struct urb *u) { (void)u; active = false; }
static void usb_poison_urb(struct urb *u) { u->poisoned = true; active = false; }
static void usb_unpoison_urb(struct urb *u) { u->poisoned = false; }
static void cros_ec_usb_signal_event(struct cros_ec_usb *u) { (void)u; events++; }
static int usb_interrupt_msg(struct usb_device *d, unsigned p, void *buf,
                            int len, int *actual, int timeout)
{
    (void)d; (void)p; (void)len; (void)timeout; sync_polls++;
    assert(unread == 0); assert(queued);
    *(u8 *)buf = CROS_EC_USB_IRQ_RESP_READY; *actual = 4; queued = false; return 0;
}
static int usb_submit_urb(struct urb *u, int flags)
{
    (void)flags; submits++;
    if (u->poisoned) { blocked++; return -EPERM; }
    active = true;
    return 0;
}
static struct cros_ec_device *usb_get_intfdata(struct usb_interface *i);
static int cros_ec_suspend_prepare(struct cros_ec_device *d) { (void)d; return 0; }
static void cros_ec_resume_complete(struct cros_ec_device *d) { (void)d; }
static void cancel_work_sync(int *w) { (void)w; }
"""

SUFFIX = r"""
static u8 tx[2048], rx[2048], xfer[2048], ibuf[4], sbuf[4];
static struct urb urb;
static struct usb_interface intf;
static struct cros_ec_usb usb;
static struct cros_ec_device ec;
static struct cros_ec_command cmd;
static struct cros_ec_device *usb_get_intfdata(struct usb_interface *i)
{ (void)i; return &ec; }
static void complete_interrupt(void)
{
    if (!queued || !active) return;
    queued=false; active=false;
    if (unread) consumed_undrained++;
    ibuf[0]=CROS_EC_USB_IRQ_RESP_READY;
    urb.status=0; urb.actual_length=4;
    cros_ec_usb_int_callback(&urb);
}
static void inject_during_command(void)
{
    inject_poll=false;
    int before=submits;
    /* Simulate callback retry and a second command while the first owns bulk. */
    urb.status=-EPIPE;
    cros_ec_usb_int_callback(&urb);
    polls_during_command += submits-before;
    reentrant_ret=cros_ec_pkt_xfer_usb(&ec,current_cmd);
}
static void reset(enum scenario s)
{
    mode=s; bulk_calls=sync_polls=submits=blocked=events=consumed_undrained=0;
    unread=response_check_error=polls_during_command=reentrant_ret=0;
    queued=active=inject_poll=false;
    urb=(struct urb){0}; ec=(struct cros_ec_device){0};
    usb=(struct cros_ec_usb){0}; cmd=(struct cros_ec_command){.insize=2048};
    ec.priv=&usb; ec.dout=tx; ec.din=rx; ec.din_size=sizeof(rx);
    usb.ec_dev=&ec; usb.intf=&intf; usb.bulk_out=1; usb.bulk_in=2;
    usb.int_urb=&urb; usb.int_buf=ibuf; usb.int_sync_buf=sbuf; usb.xfer_buf=xfer;
    urb.context=&usb; current_cmd=&cmd;
}
static void expect_fault(enum scenario s, int error)
{
    reset(s);
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==error);
    complete_interrupt();
    if (consumed_undrained || active || !usb.desynced)
        fprintf(stderr,"scenario=%d consumed=%d active=%d desynced=%d unread=%d\n",s,consumed_undrained,active,usb.desynced,unread);
    assert(consumed_undrained==0 && !active && usb.desynced);
    assert(sync_polls==0);
    int calls=bulk_calls;
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==-EIO && bulk_calls==calls);
    assert(cros_ec_usb_suspend(&intf,0)==0 && urb.poisoned && ec.suspended);
    assert(cros_ec_usb_resume(&intf)==0 && !urb.poisoned && !ec.suspended);
    complete_interrupt();
    assert(!active && usb.desynced && bulk_calls==calls && consumed_undrained==0);
    /* A late error callback must not rearm a latched transport either. */
    urb.status=-EPIPE;
    cros_ec_usb_int_callback(&urb);
    assert(!active);
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==-EIO && bulk_calls==calls);
}
int main(void)
{
    setbuf(stdout,NULL);
    reset(SUCCESS);
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==72);
    assert(sync_polls==1 && !usb.desynced && active && unread==0);
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==72 && sync_polls==2);
    puts("PASS repeated successful commands: response drained before notification");
    expect_fault(FIRST_TIMEOUT,-ETIMEDOUT);
    expect_fault(SECOND_TIMEOUT,-ETIMEDOUT);
    expect_fault(OUT_TIMEOUT,-ETIMEDOUT);
    expect_fault(SHORT_OUT,-EIO);
    expect_fault(SHORT_IN,-EBADMSG);
    expect_fault(ZERO_PACKETS,-EBADMSG);
    expect_fault(MALFORMED_LENGTH,-EMSGSIZE);
    expect_fault(BAD_VERSION,-EBADMSG);
    expect_fault(BAD_RESERVED,-EBADMSG);
    expect_fault(BAD_CHECKSUM,-EBADMSG);
    puts("PASS 10 ambiguous/corrupt transfers: sticky fault, no polling/new bulk, PM cannot clear it");
    reset(RESULT_ERROR); response_check_error=-EAGAIN;
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==-EAGAIN);
    assert(!usb.desynced && unread==0 && active);
    complete_interrupt();
    assert(consumed_undrained==0);
    response_check_error=0;
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==72);
    puts("PASS valid EC error response: boundary proven; subsequent command allowed");
    reset(SUCCESS); cmd.insize=1;
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==-EMSGSIZE && !usb.desynced);
    complete_interrupt();
    assert(consumed_undrained==0);
    puts("PASS checksummed response larger than caller buffer: no false desync");
    reset(PREPARE_ERROR);
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==-EINVAL);
    assert(!usb.desynced && bulk_calls==0 && active);
    mode=SUCCESS;
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==72);
    puts("PASS local preflight error: not latched, no device request");
    reset(SUCCESS); inject_poll=true;
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==72);
    assert(polls_during_command==0 && reentrant_ret==-EBUSY && !usb.command_active);
    puts("PASS in-command callback retry/reentrant command: no interleaved polling/bulk");
    reset(SUCCESS);
    assert(cros_ec_usb_suspend(&intf,0)==0);
    /* Finish a worker after poisoning: submission must still get -EPERM. */
    assert(cros_ec_pkt_xfer_usb(&ec,&cmd)==72);
    assert(blocked==1 && !active && !usb.desynced);
    assert(cros_ec_usb_resume(&intf)==0 && active && !urb.poisoned);
    puts("PASS poison lifecycle preserved for a healthy in-flight worker");
    reset(SUCCESS);
    for (int i=0; i<3; i++) {
        urb.status=(int[]){-ECONNRESET,-ENOENT,-ESHUTDOWN}[i];
        cros_ec_usb_int_callback(&urb);
    }
    assert(submits==0);
    puts("PASS cancellation/shutdown callbacks never resubmit");
    return 0;
}
"""

class TransportTest(unittest.TestCase):
    def test_response_boundary_and_pm(self):
        names = ["cros_ec_usb_transfer", "cros_ec_usb_collect_notifications",
                 "cros_ec_pkt_xfer_usb", "cros_ec_usb_int_callback",
                 "cros_ec_usb_suspend", "cros_ec_usb_resume"]
        functions = ""
        if "static int cros_ec_usb_submit_int_urb(" in source:
            functions += function("cros_ec_usb_submit_int_urb")
        functions += "".join(function(name) for name in names)
        with tempfile.TemporaryDirectory(prefix="cros-ec-usb-test-") as tmp:
            c = Path(tmp) / "test.c"
            c.write_text(PREFIX + "\ntypedef int pm_message_t;\n" + functions + SUFFIX)
            binary = Path(tmp) / "test"
            subprocess.run([os.environ.get("CC", "cc"), "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                            "-Wno-sign-compare", "-Wno-unused-parameter", "-O0",
                            str(c), "-o", str(binary)], check=True)
            subprocess.run([str(binary)], check=True)


if __name__ == "__main__":
    unittest.main()
