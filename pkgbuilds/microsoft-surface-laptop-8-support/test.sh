#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
extractor="$package_dir/extract-ath12k-board.py"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

# Build a board-2.bin container with two named records, in the ath12k layout.
python - "$scratch/board-2.bin" <<'EOF'
import struct, sys

def ie(kind, payload):
    return struct.pack("<II", kind, len(payload)) + payload + b"\0" * (-len(payload) % 4)

def board(name, data):
    return ie(0, ie(0, name.encode()) + ie(1, data))

content = b"QCA-ATH12K-BOARD\0mmm" + board("bus=pci,other", b"other-board-data") + board("bus=pci,wanted", b"wanted-board-data!")
open(sys.argv[1], "wb").write(content)
EOF

wanted_sha=$(printf 'wanted-board-data!' | sha256sum | cut -d' ' -f1)
python "$extractor" --expected-bytes 18 --expected-sha256 "$wanted_sha" \
  "$scratch/board-2.bin" "bus=pci,wanted" "$scratch/board.bin" ||
  fail "the named board record is extracted"
[[ $(<"$scratch/board.bin") == "wanted-board-data!" ]] ||
  fail "the extracted board record is unmodified"

if python "$extractor" --expected-bytes 18 --expected-sha256 "$(printf x | sha256sum | cut -d' ' -f1)" \
  "$scratch/board-2.bin" "bus=pci,wanted" "$scratch/wrong.bin" 2>/dev/null; then
  fail "a record with an unexpected checksum is rejected"
fi
[[ ! -e $scratch/wrong.bin ]] || fail "a rejected record leaves no output"

if python "$extractor" --expected-bytes 16 --expected-sha256 "$wanted_sha" \
  "$scratch/board-2.bin" "bus=pci,missing" "$scratch/missing.bin" 2>/dev/null; then
  fail "a missing record is rejected"
fi

source "$package_dir/PKGBUILD"
[[ $_board_record == *"subsystem-device=3378,qmi-chip-id=2,qmi-board-id=255" ]] ||
  fail "the package selects the reference board record tested on the laptop"
[[ " ${options[*]} " == *" !strip "* ]] ||
  fail "the ELF board data is packaged without stripping"
[[ " ${arch[*]} " == " aarch64 " && " ${groups[*]} " == *" omarchy-platform-qualcomm "* ]] ||
  fail "the package is tagged Qualcomm-only for aarch64"
grep -q "^_audioreach_commit=b4c1510fe6686ab8053715a02c34bec875ca5c6c$" "$package_dir/PKGBUILD" ||
  fail "the topology builds from pinned AudioReach source"
(( ${#source[@]} == ${#sha256sums[@]} )) || fail "every source has a checksum"

# Audio: the card profile points at the shipped verb, which uses the shipped
# speaker sequences.
grep -q 'File "/Qualcomm/surface-laptop8/HiFi.conf"' "$package_dir/GLYMUR-Microsoft-Surface-Laptop-8.conf" ||
  fail "the card profile points at the shipped HiFi verb"
for name in WSAInit.conf SpeakerSeq.conf; do
  grep -rq "/Qualcomm/surface-laptop8/$name" "$package_dir"/*.conf ||
    fail "the profile includes the shipped $name"
done

# The board list holds what the boot firmware starts and the router images this
# package copies itself, so the extractor still copies the ADSP and CDSP from
# Windows (Omarchy's DSP check looks for the ADSP in --list-missing).
listed=$(sed 's/#.*//; s/[[:space:]]//g; /^$/d' "$package_dir/qcom-firmware-extract-provided.list")
[[ $listed == $'qcom/glymur/microsoft/surface-laptop8/soccp.mbn\nqcom/glymur/microsoft/surface-laptop8/soccp_dtb.mbn\nqcom/glymur/surface-laptop8/usb4-router-legacy.bin\nqcom/glymur/surface-laptop8/usb4-router-v2.bin' ]] ||
  fail "the extractor's board list names the SOCCP pair and the two router images"

# USB4 router images: found by their load records and pinned hashes, never by
# position; anything else is left alone.
router="$package_dir/surface-laptop8-usb4-firmware"
python3 -I - "$router" <<'PY' || fail "the router image is found only with its pinned hash"
import hashlib, importlib.machinery, importlib.util, struct, sys
loader = importlib.machinery.SourceFileLoader('router', sys.argv[1])
router = importlib.util.module_from_spec(importlib.util.spec_from_loader('router', loader))
loader.exec_module(router)

def record(address, words):
    return struct.pack('<II', address, len(words)) + b''.join(struct.pack('<I', w) for w in words)

image = record(0, [1, 2, 3]) + record(0x8000, [4, 5])
wanted = router.Image('test.bin', hashlib.sha256(image).hexdigest(), len(image), 'test port')
driver = b'MZ' + b'\xff' * 30 + image + b'\xff' * 12
assert router.find_image(driver, wanted) == image
# Shifted by four bytes: still found.
assert router.find_image(b'\xff' * 4 + driver, wanted) == image
# A different image of the same layout is refused.
other = record(0, [1, 2, 9]) + record(0x8000, [4, 5])
assert router.find_image(b'\xff' * 32 + other, wanted) is None
# Records must fill the image exactly and load from MCU address 0.
assert not router.records_fill(record(4, [1]), 0, 12)
assert not router.records_fill(record(0, [1]) + b'\0' * 4, 0, 16)
assert not router.records_fill(record(0, [1, 2]), 0, 12)
assert not router.records_fill(record(0, [1]) + record(0, [2]), 0, 24)
assert router.records_fill(image, 0, len(image))
# One image for each port's router, at the paths the device tree names.
assert [(i.firmware, i.port) for i in router.IMAGES] == [
    ('qcom/glymur/surface-laptop8/usb4-router-legacy.bin', 'first USB-C port'),
    ('qcom/glymur/surface-laptop8/usb4-router-v2.bin', 'second USB-C port')]
PY
mkdir -p "$scratch/store/qcusb4filter8480.inf_arm64_test" "$scratch/root"
head -c 65536 /dev/zero >"$scratch/store/qcusb4filter8480.inf_arm64_test/QcUsb4Filter8480.sys"
status=0
SURFACE_LAPTOP8_ROOT="$scratch/root" python3 -I "$router" --no-rebuild -d "$scratch/store" 2>/dev/null || status=$?
(( status == 2 )) || fail "a driver without the tested images leaves USB4 off (exit 2, got $status)"
[[ ! -e $scratch/root/usr/lib/firmware/updates ]] ||
  fail "nothing is installed without the tested images"
status=0
SURFACE_LAPTOP8_ROOT="$scratch/root" python3 -I "$router" --no-rebuild -d "$scratch/root" 2>/dev/null || status=$?
(( status == 2 )) || fail "no driver found exits 2 (got $status)"

# Drivers holding the tested images (stand-ins with their hashes pinned here):
# each is installed 0644 under firmware/updates, and a second run leaves it
# alone. A driver with one of the two installs that one and says which port
# stays without USB4; a later run with both adds only the other, as on a
# machine set up when the package knew one image.
python3 -I - "$router" "$scratch/install" <<'PY' || fail "the tested images are installed once, readable, under firmware/updates, one at a time or both in one run, from any driver in the store"
import contextlib, hashlib, importlib.machinery, importlib.util, io, os, struct, sys
loader = importlib.machinery.SourceFileLoader('router', sys.argv[1])
router = importlib.util.module_from_spec(importlib.util.spec_from_loader('router', loader))
loader.exec_module(router)
root = sys.argv[2]
first = struct.pack('<II', 0, 2) + struct.pack('<II', 7, 8)
second = struct.pack('<II', 0, 3) + struct.pack('<III', 9, 10, 11)
router.IMAGES = (
    router.Image('test/first.bin', hashlib.sha256(first).hexdigest(), len(first), 'first USB-C port'),
    router.Image('test/second.bin', hashlib.sha256(second).hexdigest(), len(second), 'second USB-C port'))
targets = [os.path.join(root, 'usr/lib/firmware/updates', image.firmware) for image in router.IMAGES]

def store(name, *images, version='test'):
    directory = os.path.join(root, name, 'qcusb4filter8480.inf_arm64_' + version)
    os.makedirs(directory)
    with open(os.path.join(directory, 'QcUsb4Filter8480.sys'), 'wb') as driver:
        driver.write(b'MZ' + b'\xff' * 6 + b'\xff\xff\xff\xff'.join(images) + b'\xff' * 8)
    return os.path.join(root, name)

def run(directory):
    log = io.StringIO()
    with contextlib.redirect_stderr(log):
        status = router.main(['--no-rebuild', '-d', directory])
    return status, log.getvalue()

os.environ['SURFACE_LAPTOP8_ROOT'] = root
os.umask(0o077)
status, log = run(store('one', first))
assert status == 2, status
assert open(targets[0], 'rb').read() == first
assert not os.path.exists(targets[1])
assert 'USB4 stays off on the second USB-C port' in log and 'first USB-C port found' in log, log
assert log.count('lacks the tested image') == 1 and 'lacks the tested image for the second USB-C port' in log, log
before = os.stat(targets[0]).st_mtime_ns
status, log = run(store('both', first, second))
assert status == 0, status
assert open(targets[1], 'rb').read() == second
assert os.stat(targets[0]).st_mtime_ns == before
assert 'test/first.bin is already installed' in log and 'stays off' not in log, log
for target in targets:
    assert os.stat(target).st_mode & 0o777 == 0o644
    assert not os.path.exists(target + '.new')
status, log = run(os.path.join(root, 'empty'))
assert status == 0, status
assert log.count('already installed') == 2, log
# Neither image yet and both in one driver, as on a fresh install: one run
# installs both.
fresh = os.path.join(root, 'fresh')
os.environ['SURFACE_LAPTOP8_ROOT'] = fresh
status, log = run(os.path.join(root, 'both'))
assert status == 0, status
for image, data in zip(router.IMAGES, (first, second)):
    assert open(os.path.join(fresh, 'usr/lib/firmware/updates', image.firmware), 'rb').read() == data
assert 'stays off' not in log and 'already installed' not in log, log
# Two versions of the driver package, the first without a tested image: the
# search goes on to the second.
store('two', version='a')
os.environ['SURFACE_LAPTOP8_ROOT'] = os.path.join(root, 'fresh-two')
status, log = run(store('two', first, second, version='b'))
assert status == 0, status
assert log.count('lacks the tested image') == 2 and log.count('found in') == 2, log
PY

# Partition discovery, with stand-ins for lsblk, mount, umount and the boot
# image rebuild: only internal NTFS partitions are mounted, read-only, and an
# internal BitLocker volume is named so it can be unlocked; every
# mount point is unmounted and removed, also when the image is not found; and
# a failed rebuild is an error that a rerun recovers from.
mkdir -p "$scratch/stubs"
cat >"$scratch/stubs/lsblk" <<'SH'
#!/bin/bash
printf '%s\n' '/dev/nvme0n1 0 0  nvme' '/dev/nvme0n1p3 0 0 ntfs ' '/dev/nvme0n1p4 0 0 ntfs ' \
  '/dev/nvme0n1p5 0 0 vfat ' '/dev/nvme0n1p6 0 0 BitLocker ' '/dev/sda1 1 1 ntfs ' '/dev/sdb1 0 1 ntfs ' \
  '/dev/sdc1 0 0 ntfs usb'
SH
cat >"$scratch/stubs/mount" <<'SH'
#!/bin/bash
printf 'mount %s\n' "$*" >>"$STUB_LOG"
[[ $5 == /dev/nvme0n1p3 ]] || exit 32
store="$6/Windows/System32/DriverStore/FileRepository/qcusb4filter8480.inf_arm64_test"
mkdir -p "$store" && cp "$STUB_DRIVER" "$store/QcUsb4Filter8480.sys"
SH
cat >"$scratch/stubs/umount" <<'SH'
#!/bin/bash
printf 'umount %s\n' "$1" >>"$STUB_LOG"
rm -rf "${1:?}"/*
SH
cat >"$scratch/stubs/limine-update" <<'SH'
#!/bin/bash
printf 'rebuild\n' >>"$STUB_LOG"
[[ ! -e $STUB_REBUILD_FAILS ]]
SH
chmod +x "$scratch/stubs"/*
python3 -I - "$router" "$scratch/discover" "$scratch/stubs" <<'PY' || fail "only internal NTFS is mounted, read-only, and always cleaned up; nothing found rebuilds nothing; a failed rebuild is an error a rerun recovers from; one image of two is still put in the boot images"
import contextlib, hashlib, importlib.machinery, importlib.util, io, os, struct, sys
loader = importlib.machinery.SourceFileLoader('router', sys.argv[1])
router = importlib.util.module_from_spec(importlib.util.spec_from_loader('router', loader))
loader.exec_module(router)
work, stubs = sys.argv[2], sys.argv[3]
image = struct.pack('<II', 0, 2) + struct.pack('<II', 7, 8)
router.IMAGES = (router.Image('test/router.bin', hashlib.sha256(image).hexdigest(), len(image), 'first USB-C port'),)
os.environ['PATH'] = stubs + os.pathsep + os.environ['PATH']
log_path = os.path.join(work, 'log')
os.environ['STUB_LOG'] = log_path
os.environ['STUB_REBUILD_FAILS'] = os.path.join(work, 'rebuild-fails')

def run(name, driver, *args):
    root = os.path.join(work, name)
    os.makedirs(os.path.join(root, 'run'))
    with open(os.path.join(work, 'driver'), 'wb') as out:
        out.write(driver)
    os.environ['STUB_DRIVER'] = os.path.join(work, 'driver')
    os.environ['SURFACE_LAPTOP8_ROOT'] = root
    open(log_path, 'w').close()
    messages = io.StringIO()
    with contextlib.redirect_stderr(messages):
        status = router.main(list(args))
    assert 'BitLocker volume(s) skipped: /dev/nvme0n1p6; turn BitLocker off' in messages.getvalue()
    return root, status, open(log_path).read().splitlines()

def check_mounts(root, log):
    mounts = [line.split() for line in log if line.startswith('mount ')]
    assert [m[5] for m in mounts] == ['/dev/nvme0n1p3', '/dev/nvme0n1p4'], mounts
    assert all(m[1:5] == ['-t', 'ntfs3', '-o', 'ro,nosuid,nodev,noexec'] for m in mounts), mounts
    assert [line.split()[1] for line in log if line.startswith('umount ')] == [mounts[0][6]], log
    assert os.listdir(os.path.join(root, 'run')) == [], os.listdir(os.path.join(root, 'run'))

# No tested image on the partition: nothing installed, still cleaned up, and
# no rebuild for nothing.
root, status, log = run('none', b'\xff' * 64)
assert status == 2, status
check_mounts(root, log)
assert 'rebuild' not in log, log
assert not os.path.exists(os.path.join(root, 'usr'))

# The tested image: installed, then a failed rebuild is an error.
open(os.environ['STUB_REBUILD_FAILS'], 'w').close()
root, status, log = run('found', b'MZ' + b'\xff' * 6 + image)
assert status == 1, status
check_mounts(root, log)
assert log[-1] == 'rebuild', log
assert open(os.path.join(root, 'usr/lib/firmware/updates', 'test/router.bin'), 'rb').read() == image

# Rerun once the rebuild works: no mounting, just the rebuild.
os.remove(os.environ['STUB_REBUILD_FAILS'])
open(log_path, 'w').close()
with contextlib.redirect_stderr(io.StringIO()):
    status = router.main([])
assert status == 0, status
assert open(log_path).read().splitlines() == ['rebuild']

# One of two images on the partition: it is installed and the boot images are
# rebuilt for it, and the status still says an image is missing.
other = struct.pack('<II', 0, 1) + struct.pack('<I', 9)
router.IMAGES += (router.Image('test/other.bin', hashlib.sha256(other).hexdigest(), len(other), 'second USB-C port'),)
root, status, log = run('partial', b'MZ' + b'\xff' * 6 + image)
assert status == 2, status
check_mounts(root, log)
assert log[-1] == 'rebuild', log
assert open(os.path.join(root, 'usr/lib/firmware/updates', 'test/router.bin'), 'rb').read() == image
assert not os.path.exists(os.path.join(root, 'usr/lib/firmware/updates', 'test/other.bin'))
PY

# Device tree: the hardware-ID file names the 13.8-inch model's tree.
python - "$package_dir/glymur-microsoft-surface-laptop8.json" <<'PY' || fail "the hardware-ID file maps to the Surface Laptop 8 device tree"
import json, sys
data = json.load(open(sys.argv[1]))
assert data["type"] == "devicetree" and data["compatible"] == "microsoft,surface-laptop-8-13p8", data
assert data["hwids"], data
PY
# The touchpad quirk: one section per size, each scoped to the ELAN 3370 on i2c.
python - "$package_dir/99-surface-laptop8.quirks" <<'PY' || fail "the touchpad quirk covers both sizes and only this laptop"
import sys
sections, current = [], None
for line in open(sys.argv[1]):
    line = line.strip()
    if not line or line.startswith('#'):
        continue
    if line.startswith('['):
        current = {}
        sections.append(current)
    else:
        key, value = line.split('=', 1)
        current[key] = value
models = []
for section in sections:
    assert section['MatchUdevType'] == 'touchpad', section
    assert section['MatchBus'] == 'i2c', section
    assert section['MatchVendor'] == '0x04F3' and section['MatchProduct'] == '0x3370', section
    assert section['AttrInputProp'] == '+INPUT_PROP_PRESSUREPAD', section
    models.append(section['MatchDMIModalias'])
assert models == ['dmi:*svnMicrosoftCorporation:pnSurfaceLaptop13.8in8thEdSnapdragon:*',
                  'dmi:*svnMicrosoftCorporation:pnSurfaceLaptop15in8thEdSnapdragon:*'], models
PY
grep -q '^MemorySleepMode=s2idle$' "$package_dir/60-surface-laptop8-sleep.conf" || fail "sleep uses s2idle"

# Front camera plumbing: the loopback webcam the relay fills, the soft ISP's
# buffers for the desktop user, and pickers showing only the relayed camera.
grep -qx 'options v4l2loopback video_nr=50 card_label="Front Camera" exclusive_caps=1 max_buffers=4' \
  "$package_dir/surface-laptop8-camera-modprobe.conf" || fail "the loopback webcam is Front Camera at /dev/video50"
grep -qx 'v4l2loopback' "$package_dir/surface-laptop8-camera-modules-load.conf" || fail "v4l2loopback is loaded at boot"
camera_rules="$package_dir/70-surface-laptop8-camera.rules"
if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$camera_rules" >/dev/null || fail "the camera udev rules pass udevadm verify"
fi
[[ $(sed '/^[[:space:]]*#/d; /^[[:space:]]*$/d' "$camera_rules") == 'SUBSYSTEM=="dma_heap", KERNEL=="system", TAG+="uaccess"' ]] ||
  fail "udev grants uaccess on the system dma_heap only"
cameras="$package_dir/50-surface-laptop8-cameras.conf"
grep -q 'api.libcamera.path = "/base/soc@0/cci@ac16000/i2c-bus@1/camera@36"' "$cameras" ||
  fail "pickers hide the raw OV02C10 the relay owns"
grep -q 'device.bus-path = "platform-acb6000.isp"' "$cameras" || fail "pickers hide the raw camera subsystem nodes"
[[ " ${depends[*]} " == *" V4L2LOOPBACK-MODULE "* && " ${depends[*]} " != *" microsoft-surface-laptop-8-camera-tuning "* ]] ||
  fail "the loopback module is a dependency, and the build does not need the camera tuning"

# package() on stand-ins for what the build makes and the licences it takes
# from installed packages: each size's card long name links to the shipped
# profile, and qcom-firmware-extract finds the board list by each size's board
# name.
srcdir="$scratch/src"
pkgdir="$scratch/pkg"
mkdir -p "$srcdir/audioreach-topology" "$scratch/licenses"
for f in GLYMUR-Microsoft-Surface-Laptop-8.conf HiFi.conf WSAInit.conf SpeakerSeq.conf \
  glymur-microsoft-surface-laptop8.json qcom-firmware-extract-provided.list surface-laptop8-usb4-firmware \
  60-surface-laptop8-usb-runtime-pm.rules 60-surface-laptop8-usb-wakeup.rules 60-surface-laptop8-sleep.conf \
  99-surface-laptop8.quirks 50-surface-laptop8-cameras.conf 70-surface-laptop8-camera.rules \
  surface-laptop8-camera-modprobe.conf surface-laptop8-camera-modules-load.conf \
  README.package.md LICENSE; do
  cp "$package_dir/$f" "$srcdir/"
done
printf 'board' >"$srcdir/board.bin"
printf 'topology' >"$srcdir/GLYMUR-Microsoft-Surface-Laptop-8-tplg.bin"
printf 'licence' >"$srcdir/audioreach-topology/LICENSE.BSD-3-Clause"
install() {
  local arg
  local -a args=()
  for arg; do
    if [[ $arg == /usr/share/licenses/* ]]; then
      printf 'licence' >"$scratch/licenses/${arg##*/}"
      arg="$scratch/licenses/${arg##*/}"
    fi
    args+=("$arg")
  done
  command install "${args[@]}"
}
(cd "$srcdir" && package && printf '%s\n' "${depends[@]}" >"$scratch/depends") || fail "package() installs the package"
unset -f install

# The USB-A wakeup rule is installed and touches only the multiport controller.
rule="$pkgdir/usr/lib/udev/rules.d/60-surface-laptop8-usb-wakeup.rules"
cmp -s "$rule" "$package_dir/60-surface-laptop8-usb-wakeup.rules" || fail "the USB-A wakeup rule is installed"
wakeup_rules=$(sed '/^[[:space:]]*#/d; /^[[:space:]]*$/d' "$rule")
[[ $wakeup_rules == 'ACTION=="add|bind", SUBSYSTEM=="platform", DRIVER=="dwc3-qcom", KERNEL=="a400000.usb", TEST=="power/wakeup", ATTR{power/wakeup}="disabled"' ]] ||
  fail "the USB-A wakeup rule matches only a400000.usb"

ucm="$pkgdir/usr/share/alsa/ucm2"
profile=$(readlink -f "$ucm/Qualcomm/surface-laptop8/GLYMUR-Microsoft-Surface-Laptop-8.conf")
for name in MicrosoftCorporation-SurfaceLaptop13.8in8thEdSnapdragon-124I00137T000M000000 \
  MicrosoftCorporation-SurfaceLaptop15in8thEdSnapdragon-124I00137T000M0000000F; do
  link="$ucm/conf.d/glymur/$name.conf"
  [[ -L $link && $(readlink -f "$link") == "$profile" ]] || fail "the card profile is linked for $name"
done
for compatible in microsoft,surface-laptop-8-13p8 microsoft,surface-laptop-8-15; do
  cmp -s "$pkgdir/usr/share/qcom-firmware-extract/provided.d/$compatible.list" \
    "$package_dir/qcom-firmware-extract-provided.list" ||
    fail "the board list is installed for $compatible"
done

grep -qx microsoft-surface-laptop-8-camera-tuning "$scratch/depends" ||
  fail "the installed package depends on the camera tuning"
for path in usr/lib/modprobe.d/surface-laptop8-camera.conf usr/lib/modules-load.d/surface-laptop8-camera.conf \
  usr/lib/udev/rules.d/70-surface-laptop8-camera.rules usr/share/wireplumber/wireplumber.conf.d/50-surface-laptop8-cameras.conf; do
  [[ -f $pkgdir/$path ]] || fail "the camera plumbing installs $path"
done

echo "ok - microsoft-surface-laptop-8-support"
