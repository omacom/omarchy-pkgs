#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cli="$package_dir/dell-xps-touchpad-haptics"
daemon_path="$package_dir/dell-xps-touchpad-haptics-daemon"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

make_stub() {
  printf '#!/bin/bash\n%s\n' "$3" >"$1/$2"
  chmod +x "$1/$2"
}

# Build a minimal PATH directory containing only standard tools needed by the CLI,
# without omarchy-restart-trackpad or sudo unless explicitly added per test.
base_bin="$scratch/base-bin"
mkdir -p "$base_bin"
for cmd in basename dirname install sleep grep cat printf mkdir rm mv chmod touch; do
  if cmd_path=$(command -v "$cmd" 2>/dev/null); then
    ln -s "$cmd_path" "$base_bin/$cmd"
  fi
done

# 1. --help / -h and existing get / set behavior
home_dir="$scratch/home"
mkdir -p "$home_dir"

help_out=$(HOME="$home_dir" "$cli" --help)
[[ $help_out == *"get | set <low|mid|high> | reset"* ]] ||
  fail "--help advertises get, set, and reset"
[[ $(HOME="$home_dir" "$cli" -h) == "$help_out" ]] ||
  fail "-h matches --help"
echo "ok - CLI help advertises reset subcommand"

[[ $(HOME="$home_dir" "$cli" get) == "high" ]] ||
  fail "get defaults to high when config is absent"
HOME="$home_dir" PATH="$base_bin" "$cli" set low >/dev/null
[[ $(HOME="$home_dir" "$cli" get) == "low" ]] ||
  fail "set low updates config"
HOME="$home_dir" PATH="$base_bin" "$cli" set mid >/dev/null
[[ $(HOME="$home_dir" "$cli" get) == "mid" ]] ||
  fail "set mid updates config"
HOME="$home_dir" PATH="$base_bin" "$cli" set high >/dev/null
[[ $(HOME="$home_dir" "$cli" get) == "high" ]] ||
  fail "set high updates config"
if HOME="$home_dir" PATH="$base_bin" "$cli" reset extra >/dev/null 2>&1; then
  fail "reset rejects extra arguments"
fi
echo "ok - CLI get/set preserved and reset rejects extra arguments"

# 2. reset performs checked i2c_hid_acpi unbind/rebind directly (even if omarchy-restart-trackpad is on PATH)
fake_driver="$scratch/sys/bus/i2c/drivers/i2c_hid_acpi"
mkdir -p \
  "$fake_driver/i2c-VEN_06CB:00" \
  "$fake_driver/i2c-SYNA32B2:00/0018:06CB:D01D.0001/hidraw/hidraw0" \
  "$fake_driver/i2c-ELAN0000:00/0018:04F3:1234.0002/hidraw/hidraw1"
printf 'HID_ID=0018:000006CB:0000D01D\n' >"$fake_driver/i2c-SYNA32B2:00/0018:06CB:D01D.0001/hidraw/hidraw0/uevent"
printf 'HID_ID=0018:000004F3:00001234\n' >"$fake_driver/i2c-ELAN0000:00/0018:04F3:1234.0002/hidraw/hidraw1/uevent"

: >"$fake_driver/unbind"
: >"$fake_driver/bind"
stub_bin="$scratch/with-restart"
mkdir -p "$stub_bin"
restart_log="$scratch/restart-trackpad.log"
make_stub "$stub_bin" omarchy-restart-trackpad "printf 'called\n' >>\"$restart_log\""
make_stub "$stub_bin" systemctl '[[ $1 == is-active ]] && exit 0; exit 1'

out=$(HOME="$home_dir" PATH="$stub_bin:$base_bin" \
  DELL_XPS_I2C_HID_DRIVER_PATH="$fake_driver" DELL_XPS_RESET_DELAY=0 \
  "$cli" reset)
[[ ! -e $restart_log ]] ||
  fail "reset does not delegate to unchecked omarchy-restart-trackpad"
[[ $out == *"Resetting i2c-VEN_06CB:00"* ]] ||
  fail "reset resets device matched by 06CB name"
[[ $out == *"Resetting i2c-SYNA32B2:00"* ]] ||
  fail "reset resets device matched by child uevent 000006CB"
[[ $out != *"i2c-ELAN0000:00"* ]] ||
  fail "reset skips unrelated i2c_hid_acpi devices"
# The last device written (alphabetically i2c-VEN_06CB:00 after i2c-SYNA32B2:00) is in unbind and bind.
[[ $(<"$fake_driver/unbind") == "i2c-VEN_06CB:00" && $(<"$fake_driver/bind") == "i2c-VEN_06CB:00" ]] ||
  fail "reset writes device name to unbind and bind"
[[ $out == *"dell-xps-touchpad-haptics.service"* && $out == *"journalctl -u dell-xps-touchpad-haptics.service"* ]] ||
  fail "reset logs service reconnection and journal hint when service is active"

make_stub "$stub_bin" systemctl 'exit 3'
out=$(HOME="$home_dir" PATH="$stub_bin:$base_bin" \
  DELL_XPS_I2C_HID_DRIVER_PATH="$fake_driver" DELL_XPS_RESET_DELAY=0 \
  "$cli" reset)
[[ $out == *"Start dell-xps-touchpad-haptics.service"* ]] ||
  fail "reset tells user to start service when inactive"
echo "ok - reset directly unbinds/rebinds Synaptics 06CB devices and reports service state"

no_restart_bin="$scratch/no-restart"
mkdir -p "$no_restart_bin"
make_stub "$no_restart_bin" systemctl '[[ $1 == is-active ]] && exit 0; exit 1'

# 3. reset elevates via sudo when bind/unbind are not user-writable, fails clearly without sudo,
#    and exits non-zero without reporting success when sudo fails on unbind or bind
if (( EUID != 0 )); then
  ro_driver="$scratch/ro-driver"
  mkdir -p "$ro_driver/i2c-VEN_06CB:00"
  : >"$ro_driver/unbind"
  : >"$ro_driver/bind"
  chmod 0444 "$ro_driver/unbind" "$ro_driver/bind"

  err_out=""
  if err_out=$(HOME="$home_dir" PATH="$no_restart_bin:$base_bin" \
    DELL_XPS_I2C_HID_DRIVER_PATH="$ro_driver" DELL_XPS_RESET_DELAY=0 \
    "$cli" reset 2>&1); then
    fail "reset fails when non-root and sudo is unavailable"
  fi
  [[ $err_out == *"sudo"* ]] ||
    fail "reset mentions sudo when elevation is unavailable"

  sudo_bin="$scratch/with-sudo"
  mkdir -p "$sudo_bin"
  sudo_log="$scratch/sudo.log"
  make_stub "$sudo_bin" systemctl 'exit 3'
  make_stub "$sudo_bin" sudo '
    val=$(cat)
    printf "%s -> %s\n" "$val" "$2" >>"'"$sudo_log"'"
  '
  HOME="$home_dir" PATH="$sudo_bin:$base_bin" \
    DELL_XPS_I2C_HID_DRIVER_PATH="$ro_driver" DELL_XPS_RESET_DELAY=0 \
    "$cli" reset >/dev/null
  grep -Fxq "i2c-VEN_06CB:00 -> $ro_driver/unbind" "$sudo_log" ||
    fail "reset uses sudo tee for unbind"
  grep -Fxq "i2c-VEN_06CB:00 -> $ro_driver/bind" "$sudo_log" ||
    fail "reset uses sudo tee for bind"

  sudo_cancel_bin="$scratch/sudo-cancel"
  mkdir -p "$sudo_cancel_bin"
  sudo_cancel_log="$scratch/sudo-cancel.log"
  make_stub "$sudo_cancel_bin" systemctl 'exit 0'
  make_stub "$sudo_cancel_bin" sudo '
    printf "%s\n" "$2" >>"'"$sudo_cancel_log"'"
    exit 1
  '
  err_out=""
  if err_out=$(HOME="$home_dir" PATH="$sudo_cancel_bin:$base_bin" \
    DELL_XPS_I2C_HID_DRIVER_PATH="$ro_driver" DELL_XPS_RESET_DELAY=0 \
    "$cli" reset 2>&1); then
    fail "reset exits non-zero when sudo fails on unbind"
  fi
  [[ $err_out != *"Reset Dell XPS touchpad"* ]] ||
    fail "reset does not report success when sudo fails on unbind"
  [[ $err_out == *"Failed to unbind i2c-VEN_06CB:00"* ]] ||
    fail "reset reports unbind failure when sudo fails"
  [[ $(<"$sudo_cancel_log") == "$ro_driver/unbind" ]] ||
    fail "reset stops before bind when sudo fails on unbind"

  sudo_bind_fail_bin="$scratch/sudo-bind-fail"
  mkdir -p "$sudo_bind_fail_bin"
  sudo_bind_fail_log="$scratch/sudo-bind-fail.log"
  make_stub "$sudo_bind_fail_bin" systemctl 'exit 0'
  make_stub "$sudo_bind_fail_bin" sudo '
    cat >/dev/null
    printf "%s\n" "$2" >>"'"$sudo_bind_fail_log"'"
    if [[ $2 == */bind ]]; then
      exit 1
    fi
    exit 0
  '
  err_out=""
  if err_out=$(HOME="$home_dir" PATH="$sudo_bind_fail_bin:$base_bin" \
    DELL_XPS_I2C_HID_DRIVER_PATH="$ro_driver" DELL_XPS_RESET_DELAY=0 \
    "$cli" reset 2>&1); then
    fail "reset exits non-zero when sudo fails on bind"
  fi
  [[ $err_out != *"Reset Dell XPS touchpad"* ]] ||
    fail "reset does not report success when sudo fails on bind"
  [[ $err_out == *"Failed to rebind i2c-VEN_06CB:00"* ]] ||
    fail "reset reports rebind failure when sudo fails on bind"
  grep -Fxq "$ro_driver/unbind" "$sudo_bind_fail_log" ||
    fail "reset attempted unbind before failing on bind"
  grep -Fxq "$ro_driver/bind" "$sudo_bind_fail_log" ||
    fail "reset attempted bind before failing"

  chmod 0644 "$ro_driver/unbind" "$ro_driver/bind"
  echo "ok - reset elevates with sudo, fails clearly without sudo, and catches sudo failures"
fi

# 4. reset exits non-zero and does not report success when direct unbind or bind writes fail
make_failing_sysfs_target() {
  local target=$1
  if [[ -c /dev/full && -w /dev/full ]]; then
    ln -s /dev/full "$target"
  else
    mkdir -p "$target"
  fi
}

unbind_fail_driver="$scratch/unbind-fail-driver"
mkdir -p "$unbind_fail_driver/i2c-VEN_06CB:00"
make_failing_sysfs_target "$unbind_fail_driver/unbind"
: >"$unbind_fail_driver/bind"
err_out=""
if err_out=$(HOME="$home_dir" PATH="$no_restart_bin:$base_bin" \
  DELL_XPS_I2C_HID_DRIVER_PATH="$unbind_fail_driver" DELL_XPS_RESET_DELAY=0 \
  "$cli" reset 2>&1); then
  fail "reset exits non-zero when direct unbind write fails"
fi
[[ $err_out != *"Reset Dell XPS touchpad"* ]] ||
  fail "reset does not report success when direct unbind write fails"
[[ $err_out == *"Failed to unbind i2c-VEN_06CB:00"* ]] ||
  fail "reset reports unbind failure when direct unbind write fails"
[[ -z $(<"$unbind_fail_driver/bind") ]] ||
  fail "reset stops before bind when direct unbind write fails"

bind_fail_driver="$scratch/bind-fail-driver"
mkdir -p "$bind_fail_driver/i2c-VEN_06CB:00"
: >"$bind_fail_driver/unbind"
make_failing_sysfs_target "$bind_fail_driver/bind"
err_out=""
if err_out=$(HOME="$home_dir" PATH="$no_restart_bin:$base_bin" \
  DELL_XPS_I2C_HID_DRIVER_PATH="$bind_fail_driver" DELL_XPS_RESET_DELAY=0 \
  "$cli" reset 2>&1); then
  fail "reset exits non-zero when direct bind write fails"
fi
[[ $err_out != *"Reset Dell XPS touchpad"* ]] ||
  fail "reset does not report success when direct bind write fails"
[[ $err_out == *"Failed to rebind i2c-VEN_06CB:00"* ]] ||
  fail "reset reports rebind failure when direct bind write fails"
[[ $(<"$bind_fail_driver/unbind") == "i2c-VEN_06CB:00" ]] ||
  fail "reset performed unbind before failing on direct bind write"
echo "ok - reset exits non-zero without reporting success when direct unbind/bind writes fail"

# 5. reset fails clearly when no matching device is found
empty_driver="$scratch/empty-driver"
mkdir -p "$empty_driver/i2c-ELAN0000:00"
: >"$empty_driver/unbind"
: >"$empty_driver/bind"
err_out=""
if err_out=$(HOME="$home_dir" PATH="$no_restart_bin:$base_bin" \
  DELL_XPS_I2C_HID_DRIVER_PATH="$empty_driver" DELL_XPS_RESET_DELAY=0 \
  "$cli" reset 2>&1); then
  fail "reset fails when no 06CB device exists"
fi
[[ $err_out == *"No Synaptics (06CB) touchpad found"* ]] ||
  fail "reset reports missing Synaptics device clearly"
echo "ok - reset fails clearly when no matching device exists"

# 6. Daemon helper and recovery tests
python3 -B - "$daemon_path" "$scratch" <<'PY'
import errno
import importlib.machinery
import importlib.util
import io
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

loader = importlib.machinery.SourceFileLoader("haptics_daemon", sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
daemon = importlib.util.module_from_spec(spec)
loader.exec_module(daemon)

scratch = Path(sys.argv[2])

# 6a. resolve_i2c_hid_device walks up from hidraw sysfs symlink to i2c_hid_acpi parent
sysfs = scratch / "fake-sysfs"
i2c_driver_target = sysfs / "bus/i2c/drivers/i2c_hid_acpi"
hid_driver_target = sysfs / "bus/hid/drivers/hid-multitouch"
usb_driver_target = sysfs / "bus/usb/drivers/usbhid"
i2c_dev_dir = sysfs / "devices/pci0000:00/i2c_designware.1/i2c-1/i2c-VEN_06CB:00"
hid_dev_dir = i2c_dev_dir / "0018:06CB:D01D.0001"
usb_dev_dir = sysfs / "devices/pci0000:00/usb1/1-1/1-1:1.0"
hidraw_class = sysfs / "class/hidraw"
for d in (i2c_driver_target, hid_driver_target, usb_driver_target, hid_dev_dir, usb_dev_dir,
          hidraw_class / "hidraw0", hidraw_class / "hidraw1"):
    d.mkdir(parents=True, exist_ok=True)
(i2c_dev_dir / "driver").symlink_to(i2c_driver_target)
(hid_dev_dir / "driver").symlink_to(hid_driver_target)
(usb_dev_dir / "driver").symlink_to(usb_driver_target)
(hidraw_class / "hidraw0/device").symlink_to(hid_dev_dir)
(hidraw_class / "hidraw1/device").symlink_to(usb_dev_dir)

assert daemon.resolve_i2c_hid_device("/dev/hidraw0", hidraw_sysfs_dir=hidraw_class) == "i2c-VEN_06CB:00"
assert daemon.resolve_i2c_hid_device("/dev/hidraw1", hidraw_sysfs_dir=hidraw_class) is None
assert daemon.resolve_i2c_hid_device("/dev/hidraw99", hidraw_sysfs_dir=hidraw_class) is None

# 6b. Kernel message reading and i2c_hid_acpi error matching
kmsg_file = scratch / "kmsg"
kmsg_file.write_text(
    "6,100,1000000,-;i2c_hid_acpi i2c-VEN_06CB:00: supply vdd not found, using dummy regulator\n"
    "3,101,1100000,-;i2c_hid_acpi i2c-ELAN0000:00: failed to get a report from device: -121\n"
    "3,102,1150000,-;i2c_hid_acpi i2c-VEN_06CB:001: failed to get a report from device: -121\n"
    " DEVICE=+i2c:i2c-VEN_06CB:00\n"
    "3,103,1200000,-;i2c_hid_acpi i2c-VEN_06CB:00: failed to get a report from device: -121\n",
    encoding="utf-8",
)
messages = daemon.read_kernel_messages(kmsg_file)
err = daemon.find_i2c_hid_init_error("i2c-VEN_06CB:00", messages=messages)
assert err == "i2c_hid_acpi i2c-VEN_06CB:00: failed to get a report from device: -121", err
assert daemon.find_i2c_hid_init_error("i2c-OTHER:00", messages=messages) is None
assert daemon.read_kernel_messages(scratch / "missing-kmsg") == []

for sample in (
    "i2c_hid_acpi i2c-VEN_06CB:00: failed to reset device: -61",
    "i2c_hid_acpi i2c-VEN_06CB:00: failed to change power setting.",
    "i2c_hid_acpi i2c-VEN_06CB:00: failed to retrieve report from device: -121",
):
    assert daemon.find_i2c_hid_init_error("i2c-VEN_06CB:00", messages=[sample]) == sample

clean_messages = [
    "6,100,1000000,-;i2c_hid_acpi i2c-VEN_06CB:00: supply vdd not found",
    "3,101,1100000,-;i2c_hid_acpi i2c-ELAN0000:00: failed to get a report from device: -121",
]
assert daemon.find_i2c_hid_init_error("i2c-VEN_06CB:00", messages=clean_messages) is None

# 6c. Clean boot persists a per-boot check marker before probing so a subsequent
# service restart does not mistake write-only HIDIOCGFEATURE -121 logs for a boot
# failure. Changing boot_id invalidates a stale marker.
driver_dir = scratch / "daemon-driver"
driver_dir.mkdir()
unbind_file = driver_dir / "unbind"
bind_file = driver_dir / "bind"
unbind_file.write_text("", encoding="utf-8")
bind_file.write_text("", encoding="utf-8")

boot_id_file = scratch / "boot_id"
boot_id_file.write_text("boot-1111\n", encoding="utf-8")

clean_run_dir = scratch / "run-dir-clean"
clean_marker = clean_run_dir / daemon.BOOT_CHECK_MARKER_NAME

with mock.patch.object(daemon, "BOOT_ID_PATH", boot_id_file):
    daemon.STATE["boot_check_done"] = False
    daemon.STATE["startup_probe_done"] = False
    assert daemon.recover_if_boot_init_failed(
        "/dev/hidraw0",
        hidraw_sysfs_dir=hidraw_class,
        messages=clean_messages,
        driver_dir=driver_dir,
        marker_path=clean_marker,
        delay=0,
    ) is False
    assert clean_marker.exists()
    marker_text = clean_marker.read_text(encoding="utf-8")
    assert "boot_id=boot-1111" in marker_text, marker_text
    assert "status=clean" in marker_text, marker_text
    assert unbind_file.read_text(encoding="utf-8") == ""

    # Simulated service restart in the same boot after write-only HIDIOCGFEATURE
    # emitted the -121 kernel log line: must NOT reset or log a false warning.
    daemon.STATE["boot_check_done"] = False
    daemon.STATE["startup_probe_done"] = False
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert daemon.recover_if_boot_init_failed(
            "/dev/hidraw0",
            hidraw_sysfs_dir=hidraw_class,
            messages=messages,
            driver_dir=driver_dir,
            marker_path=clean_marker,
            delay=0,
        ) is False
    assert unbind_file.read_text(encoding="utf-8") == ""
    assert bind_file.read_text(encoding="utf-8") == ""
    assert buf.getvalue() == "", buf.getvalue()

    # On a new boot (different boot_id), a stale marker does not suppress checks.
    boot_id_file.write_text("boot-2222\n", encoding="utf-8")
    daemon.STATE["boot_check_done"] = False
    daemon.STATE["startup_probe_done"] = False
    assert daemon.boot_check_already_done(clean_marker) is False

# 6d. Error boot resets once (closing fds before rebind), persists marker,
# and neither the same process nor a restarted daemon resets again in the same boot.
error_run_dir = scratch / "run-dir-error"
error_marker = error_run_dir / daemon.BOOT_CHECK_MARKER_NAME
events = []

def fake_close_fds():
    events.append("close_fds")

orig_rebind = daemon.rebind_i2c_hid_device

def tracked_rebind(*args, **kwargs):
    events.append("rebind")
    return orig_rebind(*args, **kwargs)

with mock.patch.object(daemon, "BOOT_ID_PATH", boot_id_file):
    daemon.STATE["boot_check_done"] = False
    daemon.STATE["startup_probe_done"] = False
    buf = io.StringIO()
    with redirect_stdout(buf), mock.patch.object(daemon, "rebind_i2c_hid_device", side_effect=tracked_rebind):
        recovered = daemon.recover_if_boot_init_failed(
            "/dev/hidraw0",
            close_fds=fake_close_fds,
            hidraw_sysfs_dir=hidraw_class,
            messages=messages,
            driver_dir=driver_dir,
            marker_path=error_marker,
            delay=0,
        )
    assert recovered is True
    assert events == ["close_fds", "rebind"], f"expected fds closed before rebind, got {events}"
    assert unbind_file.read_text(encoding="utf-8").strip() == "i2c-VEN_06CB:00"
    assert bind_file.read_text(encoding="utf-8").strip() == "i2c-VEN_06CB:00"
    assert error_marker.exists()
    assert "status=reset-attempted" in error_marker.read_text(encoding="utf-8")
    assert "i2c-VEN_06CB:00" in buf.getvalue()
    assert "failed to get a report from device: -121" in buf.getvalue()

    # Same-process second check does not rebind again.
    unbind_file.write_text("", encoding="utf-8")
    bind_file.write_text("", encoding="utf-8")
    assert daemon.recover_if_boot_init_failed(
        "/dev/hidraw0",
        hidraw_sysfs_dir=hidraw_class,
        messages=messages,
        driver_dir=driver_dir,
        marker_path=error_marker,
        delay=0,
    ) is False
    assert unbind_file.read_text(encoding="utf-8") == ""

    # Simulated second daemon startup in same boot (reset in-memory flags, keep marker file).
    daemon.STATE["boot_check_done"] = False
    daemon.STATE["startup_probe_done"] = False
    assert daemon.recover_if_boot_init_failed(
        "/dev/hidraw0",
        hidraw_sysfs_dir=hidraw_class,
        messages=messages,
        driver_dir=driver_dir,
        marker_path=error_marker,
        delay=0,
    ) is False
    assert unbind_file.read_text(encoding="utf-8") == ""

# 6e. End-to-end main() test: clean startup on write-only firmware probes
# HIDIOCGFEATURE (emitting -121 to kmsg), then restarting the daemon in the
# same boot does NOT trigger a false boot-error reset.
wo_run_dir = scratch / "run-dir-writeonly-restart"
wo_kmsg = scratch / "kmsg-writeonly"
wo_kmsg.write_text(
    "6,100,1000000,-;i2c_hid_acpi i2c-VEN_06CB:00: supply vdd not found, using dummy regulator\n",
    encoding="utf-8",
)
unbind_file.write_text("", encoding="utf-8")
bind_file.write_text("", encoding="utf-8")
daemon.STATE["intensity"] = 100
daemon.STATE["report"] = b"\x37\x64"

def write_only_ioctl(fd, req, arg, mutate=False):
    if req == daemon.HIDIOCGFEATURE(2):
        with wo_kmsg.open("a", encoding="utf-8") as f:
            f.write("3,200,2000000,-;i2c_hid_acpi i2c-VEN_06CB:00: failed to get a report from device: -121\n")
        raise OSError(getattr(errno, "EREMOTEIO", 121), "Remote I/O error")
    return 0

orig_close = os.close

def run_write_only_daemon(kmsg_target, run_dir_target):
    opens = 0

    def fake_open():
        nonlocal opens
        opens += 1
        return "/dev/hidraw0", "/dev/input/event5", 300 + opens, 400 + opens

    def fake_close(fd):
        if fd < 300:
            orig_close(fd)

    out_buf = io.StringIO()
    with mock.patch.dict(
        os.environ,
        {
            "DELL_XPS_TOUCHPAD_HAPTICS_RUN_DIR": str(run_dir_target),
            "DELL_XPS_I2C_HID_DRIVER_PATH": str(driver_dir),
            "DELL_XPS_TOUCHPAD_HAPTICS_KMSG": str(kmsg_target),
        },
        clear=False,
    ), mock.patch.object(daemon, "HIDRAW_SYSFS_DIR", hidraw_class), \
       mock.patch.object(daemon, "BOOT_ID_PATH", boot_id_file), \
       mock.patch.object(daemon, "RESET_REBIND_DELAY", 0), \
       mock.patch.object(daemon, "refresh_intensity"), \
       mock.patch.object(daemon, "open_device_pair", side_effect=fake_open), \
       mock.patch.object(daemon.fcntl, "ioctl", side_effect=write_only_ioctl), \
       mock.patch.object(daemon.os, "close", side_effect=fake_close), \
       mock.patch.object(daemon.time, "sleep"), \
       mock.patch.object(daemon.select, "select", side_effect=KeyboardInterrupt):
        with redirect_stdout(out_buf):
            daemon.main()
    return opens, out_buf.getvalue()

daemon.STATE["boot_check_done"] = False
daemon.STATE["startup_probe_done"] = False
daemon.STATE["readback_supported"] = None
opens1, out1 = run_write_only_daemon(wo_kmsg, wo_run_dir)
assert opens1 == 1, opens1
assert unbind_file.read_text(encoding="utf-8") == ""
assert bind_file.read_text(encoding="utf-8") == ""
assert "readback=unsupported" in out1, out1
assert "failed to get a report from device: -121" in wo_kmsg.read_text(encoding="utf-8")
assert (wo_run_dir / daemon.BOOT_CHECK_MARKER_NAME).exists()

# Simulated service restart in the same boot after HIDIOCGFEATURE logged -121.
daemon.STATE["boot_check_done"] = False
daemon.STATE["startup_probe_done"] = False
daemon.STATE["readback_supported"] = None
opens2, out2 = run_write_only_daemon(wo_kmsg, wo_run_dir)
assert opens2 == 1, f"restart must not trigger a reset/reconnect, got {opens2} opens"
assert unbind_file.read_text(encoding="utf-8") == ""
assert bind_file.read_text(encoding="utf-8") == ""
assert "attempting one-shot unbind/rebind recovery" not in out2, out2
assert "readback=unsupported" in out2, out2

# 6f. main() inspects kmsg BEFORE apply_current_report(), rebinds once, reconnects, then applies.
marker2_dir = scratch / "run-dir-main"
unbind_file.write_text("", encoding="utf-8")
bind_file.write_text("", encoding="utf-8")
daemon.STATE["boot_check_done"] = False
daemon.STATE["startup_probe_done"] = False
daemon.STATE["readback_supported"] = None

open_calls = 0
closed_fds = []
call_order = []

def fake_open_pair():
    global open_calls
    open_calls += 1
    call_order.append(f"open:{open_calls}")
    return "/dev/hidraw0", "/dev/input/event5", 100 + open_calls, 200 + open_calls

def fake_close(fd):
    if fd >= 100:
        closed_fds.append(fd)
    else:
        orig_close(fd)

def fake_apply(hidraw_fd, set_req, get_req, reason):
    call_order.append(f"apply:{hidraw_fd}:{reason}")
    return True

with mock.patch.dict(
    os.environ,
    {
        "DELL_XPS_TOUCHPAD_HAPTICS_RUN_DIR": str(marker2_dir),
        "DELL_XPS_I2C_HID_DRIVER_PATH": str(driver_dir),
        "DELL_XPS_TOUCHPAD_HAPTICS_KMSG": str(kmsg_file),
    },
    clear=False,
), mock.patch.object(daemon, "HIDRAW_SYSFS_DIR", hidraw_class), \
   mock.patch.object(daemon, "BOOT_ID_PATH", boot_id_file), \
   mock.patch.object(daemon, "RESET_REBIND_DELAY", 0), \
   mock.patch.object(daemon, "refresh_intensity"), \
   mock.patch.object(daemon, "open_device_pair", side_effect=fake_open_pair), \
   mock.patch.object(daemon, "apply_current_report", side_effect=fake_apply), \
   mock.patch.object(daemon.os, "close", side_effect=fake_close), \
   mock.patch.object(daemon.time, "sleep"), \
   mock.patch.object(daemon.select, "select", side_effect=KeyboardInterrupt):
    with redirect_stdout(io.StringIO()):
        daemon.main()

assert call_order == ["open:1", "open:2", "apply:102:startup"], call_order
assert unbind_file.read_text(encoding="utf-8").strip() == "i2c-VEN_06CB:00"
assert bind_file.read_text(encoding="utf-8").strip() == "i2c-VEN_06CB:00"
assert (marker2_dir / daemon.BOOT_CHECK_MARKER_NAME).exists()
assert set(closed_fds) == {101, 201, 102, 202}, closed_fds

# 6g. Write-only readback logs actionable hint mentioning dell-xps-touchpad-haptics reset
daemon.STATE["readback_supported"] = None
daemon.STATE["intensity"] = 100
daemon.STATE["report"] = b"\x37\x64"

def fake_ioctl(fd, req, arg, mutate=False):
    if req == daemon.HIDIOCGFEATURE(2):
        raise OSError(getattr(errno, "EREMOTEIO", 121), "Remote I/O error")
    return 0

buf = io.StringIO()
with redirect_stdout(buf), mock.patch.object(daemon.fcntl, "ioctl", side_effect=fake_ioctl):
    assert daemon.apply_current_report(0, daemon.HIDIOCSFEATURE(2), daemon.HIDIOCGFEATURE(2), "startup") is True

output = buf.getvalue()
assert "continuing in write-only mode" in output, output
assert "readback=unsupported" in output, output
assert "dell-xps-touchpad-haptics reset" in output, output
assert "omarchy-restart-trackpad" in output, output
PY
echo "ok - daemon sysfs resolution, kmsg error detection, one-shot recovery, and write-only hints pass"
