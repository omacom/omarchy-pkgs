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

python_bin=$(command -v python3 || command -v python)
sha256_bin() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@" | cut -d' ' -f1
  else
    shasum -a 256 "$@" | cut -d' ' -f1
  fi
}

# Build a board-2.bin container with two named records, in the ath12k layout.
"$python_bin" - "$scratch/board-2.bin" <<'EOF'
import struct, sys

def ie(kind, payload):
    return struct.pack("<II", kind, len(payload)) + payload + b"\0" * (-len(payload) % 4)

def board(name, data):
    return ie(0, ie(0, name.encode()) + ie(1, data))

content = b"QCA-ATH12K-BOARD\0mmm" + board("bus=pci,other", b"other-board-data") + board("bus=pci,wanted", b"wanted-board-data!")
open(sys.argv[1], "wb").write(content)
EOF

wanted_sha=$(printf 'wanted-board-data!' | sha256_bin)
"$python_bin" "$extractor" --expected-bytes 18 --expected-sha256 "$wanted_sha" \
  "$scratch/board-2.bin" "bus=pci,wanted" "$scratch/board.bin" ||
  fail "the named board record is extracted"
[[ $(<"$scratch/board.bin") == "wanted-board-data!" ]] ||
  fail "the extracted board record is unmodified"

if "$python_bin" "$extractor" --expected-bytes 18 --expected-sha256 "$(printf x | sha256_bin)" \
  "$scratch/board-2.bin" "bus=pci,wanted" "$scratch/wrong.bin" 2>/dev/null; then
  fail "a record with an unexpected checksum is rejected"
fi
[[ ! -e $scratch/wrong.bin ]] || fail "a rejected record leaves no output"

if "$python_bin" "$extractor" --expected-bytes 16 --expected-sha256 "$wanted_sha" \
  "$scratch/board-2.bin" "bus=pci,missing" "$scratch/missing.bin" 2>/dev/null; then
  fail "a missing record is rejected"
fi

source "$package_dir/PKGBUILD"
[[ $_board_record == *"subsystem-device=3378,qmi-chip-id=2,qmi-board-id=255" ]] ||
  fail "the package selects the reference board record"
[[ " ${options[*]} " == *" !strip "* ]] ||
  fail "the ELF board data is packaged without stripping"
[[ " ${arch[*]} " == " aarch64 " && " ${groups[*]} " == *" omarchy-platform-qualcomm "* ]] ||
  fail "the package is tagged Qualcomm-only for aarch64"
grep -q "^_audioreach_commit=b4c1510fe6686ab8053715a02c34bec875ca5c6c$" "$package_dir/PKGBUILD" ||
  fail "the topology builds from pinned AudioReach source"
(( ${#source[@]} == ${#sha256sums[@]} )) || fail "every source has a checksum"

# Verify every local source file checksum matches PKGBUILD.
for i in "${!source[@]}"; do
  src="${source[$i]}"
  [[ $src == *"::"* ]] && continue
  actual=$(sha256_bin "$package_dir/$src")
  [[ $actual == "${sha256sums[$i]}" ]] || fail "checksum mismatch for $src ($actual != ${sha256sums[$i]})"
done

# Audio: the card profile points at the shipped verb and speaker sequences.
grep -q 'File "/Qualcomm/surface-pro-12th-edition/HiFi.conf"' "$package_dir/GLYMUR-Microsoft-Surface-Pro-12.conf" ||
  fail "the card profile points at the shipped HiFi verb"
for name in WSAInit.conf SpeakerSeq.conf; do
  grep -rq "/Qualcomm/surface-pro-12th-edition/$name" "$package_dir"/*.conf ||
    fail "the profile includes the shipped $name"
done
grep -q "WSA WSA_RX0 Digital Volume' 100%" "$package_dir/GLYMUR-Microsoft-Surface-Pro-12.conf" &&
  grep -q "WSA WSA_RX1 Digital Volume' 100%" "$package_dir/GLYMUR-Microsoft-Surface-Pro-12.conf" ||
  fail "the card profile resets WSA digital volumes to 100% on every boot"
! grep -Eq '^[[:space:]]*PlaybackMixerElem\b' "$package_dir/HiFi.conf" ||
  fail "HiFi.conf omits PlaybackMixerElem so PipeWire scales volume in software"
"$python_bin" -c 'import ast, sys; ast.parse(open(sys.argv[1]).read())' "$package_dir/dolby2pipewire.py" ||
  fail "dolby2pipewire.py is valid Python"
grep -q 'node.name = "surface_pro_12th_edition_speakers"' "$package_dir/50-surface-pro-12th-edition-speakers.conf" &&
  grep -q 'target.object = "alsa_output.platform-sound.HiFi__Speaker__sink"' "$package_dir/50-surface-pro-12th-edition-speakers.conf" &&
  grep -q 'MSHW0787&REV_0C' "$package_dir/50-surface-pro-12th-edition-speakers.conf" &&
  grep -q 'outputs = \[ "vol_l:Out" "vol_r:Out" \]' "$package_dir/50-surface-pro-12th-edition-speakers.conf" &&
  grep -q 'control = "vol_clamp_l:Max" min = 0.0 max = 1.0 scale = linear' "$package_dir/50-surface-pro-12th-edition-speakers.conf" &&
  grep -q 'control = "vol_clamp_r:Max" min = 0.0 max = 1.0 scale = linear' "$package_dir/50-surface-pro-12th-edition-speakers.conf" ||
  fail "50-surface-pro-12th-edition-speakers.conf defines the Surface Pro 12th Edition Dolby filter chain with clamped post-limiter volume"
"$python_bin" - "$package_dir/dolby2pipewire.py" "$scratch/dax.xml" <<'CHECK' || fail "dolby2pipewire.py --module-args emits bare SPA-JSON properties without args wrapper or comments"
import subprocess, sys
# Minimal synthetic Dolby DAX3 XML matching the structure parse() reads.
freqs = ",".join(str(f) for f in [47, 141, 234, 328, 469, 656, 844, 1031, 1312, 1688, 2250, 3000, 3938, 5062, 6375, 7875, 9562, 11812, 14812, 18562])
zeros = ",".join(["0"] * 20)
open(sys.argv[2], "w").write(f"""<root>
  <tuning_version value="22"/>
  <setting><security-key value="TEST_HWID=0"/></setting>
  <constant><band_20_freq fs_48000="{freqs}"/></constant>
  <endpoint type="internal_speaker">
    <profile type="music">
      <tuning-cp>
        <regulator-enable value="1"/>
        <volmax-boost value="96"/>
        <system-gain value="0"/>
        <postgain value="0"/>
        <volume-leveler-enable value="0"/>
        <volume-leveler-amount value="0"/>
      </tuning-cp>
      <tuning-vlldp>
        <audio-optimizer-enable value="1"/>
        <audio-optimizer-bands>
          <ch_00 value="{zeros}"/>
          <ch_01 value="{zeros}"/>
        </audio-optimizer-bands>
        <regulator-speaker-dist-enable value="1"/>
        <regulator-tuning>
          <threshold_high value="{zeros}"/>
          <threshold_low value="{zeros}"/>
          <isolated_band value="{zeros}"/>
        </regulator-tuning>
        <peak-level value="0"/>
        <system-gain value="0"/>
        <postgain value="0"/>
      </tuning-vlldp>
    </profile>
  </endpoint>
</root>""")
out = subprocess.check_output([sys.executable, sys.argv[1], "--module-args", sys.argv[2]], text=True)
lines = [l for l in out.splitlines() if l.strip()]
ok = (
    lines[0] == "{"
    and lines[-1] == "}"
    and not any(l.lstrip().startswith("#") for l in lines)
    and not any(l.strip().startswith("args =") for l in lines)
    and any("filter.graph = {" in l for l in lines)
    and any('control = "vol_clamp_l:Max"' in l for l in lines)
)
sys.exit(0 if ok else 1)
CHECK
"$python_bin" - "$package_dir/51-surface-pro-12th-edition-speakers.conf" <<'CHECK' || fail "the speaker card starts at unity gain with software volume and hides the raw sink"
import re, sys
conf = open(sys.argv[1]).read()
card = re.search(r'device\.name = "alsa_card\.platform-sound".*?update-props = \{(.*?)\}', conf, re.S)
sink = re.search(r'node\.name = "alsa_output\.platform-sound\.HiFi__Speaker__sink".*?update-props = \{(.*?)\}', conf, re.S)
ok = (
    card and re.search(r'device\.routes\.default-sink-volume = 1\.0\b', card.group(1))
    and re.search(r'api\.alsa\.soft-mixer = true\b', card.group(1))
    and sink and re.search(r'media\.class = "Audio/Sink/Internal"', sink.group(1))
)
sys.exit(0 if ok else 1)
CHECK

# Cameras: the infrared sensor is hidden from camera pickers and IMX681 has its measured black level.
grep -Fq 'api.libcamera.path = "/base/soc@0/cci@ac15000/i2c-bus@0/camera@60"' "$package_dir/50-surface-pro-12th-edition-cameras.conf" &&
  grep -Fq 'device.disabled = true' "$package_dir/50-surface-pro-12th-edition-cameras.conf" ||
  fail "the infrared sensor is hidden from camera pickers"
! grep -q 'monitor.v4l2.rules' "$package_dir/50-surface-pro-12th-edition-cameras.conf" ||
  fail "V4L2 devices are not disabled; in WirePlumber 0.5 that stalls camera discovery"
grep -A1 -- '- BlackLevel:' "$package_dir/imx681.yaml" | grep 'blackLevel: 4096$' >/dev/null ||
  fail "the front camera tuning carries the measured IMX681 black level"
grep -q 'usr/share/wireplumber/wireplumber.conf.d/50-surface-pro-12th-edition-cameras.conf' "$package_dir/PKGBUILD" &&
  grep -q 'usr/share/libcamera/ipa/simple/imx681.yaml' "$package_dir/PKGBUILD" ||
  fail "PKGBUILD installs the camera WirePlumber rule and IMX681 Simple-IPA tuning"

# Board list names the SOCCP pair and both USB4 router images.
listed=$(sed 's/#.*//; s/[[:space:]]//g; /^$/d' "$package_dir/qcom-firmware-extract-provided.list")
[[ $listed == $'qcom/glymur/microsoft/surface-pro-12th-edition/soccp.mbn\nqcom/glymur/microsoft/surface-pro-12th-edition/soccp_dtb.mbn\nqcom/glymur/surface-pro-12th-edition/usb4-router-legacy.bin\nqcom/glymur/surface-pro-12th-edition/usb4-router-v2.bin' ]] ||
  fail "the extractor's board list names the SOCCP pair and the two router images"

# mkinitcpio drop-in adds both Pro 12 USB4 router images in kernel loader order
# (each suffix across updates/ then packaged firmware).
fw_root="$scratch/fw"
mkdir -p "$fw_root/updates/qcom/glymur/surface-pro-12th-edition" \
         "$fw_root/qcom/glymur/surface-pro-12th-edition"
printf 'u0' >"$fw_root/updates/qcom/glymur/surface-pro-12th-edition/usb4-router-legacy.bin"
printf 'p0-plain' >"$fw_root/qcom/glymur/surface-pro-12th-edition/usb4-router-legacy.bin"
printf 'p0' >"$fw_root/qcom/glymur/surface-pro-12th-edition/usb4-router-legacy.bin.zst"
printf 'p1' >"$fw_root/qcom/glymur/surface-pro-12th-edition/usb4-router-v2.bin.zst"
FILES=()
OMARCHY_SURFACE_PRO12E_FIRMWARE_ROOT="$fw_root" source "$package_dir/60-surface-pro-12th-edition-usb4.conf"
[[ ${#FILES[@]} -eq 2 ]] || fail "mkinitcpio drop-in adds both USB4 router images (${#FILES[@]})"
[[ ${FILES[0]} == "$fw_root/updates/qcom/glymur/surface-pro-12th-edition/usb4-router-legacy.bin" ]] ||
  fail "mkinitcpio drop-in prefers updates/ over same-suffix packaged for router 0"
[[ ${FILES[1]} == "$fw_root/qcom/glymur/surface-pro-12th-edition/usb4-router-v2.bin.zst" ]] ||
  fail "mkinitcpio drop-in falls back to packaged compressed firmware for router 1"

# Mixed suffixes: kernel checks plain across all dirs, then .zst, then .xz.
fw_mixed="$scratch/fw-mixed"
mkdir -p "$fw_mixed/updates/qcom/glymur/surface-pro-12th-edition" \
         "$fw_mixed/qcom/glymur/surface-pro-12th-edition"
printf 'u0-xz' >"$fw_mixed/updates/qcom/glymur/surface-pro-12th-edition/usb4-router-legacy.bin.xz"
printf 'p0-zst' >"$fw_mixed/qcom/glymur/surface-pro-12th-edition/usb4-router-legacy.bin.zst"
printf 'u1-zst' >"$fw_mixed/updates/qcom/glymur/surface-pro-12th-edition/usb4-router-v2.bin.zst"
printf 'p1-plain' >"$fw_mixed/qcom/glymur/surface-pro-12th-edition/usb4-router-v2.bin"
FILES=()
OMARCHY_SURFACE_PRO12E_FIRMWARE_ROOT="$fw_mixed" source "$package_dir/60-surface-pro-12th-edition-usb4.conf"
[[ ${#FILES[@]} -eq 2 ]] || fail "mixed-suffix mkinitcpio drop-in adds both images (${#FILES[@]})"
[[ ${FILES[0]} == "$fw_mixed/qcom/glymur/surface-pro-12th-edition/usb4-router-legacy.bin.zst" ]] ||
  fail "packaged .zst beats updates/ .xz for router 0 (${FILES[0]})"
[[ ${FILES[1]} == "$fw_mixed/qcom/glymur/surface-pro-12th-edition/usb4-router-v2.bin" ]] ||
  fail "packaged plain beats updates/ .zst for router 1 (${FILES[1]})"

# Both pacman hooks delegate boot image rebuilding to 90-mkinitcpio-install.hook.
grep -qx 'Exec = /usr/bin/surface-pro-12th-edition-usb4-firmware --retire --no-rebuild' \
  "$package_dir/80-surface-pro-12th-edition-usb4-retire.hook" ||
  fail "80 retire hook delegates rebuild to 90-mkinitcpio-install.hook"
grep -qx 'Exec = /usr/bin/surface-pro-12th-edition-usb4-firmware --retire --no-rebuild' \
  "$package_dir/81-surface-pro-12th-edition-usb4-retire-on-upgrade.hook" ||
  fail "81 upgrade retire hook delegates rebuild to 90-mkinitcpio-install.hook"

# USB4 router images: extraction, retirement, and safety guards.
router="$package_dir/surface-pro-12th-edition-usb4-firmware"
"$python_bin" -IB - "$router" "$scratch" <<'PY' || fail "USB4 router extraction and retirement checks failed"
import gzip, hashlib, importlib.machinery, importlib.util, os, struct, sys
loader = importlib.machinery.SourceFileLoader('router', sys.argv[1])
router = importlib.util.module_from_spec(importlib.util.spec_from_loader('router', loader))
loader.exec_module(router)
scratch = sys.argv[2]

def record(address, words):
    return struct.pack('<II', address, len(words)) + b''.join(struct.pack('<I', w) for w in words)

image0 = record(0, [1, 2, 3]) + record(0x8000, [4, 5])
image1 = record(0, [6, 7]) + record(0x4000, [8, 9, 10])
wanted0 = router.Image('qcom/glymur/surface-pro-12th-edition/usb4-router-legacy.bin',
                       hashlib.sha256(image0).hexdigest(), len(image0), 'first USB-C port')
wanted1 = router.Image('qcom/glymur/surface-pro-12th-edition/usb4-router-v2.bin',
                       hashlib.sha256(image1).hexdigest(), len(image1), 'second USB-C port')
driver = b'MZ' + b'\xff' * 30 + image0 + b'\xff' * 12 + image1 + b'\xff' * 8
assert router.find_image(driver, wanted0) == image0
assert router.find_image(b'\xff' * 4 + driver, wanted0) == image0
other = record(0, [1, 2, 9]) + record(0x8000, [4, 5])
assert router.find_image(b'\xff' * 32 + other, wanted0) is None

# End-to-end install + retire with two images (verifies no short-circuiting).
root = os.path.join(scratch, 'root')
cfg = os.path.join(scratch, 'config.gz')
with gzip.open(cfg, 'wb') as f:
    f.write(b'CONFIG_FW_LOADER_COMPRESS_ZSTD=y\nCONFIG_FW_LOADER_COMPRESS_XZ=y\n')
os.environ['SURFACE_PRO_12TH_EDITION_ROOT'] = root
os.environ['SURFACE_PRO_12TH_EDITION_KERNEL_CONFIG'] = cfg
router.IMAGES = (wanted0, wanted1)

drv_path = os.path.join(scratch, 'QcUsb4Filter8480.sys')
open(drv_path, 'wb').write(driver)
assert router.main(['--no-rebuild', drv_path]) == 0
u0 = os.path.join(root, 'usr/lib/firmware/updates', wanted0.firmware)
u1 = os.path.join(root, 'usr/lib/firmware/updates', wanted1.firmware)
assert os.path.isfile(u0) and os.path.isfile(u1)

# A manual rerun must refresh the managed boot images, even with both files present.
tools = os.path.join(scratch, 'tools')
os.mkdir(tools)
os.environ['PATH'] = tools
calls = os.path.join(scratch, 'calls')
os.environ['CALLS'] = calls
for name in ('omarchy-boot-rebuild', 'limine-update', 'mkinitcpio'):
    path = os.path.join(tools, name)
    with open(path, 'w') as script:
        script.write('#!/bin/sh\necho "${0##*/}${*:+ $*}" >> "$CALLS"\nexit "${RESULT:-0}"\n')
    os.chmod(path, 0o755)

def check_rebuild(args, result, expected, status=0):
    os.environ['RESULT'] = str(status)
    open(calls, 'w').close()
    assert router.main(args) == result
    assert open(calls).read().splitlines() == expected

check_rebuild(['--no-rebuild', drv_path], 0, [])
check_rebuild([drv_path], 0, ['omarchy-boot-rebuild'])
check_rebuild([drv_path], 1, ['omarchy-boot-rebuild'], status=1)

# Legacy fallback is only for absent commands.
dispatcher = os.path.join(tools, 'omarchy-boot-rebuild')
os.chmod(dispatcher, 0o644)
check_rebuild([drv_path], 1, [])
os.chmod(dispatcher, 0o755)
with open(dispatcher, 'w') as script:
    script.write(f'#!{tools}/missing-interpreter\n')
check_rebuild([drv_path], 1, [])
os.unlink(dispatcher)
os.symlink('missing-dispatcher', dispatcher)
check_rebuild([drv_path], 1, [])
os.unlink(dispatcher)

check_rebuild([drv_path], 0, ['limine-update'])
limine = os.path.join(tools, 'limine-update')
os.chmod(limine, 0o644)
check_rebuild([drv_path], 1, [])
os.unlink(limine)
check_rebuild([drv_path], 0, ['mkinitcpio -P'])
os.unlink(os.path.join(tools, 'mkinitcpio'))
check_rebuild([drv_path], 1, [])

# Package both images under /usr/lib/firmware (one .zst, one plain) -> --retire removes BOTH!
p0 = os.path.join(root, 'usr/lib/firmware', wanted0.firmware + '.zst')
p1 = os.path.join(root, 'usr/lib/firmware', wanted1.firmware)
os.makedirs(os.path.dirname(p0), exist_ok=True)
open(p0, 'wb').write(b'packaged-zst')
open(p1, 'wb').write(b'packaged-plain')
assert router.main(['--retire', '--no-rebuild']) == 0
assert not os.path.exists(u0), 'router 0 copy was not retired'
assert not os.path.exists(u1), 'router 1 copy was not retired'
assert not os.path.exists(os.path.dirname(u0)), 'empty updates subdir was not pruned'

# Re-running normal extraction while packaged does NOT shadow packaged copies!
assert router.main(['--no-rebuild', drv_path]) == 0
assert not os.path.exists(u0) and not os.path.exists(u1)

# Modified copy in updates/ is never removed by --retire.
os.makedirs(os.path.dirname(u0), exist_ok=True)
open(u0, 'wb').write(b'user-override')
assert router.main(['--retire', '--no-rebuild']) == 0
assert os.path.isfile(u0) and open(u0, 'rb').read() == b'user-override'

# Symlink in updates/ is never removed by --retire.
os.unlink(u0)
os.symlink(p1, u0)
assert router.main(['--retire', '--no-rebuild']) == 0
assert os.path.islink(u0)
PY

bash -n "$package_dir/surface-pro-12th-edition-iptsd-sleep" || fail "iptsd sleep hook has valid bash syntax"
bash -n "$package_dir/60-surface-pro-12th-edition-usb4.conf" || fail "mkinitcpio drop-in has valid bash syntax"
grep -q 'ACTION=="add|bind", SUBSYSTEM=="pci", ATTR{vendor}=="0x17cb", ATTR{device}=="0x1107".*ATTR{link/l1_aspm}="0".*ATTR{link/l1_1_aspm}="0".*ATTR{link/l1_2_aspm}="0"' \
  "$package_dir/60-surface-pro-12th-edition-ath12k-aspm.rules" ||
  fail "WCN7850 ASPM rule disables L1 on both add and bind"

echo "ok - microsoft-surface-pro-12th-edition-support"
