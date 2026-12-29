#!/usr/bin/env python3
"""Execute the shipped resume helpers with small PM/HID API fakes, not a kernel build."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def added_function(patch, name):
    # Only newly added complete helpers are extracted. A missing/partial helper
    # fails the test rather than silently compiling an independent model of it.
    added = "\n".join(line[1:] for line in patch.read_text().splitlines()
                      if line.startswith("+") and not line.startswith("+++"))
    match = re.search(r"static (?:int|bool|void) (?:__maybe_unused )?" + name + r"\([^)]*\)\n\{", added)
    if not match:
        raise AssertionError(f"missing complete helper {name}")
    depth = 1
    i = match.end()
    while depth:
        if added[i] == "{":
            depth += 1
        elif added[i] == "}":
            depth -= 1
        i += 1
    return added[match.start():i]


COMMON = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <errno.h>
#define __maybe_unused
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))
#define container_of(ptr, type, member) ((type *)((char *)(ptr) - offsetof(type, member)))
'''


class ResumeHelpers(unittest.TestCase):
    def compile_run(self, source):
        with tempfile.TemporaryDirectory(prefix="mica-resume-") as td:
            path = Path(td)
            (path / "test.c").write_text(COMMON + source)
            subprocess.run([os.environ.get("CC", "cc"), "-std=c11", "-Wall", "-Wextra", "-Werror",
                            str(path / "test.c"), "-o", str(path / "test")], check=True)
            subprocess.run([str(path / "test")], check=True)

    def test_panel_scope_disabled_output_and_runtime_error_recovery(self):
        patch = next(ROOT.glob("*-drm-panel-edp-Pre-power-active-Mica-panel-on-s2idle.patch"))
        names = ["panel_edp_mica_pre_power", "panel_edp_arm_pre_power", "panel_edp_pre_power_work",
                 "panel_edp_sys_suspend", "panel_edp_sys_resume", "panel_edp_sys_complete"]
        helpers = "\n".join(added_function(patch, name) for name in names)
        self.compile_run(r'''
struct work_struct { int unused; };
struct device { bool active; int error, usage, result, resets, gets, puts, busy, force_result; void *data; };
struct edp_panel_entry { struct { unsigned panel_id; } ident; };
struct panel_edp { struct { struct device *dev; } base; struct work_struct pre_power_work;
    bool pre_power_on_resume; struct edp_panel_entry *detected_panel; };
static bool mica;
static int pm_suspend_target_state, queued, canceled;
#define PM_SUSPEND_TO_IDLE 1
#define IS_ERR_OR_NULL(p) (!(p) || (intptr_t)(p) < 0)
#define drm_edid_encode_panel_id(a,b,c,id) (id)
#define of_machine_is_compatible(s) (mica)
#define dev_warn(dev, ...) ((void)(dev))
#define system_dfl_wq NULL
static void *dev_get_drvdata(struct device *d) { return d->data; }
static int pm_runtime_resume_and_get(struct device *d) {
    d->gets++; if (d->result < 0) { d->error = d->result; return d->result; }
    d->usage++; d->active = true; return 0;
}
static int pm_runtime_set_suspended(struct device *d) {
    d->resets++; d->error = 0; d->active = false; return 0;
}
static void pm_runtime_mark_last_busy(struct device *d) { d->busy++; }
static void pm_runtime_put_autosuspend(struct device *d) { d->usage--; d->puts++; }
static void cancel_work_sync(struct work_struct *w) { (void)w; canceled++; }
static int pm_runtime_force_suspend(struct device *d) { return d->force_result; }
static int pm_runtime_force_resume(struct device *d) { return d->force_result; }
static bool pm_runtime_active(struct device *d) { return d->active; }
static void queue_work(void *q, struct work_struct *w) { (void)q; (void)w; queued++; }
''' + helpers + r'''
int main(void) {
    struct device d = {0}; struct edp_panel_entry id = {.ident.panel_id = 0x0804};
    struct panel_edp p = {.base.dev = &d, .detected_panel = &id}; d.data = &p;
    mica = true; pm_suspend_target_state = PM_SUSPEND_TO_IDLE;
    panel_edp_arm_pre_power(&p); assert(p.pre_power_on_resume);
    mica = false; panel_edp_arm_pre_power(&p); assert(!p.pre_power_on_resume);
    mica = true; id.ident.panel_id = 7; panel_edp_arm_pre_power(&p); assert(!p.pre_power_on_resume);
    id.ident.panel_id = 0x0804; pm_suspend_target_state = 0;
    panel_edp_arm_pre_power(&p); assert(!p.pre_power_on_resume);
    pm_suspend_target_state = PM_SUSPEND_TO_IDLE;
    p.detected_panel = NULL; panel_edp_arm_pre_power(&p); assert(!p.pre_power_on_resume);
    p.detected_panel = (void *)(intptr_t)-EINVAL; panel_edp_arm_pre_power(&p); assert(!p.pre_power_on_resume);
    p.detected_panel = &id;
    /* Disabled before sleep: no unprepare/arm, so no speculative HPD or extra power cycle. */
    assert(panel_edp_sys_resume(&d) == 0 && queued == 0 && d.gets == 0);
    panel_edp_arm_pre_power(&p);
    assert(panel_edp_sys_resume(&d) == 0 && queued == 1);
    d.active = true; assert(panel_edp_sys_resume(&d) == 0 && queued == 1);
    d.active = false; d.force_result = -EIO;
    assert(panel_edp_sys_resume(&d) == -EIO && queued == 1);
    assert(panel_edp_sys_suspend(&d) == -EIO && canceled == 1);
    d.force_result = 0; d.result = -ETIMEDOUT;
    panel_edp_pre_power_work(&p.pre_power_work);
    assert(d.usage == 0 && d.error == 0 && d.resets == 1 && !d.active && d.puts == 0);
    /* A later real retry can succeed, instead of remaining stuck in runtime_error. */
    d.result = 0; panel_edp_pre_power_work(&p.pre_power_work);
    assert(d.usage == 0 && d.puts == 1 && d.busy == 1 && d.active);
    panel_edp_sys_complete(&d); assert(!p.pre_power_on_resume);
    puts("PASS panel scope, disabled-output gate, PM get balance, failure recovery");
}
''')

    def test_hid_restore_clears_stale_error_and_reentrant_reports(self):
        patch = next(ROOT.glob("*-HID-i2c-hid-Synchronize-Mica-reports-with-PM-resume.patch"))
        helpers = "\n".join(added_function(patch, name) for name in
                            ["i2c_hid_wait_resume", "i2c_hid_pm_resume_sync"])
        self.compile_run(r'''
struct task_struct { int unused; };
struct completion { bool done; };
struct i2c_hid { bool sync_resume; struct completion resume_done;
    int resume_error; struct task_struct *resume_task; };
static struct task_struct task;
#define current (&task)
#define I2C_HID_RESUME_TIMEOUT 5000
#define msecs_to_jiffies(ms) (ms)
static long wait_result = 1;
static int core_result, restore_calls, resume_calls;
static void reinit_completion(struct completion *c) { c->done = false; }
static void complete_all(struct completion *c) { c->done = true; }
static long wait_for_completion_interruptible_timeout(struct completion *c, int ms) {
    (void)ms; return c->done ? wait_result : 0;
}
static int i2c_hid_wait_resume(struct i2c_hid *ihid);
static void i2c_hid_core_restore_sequence(struct i2c_hid *ihid) {
    restore_calls++; assert(ihid->resume_error == 0);
    assert(i2c_hid_wait_resume(ihid) == 0); /* self-request must not deadlock */
}
static int i2c_hid_core_resume(struct i2c_hid *ihid) {
    resume_calls++; assert(i2c_hid_wait_resume(ihid) == 0); return core_result;
}
''' + helpers + r'''
int main(void) {
    struct i2c_hid h = {.sync_resume = true, .resume_done.done = true};
    core_result = -EIO;
    assert(i2c_hid_pm_resume_sync(&h, false) == -EIO);
    assert(h.resume_done.done && !h.resume_task && i2c_hid_wait_resume(&h) == -EIO);
    core_result = 0;
    assert(i2c_hid_pm_resume_sync(&h, true) == 0);
    assert(restore_calls == 1 && resume_calls == 2 && h.resume_error == 0);
    assert(h.resume_done.done && !h.resume_task && i2c_hid_wait_resume(&h) == 0);
    h.resume_done.done = false; assert(i2c_hid_wait_resume(&h) == -ETIMEDOUT);
    h.resume_done.done = true; wait_result = -EINTR;
    assert(i2c_hid_wait_resume(&h) == -EINTR);
    h.sync_resume = false; h.resume_error = -EIO;
    assert(i2c_hid_wait_resume(&h) == 0);
    puts("PASS HID error propagation, successful restore after failure, self-request, timeout, interruption");
}
''')


if __name__ == "__main__":
    unittest.main()
