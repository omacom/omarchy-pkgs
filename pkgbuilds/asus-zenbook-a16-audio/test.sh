#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

source "$package_dir/PKGBUILD"
[[ " ${arch[*]} " == " aarch64 " && " ${groups[*]} " == *" omarchy-platform-qualcomm "* ]] ||
  fail "the package is tagged Qualcomm-only for aarch64"

# makepkg runs build()/package() in $srcdir; stand in a built topology so the
# unit test need not fetch the audioreach tree. makepkg itself checks the blob's
# sha256 in build().
srcdir="$scratch/src"
mkdir -p "$srcdir"
cp "$package_dir"/ucm-asus-zenbook-a16.conf "$package_dir"/GLYMUR-ASUS-Zenbook-A16-UX3607OA-HiFi.conf \
  "$package_dir"/60-asus-zenbook-a16-soundwire.rules "$package_dir"/60-asus-zenbook-a16-soft-volume.conf \
  "$package_dir"/60-asus-zenbook-a16-node-names.conf "$package_dir"/README.package.md "$srcdir/"
printf 'stub\n' >"$srcdir/GLYMUR-ASUS-Zenbook-A16-UX3607OA-tplg.bin"

pkgdir="$scratch/pkg"
(cd "$srcdir" && package_asus-zenbook-a16-audio)

# The board topology is built here and overrides linux-firmware-qcom's CRD
# copy under updates/, so there is no file conflict with that package.
topology="$pkgdir/usr/lib/firmware/updates/qcom/glymur/GLYMUR-ASUS-Zenbook-A16-UX3607OA-tplg.bin"
[[ -f $topology && ! -L $topology ]] || fail "the board topology is installed under updates/"
[[ ! -e $pkgdir/usr/lib/firmware/qcom/glymur ]] ||
  fail "the package does not own the linux-firmware-qcom path"
built_depends=$(cd "$package_dir" && package_asus-zenbook-a16-audio >/dev/null 2>&1; printf '%s\n' "${depends[@]}")
grep -qxF 'linux-firmware-qcom>=20261019-1.1' <<<"$built_depends" ||
  fail "the built package needs the linux-firmware-qcom that ships the base topology"
grep -qxF 'linux-omarchy>=7.3.8-5' <<<"$built_depends" ||
  fail "the built package needs the linux-omarchy with WCD9378 headset detection"

ucm="$pkgdir/usr/share/alsa/ucm2/conf.d/glymur/ASUSTeKCOMPUTERINC.-ZenbookA16UX3607OA-1.0-UX3607OA.conf"
[[ -f $ucm && ! -L $ucm ]] || fail "the UCM profile is a file"
hifi="$pkgdir/usr/share/alsa/ucm2/glymur/GLYMUR-ASUS-Zenbook-A16-UX3607OA-HiFi.conf"
[[ -f $hifi && ! -L $hifi ]] || fail "the board HiFi is a file"
grep -qF 'File "/glymur/GLYMUR-ASUS-Zenbook-A16-UX3607OA-HiFi.conf"' "$ucm" ||
  fail "the UCM profile uses the board HiFi"
# The card profile restates the CRD's includes (and its own File line), so a
# CRD change does not silently drift away from this one.
crd=/usr/share/alsa/ucm2/Qualcomm/glymur/GLYMUR-CRD.conf
if [[ -f $crd ]]; then
  while IFS= read -r line; do
    [[ -z ${line//[[:space:]]/} || $line == \#* || ${line//[[:space:]]/} == File* ]] && continue
    grep -qxF -- "$line" "$ucm" || fail "the UCM profile restates the CRD profile: $line"
  done <"$crd"
fi
grep -qF 'SectionDevice."HDMI0"' "$hifi" || fail "the HiFi defines HDMI0"
grep -qF 'SectionDevice."HDMI1"' "$hifi" || fail "the HiFi defines HDMI1"
grep -qF 'SectionDevice."HDMI2"' "$hifi" || fail "the HiFi defines HDMI2"
grep -qF 'JackControl "DP0 Jack"' "$hifi" || fail "HDMI0 uses the DP0 jack"
grep -qF 'JackControl "DP1 Jack"' "$hifi" || fail "HDMI1 uses the DP1 jack"
grep -qF 'JackControl "DP2 Jack"' "$hifi" || fail "HDMI2 uses the DP2 jack"
grep -qF 'JackControl "Headphone Jack"' "$hifi" || fail "Headphones uses the headphone jack"
grep -qF 'JackControl "Mic Jack"' "$hifi" || fail "Headset uses the mic jack"
grep -qF 'JackHWMute "Mic"' "$hifi" || fail "the Headset device mutes the built-in microphone"

# Stock A16 safety: optional devices and their verb routes must be behind a
# ControlExists guard, or ACP's probe of an unopenable PCM rejects the whole
# HiFi profile and takes the speakers down.
grep -qF 'Control "name='"'"'RX_CODEC_DMA_RX_0 Audio Mixer MultiMedia5'"'"'"' "$hifi" ||
  fail "Headphones is guarded on its topology route"
grep -qF 'Control "name='"'"'FU 6 Channel Switch'"'"'"' "$hifi" ||
  fail "Headphones is guarded on the SDCA amp"
grep -qF 'Control "name='"'"'MultiMedia6 Mixer TX_CODEC_DMA_TX_3'"'"'"' "$hifi" ||
  fail "Headset is guarded on its topology route"
grep -qF 'Control "name='"'"'SU 35'"'"'"' "$hifi" ||
  fail "Headset is guarded on the SDCA selector"
grep -qF "Control \"iface=CARD,name='DP0 Jack'\"" "$hifi" || fail "HDMI0 is guarded on the DP0 jack"
grep -qF "Control \"iface=CARD,name='DP1 Jack'\"" "$hifi" || fail "HDMI1 is guarded on the DP1 jack"
grep -qF "Control \"iface=CARD,name='DP2 Jack'\"" "$hifi" || fail "HDMI2 is guarded on the DP2 jack"

# The base verb carries the always-present speaker/DMIC routes and the three
# DisplayPort routes. ACP opens the DP PCMs even with nothing plugged; without
# the route the open fails with "no backend DAIs enabled" and one -EINVAL
# rejects the whole HiFi profile. Only the WCD routes are device-only.
verb=$(sed -n '/^SectionVerb {/,/^}/p' "$hifi")
grep -qF "cset \"name='WSA_CODEC_DMA_RX_0 Audio Mixer MultiMedia1' 1\"" <<<"$verb" ||
  fail "the base verb enables the speaker route"
grep -qF "cset \"name='MultiMedia2 Mixer VA_CODEC_DMA_TX_0' 1\"" <<<"$verb" ||
  fail "the base verb enables the DMIC route"
for route in "DISPLAY_PORT_RX_0 Audio Mixer MultiMedia3" "DISPLAY_PORT_RX_1 Audio Mixer MultiMedia4" "DISPLAY_PORT_RX_2 Audio Mixer MultiMedia7"; do
  grep -qF "cset \"name='$route' 1\"" <<<"$verb" ||
    fail "the base verb enables the $route route"
done
if grep -qE "cset \"name='(RX_CODEC_DMA_RX_0 Audio Mixer|MultiMedia6 Mixer)" <<<"$verb"; then
  fail "the base verb enables the WCD route unconditionally"
fi

# A14 parity: the headphone amp is at full scale and both decimators feed the
# two-channel headset capture. The headset mic is at 84 (0 dB), like the A14.
grep -qF "name='FU 6 Channel Volume' 100%" "$hifi" || fail "the headphone amp is not muted"
grep -qF "name='TX_DEC0 Volume' 84" "$hifi" || fail "headset mic left is at 84"
grep -qF "name='TX_DEC1 Volume' 84" "$hifi" || fail "headset mic right is at 84"
grep -qF "name='RX_RX0 Digital Volume' 84" "$hifi" || fail "headphone left volume is 0 dB"
grep -qF "name='RX_RX1 Digital Volume' 84" "$hifi" || fail "headphone right volume is 0 dB"
grep -qF "name='TX DEC1 MUX' SWR_MIC" "$hifi" || fail "headset right channel is fed"
grep -qF "name='TX SMIC MUX1' SWR_MIC0" "$hifi" || fail "headset right channel uses SWR_MIC0"
grep -qF "name='TX DEC1 MUX' MSM_DMIC" "$hifi" || fail "headset disable restores DEC1"

rules="$pkgdir/usr/lib/udev/rules.d/60-asus-zenbook-a16-soundwire.rules"
[[ -f $rules ]] || fail "the SoundWire udev rule is installed"
grep -q 'ATTR{\[dmi/id\]board_name}=="UX3607OA"' "$rules" ||
  fail "the SoundWire udev rule only applies to the Zenbook A16"
grep -q 'KERNEL=="6c80000.soundwire|6ca0000.soundwire"' "$rules" ||
  fail "the SoundWire udev rule covers both WSA controllers"
grep -q 'ATTR{power/control}="on"' "$rules" ||
  fail "the SoundWire udev rule keeps the controllers awake"
if command -v udevadm >/dev/null; then
  udevadm verify --no-style "$rules" >/dev/null 2>&1 || fail "the SoundWire udev rule parses"
fi

wp="$pkgdir/usr/share/wireplumber/wireplumber.conf.d/60-asus-zenbook-a16-soft-volume.conf"
[[ -f $wp ]] || fail "the WirePlumber soft-volume rule is installed"
grep -q 'api.alsa.card.longname = "ASUSTeKCOMPUTERINC.-ZenbookA16UX3607OA-1.0-UX3607OA"' "$wp" ||
  fail "the soft-volume rule only applies to the Zenbook A16's card"
grep -q 'api.alsa.soft-mixer = true' "$wp" || fail "the soft-volume rule switches to software volume"

wp_names="$pkgdir/usr/share/wireplumber/wireplumber.conf.d/60-asus-zenbook-a16-node-names.conf"
[[ -f $wp_names ]] || fail "the WirePlumber node-name rule is installed"
for name in 'Speaker' 'Microphone' 'HDMI0 (USB-C)' 'HDMI1 (USB-C)' 'HDMI2 (onboard)' 'Headphones' 'Headset microphone'; do
  grep -qF "node.nick = \"$name\"" "$wp_names" || fail "the node-name rule names $name"
done
[[ $(grep -c 'session.suspend-timeout-seconds = 2' "$wp_names") -eq 5 ]] ||
  fail "the five playback node rules suspend after 2 s"

# MultiMedia1 (speakers, soft-volume) and MultiMedia2 (DMICs) advertise S24_LE
# alongside S16_LE (matching q6apm-dai); MultiMedia5 stays S16_LE because
# WCD9378 SDCA IT 41 rejects 48000Hz, 24bits with -EINVAL.
m4_src="$package_dir/GLYMUR-ASUS-Zenbook-A16-UX3607OA.m4"
grep -A1 'FRONTEND_DAI_MULTIMEDIA1,' "$m4_src" | grep -qF '`S24_LE,S16_LE'"'" ||
  fail "MultiMedia1 advertises S24_LE,S16_LE"
grep -A1 'FRONTEND_DAI_MULTIMEDIA2,' "$m4_src" | grep -qF '```S24_LE,S16_LE'"'''" ||
  fail "MultiMedia2 advertises S24_LE,S16_LE"
grep -A1 'FRONTEND_DAI_MULTIMEDIA5,' "$m4_src" | grep -qF '`S16_LE'"'" ||
  fail "MultiMedia5 keeps S16_LE for WCD9378 SDCA IT 41"

echo "ok - asus-zenbook-a16-audio"
