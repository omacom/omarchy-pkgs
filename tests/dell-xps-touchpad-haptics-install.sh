#!/bin/bash
# shellcheck disable=SC2030,SC2031
set -Eeuo pipefail

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
INSTALL_SCRIPT="$REPO_ROOT/pkgbuilds/dell-xps-touchpad-haptics/dell-xps-touchpad-haptics.install"
TEST_ROOT=$(mktemp -d)
current_case="setup"
trap 'rm -rf "$TEST_ROOT"' EXIT
trap 'echo "not ok - ${current_case} (line ${LINENO})" >&2' ERR

# shellcheck source=/dev/null
source "$INSTALL_SCRIPT"

home="$TEST_ROOT/home"
config_dir="$home/.config/omarchy"
config_path="$config_dir/dell-haptic.conf"
protected_file="$TEST_ROOT/protected"
runuser_call="$TEST_ROOT/runuser-call"
chown_call="$TEST_ROOT/chown-call"
runuser_stub="$TEST_ROOT/runuser"
mkdir -p "$config_dir"
printf 'must remain unchanged\n' >"$protected_file"
ln -s "$protected_file" "$config_path"

chown() {
  printf '%s\n' "$*" >>"$chown_call"
}

_ensure_user_config test-user "$home"
[[ ! -e $chown_call ]]
[[ ! -e $runuser_call ]]
[[ $(cat "$protected_file") == 'must remain unchanged' ]]

rm "$config_path"
printf '%s\n' \
  '#!/bin/bash' \
  'set -euo pipefail' \
  '[[ $1 == --user && $2 == test-user && $3 == -- && $4 == /usr/bin/env ]]' \
  '[[ $5 == "HOME=$EXPECTED_HOME" && $6 == USER=test-user && $7 == LOGNAME=test-user ]]' \
  '[[ $8 == /usr/bin/dell-xps-touchpad-haptics && $9 == set && ${10} == high ]]' \
  'printf "%s\n" "$*" >>"$RUNUSER_CALL"' \
  'printf "INTENSITY=100\n" >"$EXPECTED_CONFIG"' >"$runuser_stub"
chmod +x "$runuser_stub"
export EXPECTED_HOME="$home"
export EXPECTED_CONFIG="$config_path"
export RUNUSER_CALL="$runuser_call"
_runuser_path="$runuser_stub"

_ensure_user_config test-user "$home"
[[ ! -e $chown_call ]]
[[ -f $config_path && ! -L $config_path ]]
[[ $(cat "$config_path") == 'INTENSITY=100' ]]
grep -q '^--user test-user -- /usr/bin/env ' "$runuser_call"

runtime_calls="$TEST_ROOT/runtime-calls"
_in_chroot() { return 0; }
systemctl() { printf 'systemctl %s\n' "$*" >>"$runtime_calls"; }
udevadm() { printf 'udevadm %s\n' "$*" >>"$runtime_calls"; }
omarchy-restart-trackpad() { printf 'restart-trackpad\n' >>"$runtime_calls"; }

_reload_runtime_state
_reset_trackpad
start_output=$(_start_service_if_possible)
[[ ! -e $runtime_calls ]]
[[ $start_output == *"will start on next boot"* ]]

make_stub() {
  printf '#!/bin/bash\n%s\n' "$3" >"$1/$2"
  chmod +x "$1/$2"
}

assert_no_match() {
  local pattern=$1 file=$2 rc=0
  [[ -f $file ]] || { printf 'missing log: %s\n' "$file" >&2; return 1; }
  grep -Eq "$pattern" "$file" || rc=$?
  (( rc == 1 )) || { printf 'unexpected match or grep error (rc=%d) for %s in %s\n' "$rc" "$pattern" "$file" >&2; return 1; }
}

setup_env() {
  work="$TEST_ROOT/$1"; bin="$work/bin"; calls="$work/calls"
  mkdir -p "$bin" "$work/units" "$work/etc"
  touch "$work/units/dell-xps-touchpad-haptics.service"
  make_stub "$bin" systemctl "printf 'systemctl %s\n' \"\$*\" >>\"$calls\""
  make_stub "$bin" udevadm "printf 'udevadm %s\n' \"\$*\" >>\"$calls\""
  make_stub "$bin" omarchy-restart-trackpad "printf 'restart-trackpad\n' >>\"$calls\""
  make_stub "$bin" runuser "printf 'runuser %s\n' \"\$*\" >>\"$calls\""
}

run_install() {
  local fn=$1 systemd_dir=$2
  (
    set +Eeuo pipefail
    trap - ERR
    unset -f _in_chroot systemctl udevadm omarchy-restart-trackpad chown
    export PATH="$bin:/usr/bin:/bin"
    # shellcheck source=/dev/null
    source "$INSTALL_SCRIPT"
    _env_path="$work/etc/dell-xps-touchpad-haptics.env"
    _legacy_env_path="$work/etc/omarchy-dell-haptic-touchpad.env"
    _legacy_override_dir="$work/etc/legacy.d"
    _service_unit_dir="$work/units"
    _systemd_runtime_dir="$systemd_dir"
    _udev_control_socket="$work/no-udev"
    _runuser_path="$bin/runuser"
    "$fn"
  )
}

run_case() { current_case=$1; shift; "$@"; echo "ok - $current_case"; }

case_chroot_and_offline_no_user() {
  setup_env chroot-no-user
  # shellcheck disable=SC2016
  make_stub "$bin" systemd-detect-virt '[[ ${1:-} == -r ]] && exit 0; exit 1'
  make_stub "$bin" getent 'printf "root:x:0:0:root:/root:/bin/bash\nnobody:x:65534:65534:Nobody:/:/usr/bin/nologin\n"'
  make_stub "$bin" logname "printf 'logname\n' >>\"$calls\"; echo hostuser"
  make_stub "$bin" loginctl "printf 'loginctl\n' >>\"$calls\"; echo '1000 hostuser seat0 active'"

  local out
  out=$(unset OMARCHY_HAPTIC_USER OMARCHY_INSTALL_USER SUDO_USER; run_install post_install "$work/run-systemd" 2>"$work/stderr")
  [[ $out == *"will start on next boot"* ]]
  grep -Fq "No desktop user found yet" "$work/stderr"
  grep -Fxq "systemctl enable dell-xps-touchpad-haptics.service" "$calls"
  assert_no_match "^(systemctl (daemon-reload|restart)|udevadm|restart-trackpad|runuser|logname|loginctl)" "$calls"
  [[ ! -e $work/etc/dell-xps-touchpad-haptics.env ]]

  # Upgrade with orphaned existing home dir (deleted account) clears HOME and preserves trailing-newline-less DEBUG.
  mkdir -p "$work/home/orphaned"
  printf 'DELL_XPS_TOUCHPAD_HAPTICS_HOME=%s/home/orphaned\nDELL_XPS_TOUCHPAD_HAPTICS_DEBUG=1' "$work" >"$work/etc/dell-xps-touchpad-haptics.env"
  (unset OMARCHY_HAPTIC_USER OMARCHY_INSTALL_USER SUDO_USER; run_install post_upgrade "$work/missing-systemd") >/dev/null 2>&1
  assert_no_match "^DELL_XPS_TOUCHPAD_HAPTICS_HOME=" "$work/etc/dell-xps-touchpad-haptics.env"
  grep -Fxq "DELL_XPS_TOUCHPAD_HAPTICS_DEBUG=1" "$work/etc/dell-xps-touchpad-haptics.env"
}

case_candidate_fallthrough() {
  setup_env fallthrough
  local user_home="$work/home/alice"
  mkdir -p "$work/run-systemd" "$user_home"
  make_stub "$bin" systemd-detect-virt 'exit 0'
  make_stub "$bin" getent "case \${2:-} in
    alice) printf 'alice:x:1001:1001:Alice:%s:/bin/bash\n' \"$user_home\" ;;
    stale) printf 'stale:x:1000:1000:Stale:%s/missing:/bin/bash\n' \"$work\" ;;
    \"\") printf 'root:x:0:0:root:/root:/bin/bash\nstale:x:1000:1000:Stale:%s/missing:/bin/bash\nalice:x:1001:1001:Alice:%s:/bin/bash\n' \"$work\" \"$user_home\" ;;
    *) exit 2 ;;
  esac"
  make_stub "$bin" runuser "printf 'runuser %s\n' \"\$*\" >>\"$calls\"; mkdir -p \"$user_home/.config/omarchy\"; printf 'INTENSITY=100\n' >\"$user_home/.config/omarchy/dell-haptic.conf\""

  # Ghost OMARCHY_INSTALL_USER and first passwd entry with missing home fall through to alice.
  (export OMARCHY_INSTALL_USER=ghost; unset OMARCHY_HAPTIC_USER SUDO_USER; run_install post_install "$work/run-systemd") >/dev/null 2>&1
  grep -Fxq "DELL_XPS_TOUCHPAD_HAPTICS_HOME=$user_home" "$work/etc/dell-xps-touchpad-haptics.env"
  grep -Fxq "INTENSITY=100" "$user_home/.config/omarchy/dell-haptic.conf"
  grep -Fxq "systemctl enable dell-xps-touchpad-haptics.service" "$calls"
  assert_no_match "^(systemctl (daemon-reload|restart)|restart-trackpad)" "$calls"
}

case_live_install_and_remove() {
  setup_env live
  local user_home="$work/home/alice"
  mkdir -p "$work/run-systemd" "$user_home"
  make_stub "$bin" systemd-detect-virt 'exit 1'
  make_stub "$bin" getent "if [[ \${2:-} == alice ]]; then printf 'alice:x:1000:1000:Alice:%s:/bin/bash\n' \"$user_home\"; else printf 'root:x:0:0:root:/root:/bin/bash\nalice:x:1000:1000:Alice:%s:/bin/bash\n' \"$user_home\"; fi"
  make_stub "$bin" logname 'exit 1'
  make_stub "$bin" loginctl 'exit 1'
  make_stub "$bin" runuser "printf 'runuser %s\n' \"\$*\" >>\"$calls\"; mkdir -p \"$user_home/.config/omarchy\"; printf 'INTENSITY=100\n' >\"$user_home/.config/omarchy/dell-haptic.conf\""

  (unset OMARCHY_HAPTIC_USER OMARCHY_INSTALL_USER SUDO_USER; run_install post_install "$work/run-systemd") >/dev/null 2>&1
  grep -Fxq "DELL_XPS_TOUCHPAD_HAPTICS_HOME=$user_home" "$work/etc/dell-xps-touchpad-haptics.env"
  grep -Fxq "systemctl daemon-reload" "$calls"
  grep -Fxq "systemctl enable dell-xps-touchpad-haptics.service" "$calls"
  grep -Fxq "systemctl restart dell-xps-touchpad-haptics.service" "$calls"
  grep -Fxq "restart-trackpad" "$calls"

  # Live removal disables, stops, removes env, and reloads systemd.
  : >"$calls"
  run_install pre_remove "$work/run-systemd"
  run_install post_remove "$work/run-systemd"
  grep -Fxq "systemctl disable dell-xps-touchpad-haptics.service" "$calls"
  grep -Fxq "systemctl stop dell-xps-touchpad-haptics.service" "$calls"
  grep -Fxq "systemctl daemon-reload" "$calls"
  [[ ! -e $work/etc/dell-xps-touchpad-haptics.env ]]

  # Chroot removal disables without stopping or reloading systemd.
  : >"$calls"
  touch "$work/etc/dell-xps-touchpad-haptics.env"
  make_stub "$bin" systemd-detect-virt 'exit 0'
  run_install pre_remove "$work/run-systemd"
  run_install post_remove "$work/run-systemd"
  grep -Fxq "systemctl disable dell-xps-touchpad-haptics.service" "$calls"
  assert_no_match "^systemctl (stop|daemon-reload)" "$calls"
  [[ ! -e $work/etc/dell-xps-touchpad-haptics.env ]]
}

case_write_env_file_atomic() {
  setup_env write-env
  printf 'DELL_XPS_TOUCHPAD_HAPTICS_HOME=/home/original\n' >"$work/etc/dell-xps-touchpad-haptics.env"
  local rc=0
  (
    set +Eeuo pipefail
    trap - ERR
    unset -f _in_chroot systemctl udevadm omarchy-restart-trackpad chown
    # shellcheck source=/dev/null
    source "$INSTALL_SCRIPT"
    _env_path="$work/etc/dell-xps-touchpad-haptics.env"
    # shellcheck disable=SC2329
    printf() { return 17; }
    _write_env_file /home/new ""
  ) || rc=$?
  (( rc == 17 ))
  grep -Fxq "DELL_XPS_TOUCHPAD_HAPTICS_HOME=/home/original" "$work/etc/dell-xps-touchpad-haptics.env"
  if compgen -G "$work/etc/dell-xps-touchpad-haptics.env.*" >/dev/null; then return 1; fi

  # Directory destination fails instead of moving the staging file inside it.
  mkdir -p "$work/etc/env-dir"
  rc=0
  (
    set +Eeuo pipefail
    trap - ERR
    unset -f _in_chroot systemctl udevadm omarchy-restart-trackpad chown
    # shellcheck source=/dev/null
    source "$INSTALL_SCRIPT"
    _env_path="$work/etc/env-dir"
    _write_env_file /home/new "" 2>/dev/null
  ) || rc=$?
  (( rc != 0 ))
  if compgen -G "$work/etc/env-dir/*" >/dev/null; then return 1; fi
  if compgen -G "$work/etc/env-dir.*" >/dev/null; then return 1; fi
}

run_case "chroot/offline with no user defers config, clears orphaned home, and enables service" case_chroot_and_offline_no_user
run_case "unusable env and passwd candidates fall through to valid user" case_candidate_fallthrough
run_case "live install/remove and chroot remove gate runtime calls" case_live_install_and_remove
case_preserves_unenumerated_symlinked_home() {
  setup_env preserve-home
  mkdir -p "$work/data/alice" "$work/home"
  ln -s "$work/data/alice" "$work/home/alice"
  make_stub "$bin" systemd-detect-virt 'exit 0'
  # shellcheck disable=SC2016
  make_stub "$bin" stat '[[ $1 == -Lc ]] && echo alice || echo root'
  make_stub "$bin" getent "case \${2:-} in
    alice) printf 'alice:x:20001:20001::%s:/bin/bash\n' \"$work/home/alice\" ;;
    \"\") printf 'root:x:0:0:root:/root:/bin/bash\n' ;;
    *) exit 2 ;;
  esac"
  printf 'DELL_XPS_TOUCHPAD_HAPTICS_HOME=%s\n' "$work/home/alice" >"$work/etc/dell-xps-touchpad-haptics.env"
  (unset OMARCHY_HAPTIC_USER OMARCHY_INSTALL_USER SUDO_USER; run_install post_upgrade "$work/missing-systemd") >/dev/null 2>&1
  grep -Fxq "DELL_XPS_TOUCHPAD_HAPTICS_HOME=$work/home/alice" "$work/etc/dell-xps-touchpad-haptics.env"
}

run_case "_write_env_file cleans up on write failure and rejects directory destination" case_write_env_file_atomic
run_case "unenumerated symlinked home is preserved via stat -Lc" case_preserves_unenumerated_symlinked_home

current_case="daemon tests"
python3 - "$REPO_ROOT/pkgbuilds/dell-xps-touchpad-haptics/dell-xps-touchpad-haptics-daemon" "$TEST_ROOT" <<'PY'
import errno
import importlib.machinery
import importlib.util
import os
import sys
from pathlib import Path
from unittest import mock

loader = importlib.machinery.SourceFileLoader("haptics_daemon", sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
daemon = importlib.util.module_from_spec(spec)
loader.exec_module(daemon)

# MediaTek I2C (i2c-mt65xx) returns ENXIO on unsupported HIDIOCGFEATURE readback.
daemon.STATE["readback_supported"] = None
with mock.patch.object(daemon.fcntl, "ioctl", side_effect=OSError(errno.ENXIO, "No such device or address")):
    assert daemon.read_haptic_report(0, 0) is daemon.READBACK_UNSUPPORTED
    assert daemon.STATE["readback_supported"] is False

# ENXIO on HIDIOCSFEATURE writes must still signal device disconnect.
with mock.patch.object(daemon.fcntl, "ioctl", side_effect=OSError(errno.ENXIO, "No such device or address")):
    try:
        daemon.send_haptic_report(0, 0, b"\x37\x64")
    except daemon.DeviceDisconnected:
        pass
    else:
        raise AssertionError("send_haptic_report did not raise DeviceDisconnected on ENXIO")

# Deferred/stale-env installs: root fallback is not cached over a later user config,
# orphaned homes not in /etc/passwd are skipped, clicks never trigger discovery,
# symlinked regular files work, and invalid UTF-8 / non-regular targets fail safe.
fake_root = Path(sys.argv[2]) / "fake-root"
root_conf = fake_root / ".config/omarchy/dell-haptic.conf"
root_conf.parent.mkdir(parents=True, exist_ok=True)
root_conf.write_text("INTENSITY=50\n", encoding="utf-8")

orphan_conf = Path(sys.argv[2]) / "aaa-orphan/.config/omarchy/dell-haptic.conf"
orphan_conf.parent.mkdir(parents=True, exist_ok=True)
orphan_conf.write_text("INTENSITY=50\n", encoding="utf-8")

fake_home = Path(sys.argv[2]) / "zzz-owner"
fake_conf = fake_home / ".config/omarchy/dell-haptic.conf"
fake_passwd = Path(sys.argv[2]) / "passwd"
fake_passwd.write_text(
    f"root:x:0:0:root:{fake_root}:/bin/bash\n"
    f"owner:x:1000:1000:Owner:{fake_home}:/bin/bash\n",
    encoding="utf-8",
)
now = [100.0]

with mock.patch.dict(
    os.environ,
    {"DELL_XPS_TOUCHPAD_HAPTICS_HOME": str(Path(sys.argv[2]) / "deleted-home")},
    clear=False,
), mock.patch.object(daemon, "FALLBACK_CONFIG_PATH", root_conf), \
   mock.patch.object(daemon, "PASSWD_PATH", fake_passwd), \
   mock.patch.object(daemon.time, "monotonic", side_effect=lambda: now[0]), \
   mock.patch.object(daemon, "_discover_user_config", wraps=daemon._discover_user_config) as m_disc:
    daemon.STATE["config_path"] = None
    daemon.STATE["config_mtime_ns"] = None
    daemon.STATE["next_scan_at"] = 0.0
    daemon.refresh_intensity(force=True)
    assert daemon.STATE["intensity"] == 50
    assert m_disc.call_count == 1

    # Button click past DISCOVERY_INTERVAL never triggers discovery.
    fake_conf.parent.mkdir(parents=True, exist_ok=True)
    fake_conf.write_text("INTENSITY=10\n", encoding="utf-8")
    now[0] = 105.0
    assert daemon.refresh_intensity(allow_discovery=False) is False
    assert m_disc.call_count == 1

    # Idle poll past DISCOVERY_INTERVAL discovers owner config (ignoring orphan) and switches from root fallback.
    assert daemon.refresh_intensity() is True
    assert daemon.STATE["intensity"] == 10
    assert daemon.STATE["config_path"] == fake_conf

    # Poll within DISCOVERY_INTERVAL and button click reuse cached user config without rescanning.
    calls_after_find = m_disc.call_count
    now[0] = 106.0
    assert daemon.refresh_intensity() is False
    assert daemon.refresh_intensity(allow_discovery=False) is False
    assert m_disc.call_count == calls_after_find

    # If owner is later deleted from /etc/passwd while their home remains, idle poll drops the orphan.
    fake_passwd.write_text(f"root:x:0:0:root:{fake_root}:/bin/bash\n", encoding="utf-8")
    now[0] = 108.0
    assert daemon.refresh_intensity() is True
    assert daemon.STATE["config_path"] == root_conf
    assert daemon.STATE["intensity"] == 50

    # Symlink to regular file loads normally; /dev/null symlink, FIFO, and invalid UTF-8 return default.
    link_conf = fake_home / "link.conf"
    link_conf.symlink_to(fake_conf)
    assert daemon.load_intensity(link_conf) == 10
    devnull_link = fake_home / "devnull.conf"
    devnull_link.symlink_to("/dev/null")
    assert daemon.load_intensity(devnull_link) == daemon.DEFAULT_INTENSITY
    fifo_conf = fake_home / "fifo.conf"
    os.mkfifo(fifo_conf)
    assert daemon.load_intensity(fifo_conf) == daemon.DEFAULT_INTENSITY
    bad_utf8 = fake_home / "bad-utf8.conf"
    bad_utf8.write_bytes(b"\xff\xfe")
    assert daemon.load_intensity(bad_utf8) == daemon.DEFAULT_INTENSITY
PY

echo 'PASS: user config creation drops privileges, never chowns symlinks, handles chroot/offline vs live lifecycle, and daemon handles ENXIO readback and deferred user configs'
