#!/usr/bin/env python3
"""Compile the prepared WMI driver's RSOC path against scripted firmware replies."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile

kernel = Path(sys.argv[1])
source = (kernel / 'drivers/platform/x86/asus-wmi.c').read_text()
header = (kernel / 'include/linux/platform_data/x86/asus-wmi.h').read_text()

def function(text, name):
    start = re.search(r'^static (?:inline )?\w+ ' + name + r'\([^;]+?\)\n\{', text, re.M)
    assert start, name
    return text[start.start():text.index('\n}', start.end()) + 2]

constants = '\n'.join(re.findall(
    r'^#define\s+ASUS_WMI_(?:METHODID_(?:DSTS|DCTS|DEVS)|DEVID_RSOC|DSTS_PRESENCE_BIT|UNSUPPORTED_METHOD)\s+[^\n]+', header, re.M))
functions = [function(header, 'asus_wmi_proart_n1x')]
functions += [function(source, name) for name in (
    'asus_wmi_p16_extended_rsoc', 'asus_wmi_evaluate_method3',
    'asus_wmi_battery_add', 'asus_wmi_battery_init', 'charge_control_end_threshold_show',
    'charge_control_end_threshold_store')]
program = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <sys/types.h>
typedef uint32_t u32;
typedef size_t acpi_size;
typedef int acpi_status;
#define ACPI_TYPE_INTEGER 1
#define ACPI_TYPE_BUFFER 2
#define ACPI_ALLOCATE_BUFFER 0
#define ACPI_FAILURE(status) ((status) != 0)
#define kfree free
#define pr_debug(...) ((void)0)
#define pr_err(...) ((void)0)
#define CONFIG_ARM64 1
#define IS_ENABLED(config) config
#define DMI_SYS_VENDOR 1
#define DMI_PRODUCT_NAME 2
struct acpi_buffer { size_t length; void *pointer; };
struct bios_args { u32 arg0, arg1, arg2; };
union acpi_object {
  unsigned type;
  struct { unsigned type; uint64_t value; } integer;
  struct { unsigned type, length; unsigned char *pointer; } buffer;
};
static const char *product, *vendor = "ASUS";
static unsigned kind, length, writes, reads, files, hooks;
static bool null_buffer, write_buffer;
static int create_error, write_error, write_result = 1;
static u32 last_write, reply;
static unsigned char payload[9];
static bool dmi_match(int key, const char *value) {
  return !strcmp(key == DMI_PRODUCT_NAME ? product : vendor, value);
}
static u32 get_unaligned_le32(const unsigned char *p) {
  return (u32)p[0] | (u32)p[1] << 8 | (u32)p[2] << 16 | (u32)p[3] << 24;
}
static acpi_status asus_wmi_evaluate_method_locked(u32 id, struct acpi_buffer *in,
                                                   struct acpi_buffer *out) {
  const struct bios_args *args = in->pointer;
  bool write = id == 0x53564544;
  unsigned reply_kind = write ? (write_buffer ? ACPI_TYPE_BUFFER : ACPI_TYPE_INTEGER) : kind;
  u32 response = write ? (u32)write_result : reply;
  if (write) {
    ++writes; last_write = args->arg1;
    if (write_error) return write_error;
  } else {
    ++reads;
  }
  union acpi_object *obj = calloc(1, sizeof(*obj));
  assert(obj);
  obj->type = reply_kind;
  if (reply_kind == ACPI_TYPE_INTEGER) {
    obj->integer.value = response;
  } else {
    for (unsigned i = 0; i < 4; ++i)
      payload[i + 1] = response >> (8 * i);
    memset(payload + 5, 0xff, 4);
    obj->buffer.length = write ? 8 : length;
    obj->buffer.pointer = null_buffer ? NULL : payload + 1;
  }
  out->pointer = obj;
  return 0;
}
struct device { int dummy; };
struct device_attribute { int dummy; };
struct power_supply_desc { const char *name; };
struct power_supply { struct device dev; struct power_supply_desc *desc; };
struct acpi_battery_hook { int dummy; };
struct asus_wmi { bool battery_rsoc_available; };
static int charge_end_threshold;
static struct device_attribute dev_attr_charge_control_end_threshold;
static struct acpi_battery_hook battery_hook;
static struct power_supply_desc desc = { .name = "BAT0" };
static struct power_supply battery = { .desc = &desc };
static int device_create_file(struct device *device, struct device_attribute *attr) {
  (void)device; (void)attr;
  if (!create_error) ++files;
  return create_error;
}
static void device_remove_file(struct device *device, struct device_attribute *attr) {
  (void)device; (void)attr;
  --files;
}
static void acpi_battery_hook_register(struct acpi_battery_hook *hook);
static bool asus_wmi_dev_is_present(struct asus_wmi *asus, u32 dev);
static int asus_wmi_set_devstate(u32 dev, u32 value, int *out);
static int kstrtouint(const char *buf, int base, int *out) {
  *out = strtol(buf, NULL, base); return 0;
}
#define sysfs_emit sprintf
'''
program += constants + '\n' + '\n'.join(functions)
program += r'''
static int asus_wmi_set_devstate(u32 dev, u32 value, int *out) {
  u32 response = 0;
  int status = asus_wmi_evaluate_method3(ASUS_WMI_METHODID_DEVS, dev, value, 0, &response);
  *out = response;
  return status;
}
static bool asus_wmi_dev_is_present(struct asus_wmi *asus, u32 dev) {
  u32 value;
  (void)asus;
  return !asus_wmi_evaluate_method3(ASUS_WMI_METHODID_DSTS, dev, 0, 0, &value) &&
         (value & ASUS_WMI_DSTS_PRESENCE_BIT);
}
static void acpi_battery_hook_register(struct acpi_battery_hook *hook) {
  ++hooks;
  assert(!asus_wmi_battery_add(&battery, hook));
}
static void expect_init(const char *model, unsigned type, unsigned len, bool supported,
                        bool preserve) {
  struct asus_wmi asus;
  char text[16];
  product = model; kind = type; length = len; writes = hooks = files = reads = 0;
  charge_end_threshold = 66;
  asus_wmi_battery_init(&asus);
  assert(reads == 1 && asus.battery_rsoc_available == supported);
  assert(hooks == supported && files == supported);
  assert(writes == (supported && !preserve));
  if (!supported) {
    assert(charge_end_threshold == 66);
    return;
  }
  ssize_t rv = charge_control_end_threshold_show(NULL, NULL, text);
  if (preserve) {
    assert(rv == -ENODATA && writes == 0);
  } else {
    assert(rv == 4 && !strcmp(text, "100\n") && last_write == 100);
  }
  assert(charge_control_end_threshold_store(NULL, NULL, "80", 2) == 2);
  assert(writes == (preserve ? 1 : 2) && last_write == 80);
  assert(charge_control_end_threshold_show(NULL, NULL, text) == 3 && !strcmp(text, "80\n"));
  write_result = 0;
  assert(charge_control_end_threshold_store(NULL, NULL, "70", 2) == -EIO);
  assert(charge_control_end_threshold_show(NULL, NULL, text) == 3 && !strcmp(text, "80\n"));
  write_result = 1;
  if (preserve) {
    write_buffer = true;
    assert(charge_control_end_threshold_store(NULL, NULL, "70", 2) == -EIO);
    write_buffer = false;
    unsigned before = writes;
    device_remove_file(&battery.dev, &dev_attr_charge_control_end_threshold);
    assert(!asus_wmi_battery_add(&battery, &battery_hook));
    assert(writes == before && files == 1);
    assert(charge_control_end_threshold_show(NULL, NULL, text) == 3 && !strcmp(text, "80\n"));
  }
}
int main(void) {
  const char *p16 = "ProArt P16 H7607BA", *p14 = "ProArt P14 H7407BA";
  u32 value;
  reply = ASUS_WMI_DSTS_PRESENCE_BIT | 5;
  expect_init(p16, ACPI_TYPE_BUFFER, 8, true, true);
  expect_init(p16, ACPI_TYPE_INTEGER, 0, true, true);
  expect_init(p14, ACPI_TYPE_INTEGER, 0, true, true);
  expect_init(p14, ACPI_TYPE_BUFFER, 8, false, true);
  expect_init(p16, ACPI_TYPE_BUFFER, 4, false, true);
  expect_init(p16, ACPI_TYPE_BUFFER, 9, false, true);
  null_buffer = true;
  expect_init(p16, ACPI_TYPE_BUFFER, 8, false, true);
  null_buffer = false;
  expect_init("Other ASUS", ACPI_TYPE_BUFFER, 8, false, false);
  expect_init("Other ASUS", ACPI_TYPE_INTEGER, 0, true, false);
  vendor = "Other vendor";
  expect_init(p14, ACPI_TYPE_INTEGER, 0, true, false);
  vendor = "ASUS";
  product = p16; kind = ACPI_TYPE_BUFFER; length = 8;
  assert(!asus_wmi_evaluate_method3(ASUS_WMI_METHODID_DSTS, ASUS_WMI_DEVID_RSOC, 0, 0, &value));
  assert(value == reply);
  assert(!asus_wmi_evaluate_method3(ASUS_WMI_METHODID_DSTS, ASUS_WMI_DEVID_RSOC + 1, 0, 0, &value));
  assert(value == 0);
  assert(!asus_wmi_evaluate_method3(ASUS_WMI_METHODID_DCTS, ASUS_WMI_DEVID_RSOC, 0, 0, &value));
  assert(value == 0);
  write_buffer = true;
  assert(!asus_wmi_evaluate_method3(ASUS_WMI_METHODID_DEVS, ASUS_WMI_DEVID_RSOC, 0, 0, &value));
  assert(value == 0);
  write_buffer = false;
  reply = ASUS_WMI_UNSUPPORTED_METHOD;
  expect_init(p16, ACPI_TYPE_BUFFER, 8, false, true);
  expect_init(p14, ACPI_TYPE_INTEGER, 0, false, true);
  reply = 0;
  expect_init(p14, ACPI_TYPE_INTEGER, 0, false, true);
  product = p14; create_error = -ENOMEM;
  assert(asus_wmi_battery_add(&battery, &battery_hook) == -ENOMEM && !writes && !files);
  puts("PASS RSOC: P16 integer/buffer, P14 integer/unknown buffer, unchanged non-ProArt, no probe writes, explicit write/results");
}
'''
with tempfile.TemporaryDirectory() as tmp:
    src = Path(tmp) / 'rsoc.c'
    executable = src.with_suffix('')
    src.write_text(program)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter',
                    '-fsanitize=address,undefined', str(src), '-o', str(executable)], check=True)
    subprocess.run([executable], check=True)
