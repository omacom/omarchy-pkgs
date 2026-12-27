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
  fail "the package selects the validated Surface Pro 11 board record"
[[ " ${options[*]} " == *" !strip "* ]] ||
  fail "the ELF board data is packaged without stripping"
[[ " ${arch[*]} " == " aarch64 " && " ${groups[*]} " == *" omarchy-platform-qualcomm "* ]] ||
  fail "the package is tagged Qualcomm-only for aarch64"
grep -q 'File "/Qualcomm/surface-pro-11/Surface11-HiFi.conf"' "$package_dir/MICROSOFT-Surface-Pro-11.conf" ||
  fail "the card profile points at the shipped HiFi verb"

grep -Fq 'api.libcamera.path = "/base/soc@0/cci@ac15000/i2c-bus@0/camera@60"' "$package_dir/50-surface-pro-11-cameras.conf" ||
  fail "the infrared sensor is hidden from camera pickers"
! grep -q 'monitor.v4l2.rules' "$package_dir/50-surface-pro-11-cameras.conf" ||
  fail "V4L2 devices are not disabled; in WirePlumber 0.5 that stalls camera discovery"
grep -A1 -- '- BlackLevel:' "$package_dir/imx681.yaml" | grep 'blackLevel: 4096$' >/dev/null ||
  fail "the front camera tuning carries the measured IMX681 black level"

bin="$scratch/bin"
mkdir -p "$bin"

# Every hook acts only on the Surface Pro 11, OLED (X Elite) or LCD (X Plus).
printf 'microsoft,denali-oled\0microsoft,denali\0qcom,x1e80100\0' >"$scratch/denali"
printf 'microsoft,denali-lcd\0microsoft,denali\0qcom,x1p64100\0qcom,x1e80100\0' >"$scratch/denali-lcd"
printf 'lenovo,yoga-slim7x\0qcom,x1e80100\0' >"$scratch/other"

# Battery: after resume the thresholds already set are written back unchanged.
battery="$scratch/qcom-battmgr-bat"
mkdir -p "$battery"
charge_sleep() {
  SP11_CHARGE_LIMIT_SYSFS="$battery" SP11_CHARGE_LIMIT_COMPATIBLE="$scratch/$1" \
    bash "$package_dir/surface-pro-11-charge-limit-sleep" "${@:2}"
}
thresholds() {
  printf '%s\n' "$1" >"$battery/charge_control_start_threshold"
  printf '%s\n' "$2" >"$battery/charge_control_end_threshold"
}
thresholds 60 90
[[ $(charge_sleep denali post suspend) == *"restored start=60 end=90" ]] ||
  fail "a user-chosen charge window is written back as set after resume"
[[ $(<"$battery/charge_control_start_threshold") == 60 && $(<"$battery/charge_control_end_threshold") == 90 ]] ||
  fail "the charge window is never replaced"
thresholds 0 100
[[ -z $(charge_sleep denali post suspend) ]] || fail "with no charge limit set, nothing is written"
thresholds 60 90
[[ -z $(charge_sleep other post suspend) ]] || fail "the charge hook does nothing on other hardware"
[[ $(charge_sleep denali-lcd post suspend) == *"restored start=60 end=90" ]] ||
  fail "the charge hook also restores the thresholds on the Surface Pro 11 LCD"
[[ -z $(charge_sleep denali pre suspend) ]] || fail "the charge hook acts only after resume"
! grep -l 'charge' "$package_dir"/*.service >/dev/null 2>&1 ||
  fail "no boot-time service imposes a charge window"

# Pen: iptsd is stopped before sleep and a fresh process started after resume.
cat >"$bin/systemctl" <<'STUB'
#!/bin/bash
case $1 in
  list-units) printf 'iptsd@dev-hidraw5.service loaded active running Intel Precise Touch & Stylus Daemon\n' ;;
  *) printf '%s\n' "$*" >>"$SYSTEMCTL_LOG" ;;
esac
STUB
chmod +x "$bin/systemctl"
iptsd_sleep() {
  PATH="$bin:$PATH" SYSTEMCTL_LOG="$scratch/systemctl.log" SP11_IPTSD_STATE="$scratch/iptsd.units" \
    SP11_IPTSD_COMPATIBLE="$scratch/$1" SP11_IPTSD_SETTLE=0 bash "$package_dir/surface-pro-11-iptsd-sleep" "${@:2}"
}
iptsd_sleep other pre suspend
[[ ! -e $scratch/systemctl.log ]] || fail "iptsd is left alone on other hardware"
iptsd_sleep denali pre suspend
iptsd_sleep denali post suspend
[[ $(<"$scratch/systemctl.log") == $'stop iptsd@dev-hidraw5.service\nstart iptsd@dev-hidraw5.service' ]] ||
  fail "iptsd restarts across suspend, since the touch controller resets on resume"
iptsd_sleep denali post suspend
[[ $(wc -l <"$scratch/systemctl.log") == 2 ]] ||
  fail "a resume without a matching stop starts nothing"

# Lid: wake on the lid only when suspending with it closed; an open lid's
# false edge in CX collapse would wake the machine at once.
cat >"$bin/busctl" <<'STUB'
#!/bin/bash
[[ -n ${LID_CLOSED:-} ]] || exit 1
echo "b $LID_CLOSED"
STUB
chmod +x "$bin/busctl"
lid_wakeup="$scratch/lid-wakeup"
lid_sleep() {
  PATH="$bin:$PATH" SP11_LID_WAKE_SYSFS="$lid_wakeup" SP11_LID_WAKE_COMPATIBLE="$scratch/$1" \
    bash "$package_dir/surface-pro-11-lid-wake-sleep" "${@:2}"
}
echo enabled >"$lid_wakeup"
LID_CLOSED=false lid_sleep denali pre suspend >/dev/null
[[ $(<"$lid_wakeup") == disabled ]] || fail "suspending with the lid open turns lid wake off"
LID_CLOSED=true lid_sleep denali pre suspend >/dev/null
[[ $(<"$lid_wakeup") == enabled ]] || fail "suspending with the lid closed arms lid wake"
LID_CLOSED= lid_sleep denali pre suspend >/dev/null
[[ $(<"$lid_wakeup") == disabled ]] || fail "an unknown lid state counts as open"
echo enabled >"$lid_wakeup"
LID_CLOSED=false lid_sleep other pre suspend
LID_CLOSED=false lid_sleep denali post suspend
[[ $(<"$lid_wakeup") == enabled ]] || fail "the lid hook acts only before suspend on the Surface Pro 11"

# Flex Keyboard: pair on attach when there is no working bond, reconnect on
# detach. bluetoothctl, btmgmt and the pairing tool are stubs that record what
# they were asked to do.
cat >"$bin/bluetoothctl" <<'STUB'
#!/bin/bash
case $1 in
  show) printf '\tPowered: yes\n' ;;
  info)
    [[ -e $BT_STATE/paired ]] || exit 1
    printf '\tPaired: yes\n\tBonded: yes\n'
    if [[ -e $BT_STATE/connected ]]; then printf '\tConnected: yes\n'; else printf '\tConnected: no\n'; fi
    ;;
  connect) echo "connect $2" >>"$BT_STATE/log"; [[ ! -e $BT_STATE/connectable ]] || : >"$BT_STATE/connected" ;;
  remove) echo "remove $2" >>"$BT_STATE/log"; rm -f "$BT_STATE/paired" "$BT_STATE/connected" ;;
  *) echo "$*" >>"$BT_STATE/log" ;;
esac
STUB
cat >"$bin/btmgmt" <<'STUB'
#!/bin/bash
if [[ $1 == info ]]; then
  settings='powered ssp br/edr le secure-conn ll-privacy'
  # privacy-later holds "<checks before privacy comes on> <privacy value then>".
  if [[ -e $BT_STATE/privacy-later ]]; then
    read -r after hold <"$BT_STATE/privacy-later"
    if (( after > 0 )); then echo "$((after - 1)) $hold" >"$BT_STATE/privacy-later"
    else rm -f "$BT_STATE/privacy-later"; echo "$hold" >"$BT_STATE/privacy"
    fi
  fi
  # privacy-cycle counts checks; every third of the first 200 sees privacy on.
  if [[ -e $BT_STATE/privacy-cycle ]]; then
    c=$(( $(<"$BT_STATE/privacy-cycle") + 1 )); echo "$c" >"$BT_STATE/privacy-cycle"
    (( c <= 200 && c % 3 == 0 )) && settings+=' privacy'
  fi
  # privacy holds "on", or how many more checks see it on before it goes off.
  if [[ -e $BT_STATE/privacy ]]; then
    left=$(<"$BT_STATE/privacy")
    if [[ $left == on ]]; then settings+=' privacy'
    elif (( left > 0 )); then echo $((left - 1)) >"$BT_STATE/privacy"; settings+=' privacy'
    fi
  fi
  printf 'hci0:\tPrimary controller\n\tcurrent settings: %s \n' "$settings"
  exit 0
fi
echo "btmgmt $*" >>"$BT_STATE/log"
STUB
cat >"$bin/logger" <<'STUB'
#!/bin/bash
STUB
cat >"$bin/fake-flex-pair" <<'STUB'
#!/bin/bash
echo "pair $*" >>"$BT_STATE/log"
[[ ${PAIR_FAILS:-} ]] && exit 1
: >"$BT_STATE/paired"; : >"$BT_STATE/connected"
STUB
chmod +x "$bin/bluetoothctl" "$bin/btmgmt" "$bin/logger" "$bin/fake-flex-pair"

keyboard=C5:45:77:5A:A0:E8
flex_reset() {
  rm -rf "$scratch/bt" "$scratch/run" "$scratch/hid"
  mkdir -p "$scratch/bt" "$scratch/run" "$scratch/hid"
  : >"$scratch/bt/log"
}
flex_attach() { mkdir -p "$scratch/hid/0019:045E:0C8B.0002" "$scratch/hid/0019:045E:0C8F.0001"; }
flex_bond() { echo "$keyboard" >"$scratch/bt/address"; : >"$scratch/bt/paired"; }
flex() {
  PATH="$bin:$PATH" BT_STATE="$scratch/bt" SP11_FLEX_COMPATIBLE="$scratch/$1" \
    SP11_FLEX_HID_DEVICES="$scratch/hid" SP11_FLEX_ADDRESS_FILE="$scratch/bt/address" \
    SP11_FLEX_RUN_DIR="$scratch/run" SP11_FLEX_PAIR_TOOL="$bin/fake-flex-pair" SP11_FLEX_NO_SLEEP=1 \
    bash "$package_dir/surface-pro-11-flex-$2" >/dev/null 2>&1 || true
}
flex_did() { grep -qx "$1" "$scratch/bt/log"; }

flex_reset; flex_attach
flex other autopair
! flex_did "pair --no-detach" || fail "the Flex Keyboard is left alone on other hardware"

flex_reset; flex_attach
flex denali autopair
flex_did "pair --no-detach" || fail "an attached keyboard with no bond is paired over the wire"

flex_reset; flex_attach; flex_bond; : >"$scratch/bt/connected"
flex denali autopair
[[ ! -s $scratch/bt/log ]] || fail "a working bond is left alone"

# The bond would even connect on request: only the marker says it is stale.
flex_reset; flex_attach; flex_bond; : >"$scratch/bt/connectable"; : >"$scratch/run/flex-needs-repair"
flex denali autopair
flex_did "remove $keyboard" && flex_did "pair --no-detach" ||
  fail "a bond that failed to reconnect on detach is replaced on the next attach"
[[ ! -e $scratch/run/flex-needs-repair ]] || fail "a successful pair clears the repair marker"

flex_reset; flex_attach; flex_bond
flex denali autopair
flex_did "btmgmt power off" && flex_did "remove $keyboard" && flex_did "pair --no-detach" ||
  fail "a bond that will not connect even after a controller reset is replaced"

flex_reset; flex_attach; flex_bond; : >"$scratch/bt/connectable"
flex denali autopair
! flex_did "pair --no-detach" || fail "a bond that connects on request is kept"

# While a pen is pairing, privacy is on and the keyboard cannot connect.
flex_reset; flex_attach; flex_bond; echo on >"$scratch/bt/privacy"
flex denali autopair
! flex_did "remove $keyboard" && ! flex_did "pair --no-detach" && ! flex_did "btmgmt power off" ||
  fail "a bond is kept, and the radio left alone, while a pen is pairing"

# Once the pairing ends the keyboard may no longer advertise; that is no
# evidence against the bond.
flex_reset; flex_attach; flex_bond; echo 2 >"$scratch/bt/privacy"
flex denali autopair
! flex_did "remove $keyboard" && ! flex_did "pair --no-detach" && ! flex_did "btmgmt power off" ||
  fail "a bond that does not connect right after a pen pairing is kept"

flex_reset; flex_attach; echo 2 >"$scratch/bt/privacy"
flex denali autopair
flex_did "pair --no-detach" || fail "a keyboard with no bond is paired once a pen pairing ends"

flex_reset; mkdir -p "$scratch/hid/0019:045E:0C8B.0002"
flex denali autopair
! flex_did "pair --no-detach" || fail "without the kernel's pairing channel nothing is paired"

flex_reset
flex denali autopair
! flex_did "pair --no-detach" || fail "a detached keyboard is not paired"

flex_reset; flex_bond; : >"$scratch/bt/connectable"
flex denali reconnect
flex_did "connect $keyboard" && [[ ! -e $scratch/run/flex-needs-repair ]] ||
  fail "a detached keyboard is connected over Bluetooth"

flex_reset; flex_bond
flex denali reconnect
[[ -e $scratch/run/flex-needs-repair ]] || fail "a detached keyboard that never connects is marked for re-pairing"

flex_reset; flex_bond; echo on >"$scratch/bt/privacy"
flex denali reconnect
! flex_did "connect $keyboard" && [[ ! -e $scratch/run/flex-needs-repair ]] ||
  fail "a keyboard detached while a pen is pairing is not marked for re-pairing"

flex_reset; flex_bond; echo 2 >"$scratch/bt/privacy"
flex denali reconnect
flex_did "connect $keyboard" && [[ ! -e $scratch/run/flex-needs-repair ]] ||
  fail "a keyboard detached during a pen pairing is connected afterwards, and not marked if it stays away"

# A pen pairing that begins between tries is waited out, then the tries resume.
flex_reset; flex_bond; : >"$scratch/bt/connectable"; echo "2 2" >"$scratch/bt/privacy-later"
flex denali reconnect
flex_did "connect $keyboard" ||
  fail "a pen pairing that starts while the keyboard reconnects does not end the reconnect"

flex_reset; flex_bond; echo "2 2" >"$scratch/bt/privacy-later"
flex denali reconnect
flex_did "connect $keyboard" && ! flex_did "btmgmt power off" && [[ ! -e $scratch/run/flex-needs-repair ]] ||
  fail "a keyboard that stays away after a pen pairing mid-reconnect is retried, with the radio left alone, and not marked"

# A pen pairing that begins during the fifth try, just before the controller
# reset, is not cut off by it.
flex_reset; flex_bond; echo "7 on" >"$scratch/bt/privacy-later"
flex denali reconnect
! flex_did "btmgmt power off" || fail "the controller is not reset while a pen is pairing"

# Pen pairings that keep coming do not keep the job running.
flex_reset; flex_bond; echo 0 >"$scratch/bt/privacy-cycle"
flex denali reconnect
(( $(grep -c "^connect $keyboard" "$scratch/bt/log") <= 40 )) ||
  fail "a reconnect gives up after a few pen pairings in a row"

flex_reset; flex_attach; flex_bond
flex denali reconnect
! flex_did "connect $keyboard" || fail "an attached keyboard is not connected over Bluetooth"

# Pen pairing. The stub bluetoothctl acts like BlueZ: a pen paired before
# advertises only as changes to its device (no name), a pen that is not shows
# up as a new device, and a pen still bonded refuses to pair again. With
# prompts, other devices ask to pair, confirm a passkey and use a service while
# the pen pairs, and each answer is logged; the pen's own pairing asks nothing,
# as BlueZ accepts a Just Works pairing that `pair` started. The stub btmgmt
# keeps LE privacy's state, and the log records it at the pairing.
penbin=$scratch/penbin; pen_state=$scratch/pen; mkdir -p "$penbin"
pen=AA:BB:CC:DD:EE:01
cat >"$penbin/bluetoothctl" <<'STUB'
#!/bin/bash
s=$PEN_STATE; pen=AA:BB:CC:DD:EE:01
if (( $# )); then
  echo "$*" >>"$s/log"
  case $1 in
    show) printf 'Controller X\n\tPowered: yes\n\tPairable: no\n' ;;
    devices) [[ -e $s/bonded ]] && echo "Device $pen Surface Slim Pen 2" ;;
    info) if [[ -e $s/bonded ]]; then printf '\tPaired: yes\n\tBonded: yes\n\tBattery Percentage: 0x55 (85)\n'
          else printf '\tPaired: no\n'; fi ;;
    remove) rm -f "$s/bonded" ;;
  esac
  exit 0
fi
while read -r cmd arg; do
  case "$cmd $arg" in
    'scan le')
      [[ -e $s/battery-only ]] && echo "[CHG] Device $pen Battery Percentage: 0x55 (85)"
      if [[ -e $s/advertising ]]; then
        if [[ -e $s/bonded ]]; then echo "[CHG] Device $pen RSSI: 0xffffffc4 (-60)"
        else echo "[NEW] Device $pen Surface Slim Pen 2"; fi
      fi ;;
    "pair $pen")
      echo "pair" >>"$s/log"
      echo "pair privacy=$([[ -e $s/privacy ]] && echo on || echo off)" >>"$s/log"
      echo "Attempting to pair with $pen"
      if [[ -e $s/prompts ]]; then
        echo "[NEW] Device 11:22:33:44:55:66 11-22-33-44-55-66"
        for prompt in "Accept pairing" "Confirm passkey 123456" "Authorize service 00001812-0000-1000-8000-00805f9b34fb"; do
          echo "[agent] $prompt (yes/no):"
          read -r answer; echo "answered $answer" >>"$s/log"
        done
        echo "[CHG] Device $pen Connected: yes"
      fi
      if [[ -e $s/bonded ]]; then echo "Failed to pair: org.bluez.Error.AlreadyExists"
      else touch "$s/bonded"; echo "Pairing successful"; fi ;;
    'quit ') exit 0 ;;
  esac
done
STUB
cat >"$penbin/btmgmt" <<'STUB'
#!/bin/bash
s=$PEN_STATE
case $1 in
  info) printf 'hci0:\tPrimary controller\n\tcurrent settings: powered le%s \n' "$([[ -e $s/privacy ]] && echo ' privacy')" ;;
  privacy) echo "btmgmt privacy $2" >>"$s/log"
           if [[ $2 == on ]]; then touch "$s/privacy"; else rm -f "$s/privacy"; fi ;;
esac
exit 0
STUB
printf '#!/bin/bash\n[[ $1 == -v ]] && exit 0\nexec "$@"\n' >"$penbin/sudo"
chmod +x "$penbin"/*
cat >"$scratch/pen-pair.py" <<'EOF'
import importlib.machinery, importlib.util, sys
sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader('pen_pair', sys.argv[1])
spec = importlib.util.spec_from_loader('pen_pair', loader)
pen_pair = importlib.util.module_from_spec(spec)
loader.exec_module(pen_pair)
pen_pair.WAIT = 1.0
pen_pair.time.sleep = lambda _: None
sys.exit(pen_pair.main())
EOF
pen_reset() { rm -rf "$pen_state"; mkdir -p "$pen_state"; : >"$pen_state/log"; }
# pen_pair ANSWERS: run the script, answering its prompts with ANSWERS.
pen_pair() {
  PATH="$penbin:$PATH" PEN_STATE=$pen_state python3 "$scratch/pen-pair.py" \
    "$package_dir/surface-pro-11-pen-pair" <<<"$1" >/dev/null 2>&1
}
pen_removed() { grep -qx "remove $pen" "$pen_state/log"; }
# Privacy starts off; every run turns it back off, however it ends.
privacy_restored() { [[ ! -e $pen_state/privacy ]]; }

pen_reset; touch "$pen_state/bonded" "$pen_state/advertising"
! pen_pair n || fail "declining the pen found ends without pairing"
[[ -e $pen_state/bonded ]] && ! pen_removed || fail "a declined pen keeps its bond"
grep -qx "btmgmt privacy on" "$pen_state/log" && privacy_restored ||
  fail "privacy goes on for the search and off again after a declined pen"

pen_reset; touch "$pen_state/bonded"
! pen_pair "" || fail "no pen found is a failure"
[[ -e $pen_state/bonded ]] && ! pen_removed || fail "a run that finds no pen keeps the paired pen"
privacy_restored || fail "privacy is off again after a run that finds no pen"

pen_reset; touch "$pen_state/bonded" "$pen_state/battery-only"
! pen_pair y || fail "a connected pen's battery report is not a pen in pairing mode"
[[ -e $pen_state/bonded ]] || fail "a connected pen that is not in pairing mode keeps its bond"

pen_reset; touch "$pen_state/bonded" "$pen_state/advertising"
pen_pair y || fail "a pen paired before pairs again once approved"
pen_removed && grep -qx pair "$pen_state/log" && grep -qx "trust $pen" "$pen_state/log" ||
  fail "an approved pen loses its old bond, then pairs and is trusted"
(( $(grep -cx pair "$pen_state/log") == 1 )) || fail "the old bond goes before the pairing, not after a refusal"

pen_reset; touch "$pen_state/advertising"
pen_pair y || fail "a new pen pairs once approved"
! pen_removed || fail "pairing a new pen removes nothing"
grep -qx "pair privacy=on" "$pen_state/log" && privacy_restored ||
  fail "the pen pairs with privacy on, and privacy is off again afterwards"

pen_reset; touch "$pen_state/advertising" "$pen_state/prompts"
pen_pair y || fail "a new pen pairs while other devices ask to pair"
(( $(grep -cx "answered no" "$pen_state/log") == 3 )) && ! grep -q "answered yes" "$pen_state/log" ||
  fail "every agent prompt is turned down while the pen pairs"
privacy_restored || fail "privacy is off again after a pairing with prompts"

pen_reset; echo on >"$pen_state/privacy"; touch "$pen_state/advertising"
pen_pair y || fail "a new pen pairs while privacy is already on"
[[ -e $pen_state/privacy ]] && ! grep -q "btmgmt privacy" "$pen_state/log" ||
  fail "privacy that was on before stays on, untouched"

for tool in surface-pro-11-flex-pair surface-pro-11-pen-pair; do
  python -c 'import ast, sys; ast.parse(open(sys.argv[1]).read())' "$package_dir/$tool" ||
    fail "$tool is valid Python"
done
python - "$package_dir/51-surface-pro-11-speakers.conf" <<'CHECK' || fail "the speaker card's outputs start at unity gain behind the limiters"
import re, sys
conf = open(sys.argv[1]).read()
rule = re.search(r'device\.name = "alsa_card\.platform-sound".*?update-props = \{(.*?)\}', conf, re.S)
sys.exit(0 if rule and re.search(r'device\.routes\.default-sink-volume = 1\.0\b', rule.group(1)) else 1)
CHECK
for unit in surface-pro-11-flex-autopair surface-pro-11-flex-reconnect; do
  grep -qx 'ConditionFirmware=device-tree-compatible(microsoft,denali)' "$package_dir/$unit.service" ||
    fail "$unit runs only on the Surface Pro 11"
  grep -q "start $unit.service" "$package_dir/70-surface-pro-11-flex-keyboard.rules" ||
    fail "attaching or detaching the keyboard starts $unit"
done

# Touchpad: after resume a job of its own puts the attached keyboard's touchpad
# back in touchpad mode. systemd-run is a stub that records what it was asked to
# run.
cat >"$bin/systemd-run" <<'STUB'
#!/bin/bash
echo "systemd-run $*" >>"$TOUCHPAD_LOG"
STUB
chmod +x "$bin/systemd-run"
touchpad_sleep() {
  : >"$scratch/touchpad.log"
  PATH="$bin:$PATH" TOUCHPAD_LOG="$scratch/touchpad.log" SP11_TOUCHPAD_COMPATIBLE="$scratch/$1" \
    python "$package_dir/surface-pro-11-touchpad-mode-sleep" "${@:2}"
}
touchpad_sleep denali post suspend
grep -q -- "--no-block .*surface-pro-11-touchpad-mode-sleep check$" "$scratch/touchpad.log" ||
  fail "after resume the touchpad is checked in a job that does not hold up the resume"
touchpad_sleep denali pre suspend
[[ ! -s $scratch/touchpad.log ]] || fail "the touchpad hook acts only after resume"
touchpad_sleep other post suspend
[[ ! -s $scratch/touchpad.log ]] || fail "the touchpad hook does nothing on other hardware"

# The touchpad's mode and switches, read and written through a fake hidraw node.
touchpad="$scratch/touchpad/0019:045E:0C8D.0005"
mkdir -p "$touchpad/hidraw/hidraw4" "$scratch/drivers/hid-multitouch" "$scratch/dev"
ln -s "$scratch/drivers/hid-multitouch" "$touchpad/driver"
: >"$scratch/dev/hidraw4"
# The touchpad's Device Configuration collection, as the keyboard reports it.
printf '\x05\x0d\x09\x0e\xa1\x01\x85\x84\x09\x22\xa1\x02\x09\x52\x15\x00\x25\x0a\x75\x08\x95\x01\xb1\x02\xc0\x09\x22\xa1\x00\x85\x85\x09\x57\x09\x58\x75\x01\x95\x02\x25\x01\xb1\x02\x95\x06\xb1\x03\xc0\xc0' \
  >"$scratch/config.rdesc"
cp "$scratch/config.rdesc" "$touchpad/report_descriptor"
touchpad_check() { # $1 = Input Mode, $2 = switch report byte, $3 = reply length
  python - "$package_dir/surface-pro-11-touchpad-mode-sleep" "$scratch" "$@" <<'EOF'
import sys
hook = {'__name__': 'hook'}
exec(open(sys.argv[1]).read(), hook)
scratch, mode, switches, length = sys.argv[2], int(sys.argv[3], 0), int(sys.argv[4], 0), int(sys.argv[5])
hook['HID'], hook['DEV'] = scratch + '/touchpad', scratch + '/dev'
report = {0x84: mode, 0x85: switches}

class Fcntl:
    def ioctl(self, fd, request, buf):
        nr = request & 0xff
        if nr == 0x07:
            buf[1] = report[buf[0]]
            return length
        print(f'set {buf.hex()}')
        return len(buf)

hook['fcntl'] = Fcntl()
try:
    print(hook['check']('0019:045E:0C8D.0005') or 'left alone')
except OSError as e:
    print(f'error {e}')
EOF
}
[[ $(touchpad_check 3 0x17 2) == "left alone" ]] ||
  fail "a touchpad in touchpad mode with both switches on is left alone"
[[ $(touchpad_check 0 0x17 2) == $'set 8403\nset 8517\nresumed in input mode 0 with switches 0x17, restored touchpad mode' ]] ||
  fail "a touchpad in mouse mode is put back in touchpad mode, keeping the rest of the switch report"
[[ $(touchpad_check 3 0x14 2) == $'set 8403\nset 8517\n'* ]] ||
  fail "a touchpad left with its surface and button switches off gets them back"
[[ $(touchpad_check 0 0x17 1) == "error short reply to feature report 0x84" ]] ||
  fail "a short reply to the mode read changes nothing"
printf '\x05\x0d\x09\x0e\xa1\x01\x85\x84\x09\x22\xa1\x02\x09\x52\x15\x00\x25\x0a\x75\x10' >"$touchpad/report_descriptor"
[[ $(touchpad_check 0 0x17 2) == "left alone" ]] ||
  fail "a touchpad whose configuration reports are laid out differently is left alone"

cp "$scratch/config.rdesc" "$touchpad/report_descriptor"
rm -rf "$touchpad/hidraw/hidraw4"
[[ $(SP11_TOUCHPAD_COMPATIBLE="$scratch/denali" SP11_TOUCHPAD_HID="$scratch/touchpad" SP11_TOUCHPAD_SETTLE=0 \
  SP11_TOUCHPAD_TRIES=1 python "$package_dir/surface-pro-11-touchpad-mode-sleep" check 2>&1) == \
  "surface-pro-11-touchpad-mode: 0019:045E:0C8D.0005 gave up: IndexError"* ]] ||
  fail "a touchpad that goes away during the check is reported, not a crash"

grep -q '^MatchBus=bluetooth$' "$package_dir/50-surface-pro-11-flex-keyboard.quirks" &&
  grep -q '^MatchProduct=0x0C7A$' "$package_dir/50-surface-pro-11-flex-keyboard.quirks" &&
  grep -q '^AttrTPKComboLayout=below$' "$package_dir/50-surface-pro-11-flex-keyboard.quirks" ||
  fail "the detached keyboard's touchpad gets palm rejection"
grep -q '^AttrEventCode=-BTN_RIGHT$' "$package_dir/50-surface-pro-11-flex-keyboard.quirks" ||
  fail "the detached keyboard's clickpad hides its right button, like the attached one"
grep -q 'usr/share/libinput/50-surface-pro-11-flex-keyboard.quirks' "$package_dir/PKGBUILD" ||
  fail "the touchpad quirk is installed where libinput reads quirks"

# Exercise the real request and cache logic with a simulated Surface EC.
python - "$package_dir/surface-pro-11-battery-info" "$scratch/cycle-count" <<'PY'
import ctypes
from pathlib import Path
import runpy
import struct
import sys
from unittest.mock import patch

refresh = runpy.run_path(sys.argv[1])["refresh"]
output = Path(sys.argv[2])

def update(cycles, *, status=0, length=119, revision=0):
    def ioctl(fd, command, request):
        assert command == 0xC028A501
        assert len(request) == 40
        assert request[:24] == bytes([2, 1, 2, 1, 1]) + bytes(19)
        address, capacity = struct.unpack_from("<QH", request, 24)
        assert capacity == 119
        reply = struct.pack("<B15I", revision, 0, 51480, 47370, 1, 7580, 0, 0,
                            cycles, 1000, 0, 0, 1000, 1000, 10, 10) + bytes(58)
        ctypes.memmove(address, reply, min(length, capacity))
        struct.pack_into("<h", request, 6, status)
        struct.pack_into("<H", request, 32, length)

    with patch("fcntl.ioctl", ioctl):
        refresh("/dev/null", output)

update(0)
assert output.read_bytes() == b"0\n"
update(0x10203)
assert output.read_bytes() == b"66051\n"
assert output.stat().st_mode & 0o777 == 0o644
for invalid in ({"length": 32}, {"length": 118}, {"length": 120}, {"revision": 1}, {"status": -5}):
    try:
        update(148, **invalid)
    except (ValueError, OSError):
        pass
    else:
        raise AssertionError(f"accepted invalid EC reply {invalid}")
    assert output.read_bytes() == b"66051\n"
update(0xFFFFFFFF)
assert not output.exists()
update(0xFFFFFFFF)
assert not output.exists()
PY

grep -q 'timers.target.wants/surface-pro-11-battery-info.timer' "$package_dir/PKGBUILD" ||
  fail "the cycle count timer is enabled by the package"
for unit in service timer; do
  grep -Fxq 'ConditionFirmware=device-tree-compatible(microsoft,denali)' \
    "$package_dir/surface-pro-11-battery-info.$unit" ||
    fail "the battery $unit runs only on the Surface Pro 11"
done

# USB runtime PM helper: only allow on booted Denali DTs with the fixed
# usb_1_ss0 AggreNoC AXI clocks (0, 1) and never on live/Try ISOs.
usb_dt="$scratch/usb-dt"
make_usb_dt() {
  local dir=$1 compat=$2 north=$3 south=$4
  rm -rf "$dir"
  mkdir -p "$dir/soc@0/usb@a600000"
  printf '%s' "$compat" | tr ';' '\0' >"$dir/compatible"
  printf 'cfg_noc\0core\0iface\0sleep\0mock_utmi\0noc_aggr\0noc_aggr_north\0noc_aggr_south\0noc_sys\0' \
    >"$dir/soc@0/usb@a600000/clock-names"
  python3 - "$dir/soc@0/usb@a600000/clocks" "$north" "$south" <<'PY'
import struct, sys
path, north, south = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
pairs = [(0x3b, 0x19), (0x3b, 0x105), (0x3b, 0x05), (0x3b, 0x10a),
         (0x3b, 0x107), (0x3b, 0x0b), (0x3b, north), (0x3b, south), (0x3b, 0xec)]
with open(path, "wb") as f:
    for phandle, clk_id in pairs:
        f.write(struct.pack(">II", phandle, clk_id))
PY
}

usb_ready() {
  SP11_USB_PM_DT_ROOT="$1" SP11_USB_PM_ARCHISO="$2" \
    python3 "$package_dir/surface-pro-11-usb-pm-ready"
}

make_usb_dt "$usb_dt" 'microsoft,denali-lcd;microsoft,denali;qcom,x1p64100;qcom,x1e80100;' 0 1
usb_ready "$usb_dt" "$scratch/no-archiso" ||
  fail "USB runtime PM helper allows fixed Surface Pro 11 LCD DT"

make_usb_dt "$usb_dt" 'microsoft,denali-oled;microsoft,denali;qcom,x1e80100;' 0 1
usb_ready "$usb_dt" "$scratch/no-archiso" ||
  fail "USB runtime PM helper allows fixed Surface Pro 11 OLED DT"

make_usb_dt "$usb_dt" 'microsoft,denali-lcd;microsoft,denali;qcom,x1p64100;qcom,x1e80100;' 29 30
if usb_ready "$usb_dt" "$scratch/no-archiso"; then
  fail "USB runtime PM helper rejects unfixed stock usb_1_ss0 AHB clocks (29, 30)"
fi

make_usb_dt "$usb_dt" 'lenovo,yoga-slim7x;qcom,x1e80100;' 0 1
if usb_ready "$usb_dt" "$scratch/no-archiso"; then
  fail "USB runtime PM helper rejects non-Denali DT"
fi

make_usb_dt "$usb_dt" 'microsoft,denali-lcd;microsoft,denali;qcom,x1p64100;qcom,x1e80100;' 0 1
mkdir -p "$scratch/archiso-present"
if usb_ready "$usb_dt" "$scratch/archiso-present"; then
  fail "USB runtime PM helper refuses live/Try ISO sessions"
fi

if command -v udevadm >/dev/null 2>&1; then
  udevadm verify --no-style "$package_dir/60-surface-pro-11-usb-runtime-pm.rules" >/dev/null ||
    fail "USB runtime PM udev rule passes udevadm verify"
fi

grep -qx 'ACTION!="add|bind|change", GOTO="surface_pro_11_usb_pm_end"' \
  "$package_dir/60-surface-pro-11-usb-runtime-pm.rules" ||
  fail "USB runtime PM udev rule handles add, bind, and change events"

grep -Fq 'PROGRAM!="/usr/lib/surface-pro-11-support/surface-pro-11-usb-pm-ready"' \
  "$package_dir/60-surface-pro-11-usb-runtime-pm.rules" ||
  fail "USB runtime PM udev rule guards on surface-pro-11-usb-pm-ready"

echo "ok - microsoft-surface-pro-11-support verifies its hardware setup"
