#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

[[ -f $package_dir/PKGBUILD ]] || fail "the package has a PKGBUILD"
# shellcheck source=PKGBUILD disable=SC2154  # arch, groups and source come from the PKGBUILD
source "$package_dir/PKGBUILD"
[[ " ${arch[*]} " == " x86_64 " ]] || fail "the package is x86_64 only"
[[ -z ${groups+set} ]] || (( ${#groups[@]} == 0 )) || fail "the package belongs to no platform group"

# makepkg runs package() in $srcdir; stand in a built topology so the unit
# test need not fetch SOF. build() itself checks the topology's sha256.
srcdir="$scratch/src"
mkdir -p "$srcdir"
for f in "${source[@]}"; do
  [[ $f == *::* ]] && continue
  cp -r "$package_dir/$f" "$srcdir/"
done
printf 'stub\n' >"$srcdir/huawei-vghh-quad.tplg"

pkgdir="$scratch/pkg"
(cd "$srcdir" && package)

topology="$pkgdir/usr/lib/firmware/intel/sof-ipc4-tplg/huawei-vghh-quad.tplg"
[[ -f $topology && ! -L $topology ]] || fail "the four-channel topology is installed"

modprobe="$pkgdir/usr/lib/modprobe.d/huawei-vghh-audio.conf"
[[ -f $modprobe ]] || fail "the modprobe option is installed"
grep -vE '^[[:space:]]*(#|$)' "$modprobe" | grep -qxF 'options snd_sof tplg_filename=huawei-vghh-quad.tplg' ||
  fail "the modprobe option selects the shipped topology"
(( $(grep -cvE '^[[:space:]]*(#|$)' "$modprobe") == 1 )) || fail "the modprobe file sets nothing else"

# The amplifier script's own unit tests (fail if none ran).
unit_log="$scratch/unittest.log"
python3 -m unittest discover -s "$package_dir/tests" -p 'test_*.py' >"$unit_log" 2>&1 ||
  { cat "$unit_log" >&2; fail "the Python unit tests pass"; }
grep -qE '^Ran [1-9][0-9]* tests?' "$unit_log" || fail "the Python unit tests ran"

amp_init="$pkgdir/usr/lib/huawei-vghh-audio/amp-init"
[[ -f $amp_init && -x $amp_init ]] || fail "amp-init is installed executable"
grep -qx 'ExecStart=/usr/lib/huawei-vghh-audio/amp-init' "$pkgdir/usr/lib/systemd/system/huawei-vghh-amp.service" ||
  fail "the amplifier unit runs the installed amp-init"
! grep -q '^ExecStartPre=' "$pkgdir/usr/lib/systemd/system/huawei-vghh-amp.service" ||
  fail "the amplifier unit does not modprobe in ExecStartPre"
grep -qx 'i2c-dev' "$pkgdir/usr/lib/modules-load.d/huawei-vghh-audio.conf" || fail "i2c-dev is loaded at boot"

# Enabled statically, so it works in a chroot install with no systemd running,
# and runs again after every resume.
for target in multi-user suspend hibernate suspend-then-hibernate; do
  link="$pkgdir/usr/lib/systemd/system/$target.target.wants/huawei-vghh-amp.service"
  [[ -L $link && $(readlink "$link") == "../huawei-vghh-amp.service" ]] ||
    fail "the amplifier unit is wanted by $target.target"
done

fake_sys="$scratch/sys"
mkdir -p "$fake_sys/class/dmi/id" "$fake_sys/bus/i2c/devices/i2c-HWSP0001:00" "$fake_sys/bus/i2c/devices/i2c-HWSP0001:01"
echo VGHH-XX >"$fake_sys/class/dmi/id/product_name"
echo VGHH-XX-PCB >"$fake_sys/class/dmi/id/board_name"
(( $(HUAWEI_VGHH_SYSFS="$fake_sys" "$amp_init" --dry-run | grep -c 'would write') == 3 )) ||
  fail "amp-init --dry-run plans writes to all three amplifiers"

# WirePlumber rules: every match names this board, so the generic Meteor Lake
# SOF card on any other laptop is never touched.
board='api.alsa.card.longname = "HUAWEI-VGHH_XX-M1010-VGHH_XX_PCB"'
wp_dir="$pkgdir/usr/share/wireplumber/wireplumber.conf.d"
for name in soft-volume pro-audio keepalive; do
  [[ -f $wp_dir/60-huawei-vghh-$name.conf ]] || fail "the $name WirePlumber rule is installed"
done
for conf in "$wp_dir"/60-huawei-vghh-*.conf; do
  matches=$(grep -c 'matches = \[' "$conf")
  (( matches > 0 )) || fail "$(basename "$conf") has rules"
  while IFS= read -r line; do
    [[ $line == *"$board"* ]] || fail "$(basename "$conf") matches only on this board: $line"
  done < <(grep -E '^[[:space:]]*\{[[:space:]]*(api|device|node|alsa)\.' "$conf")
  (( $(grep -cF "$board" "$conf") >= matches )) || fail "$(basename "$conf") names the board in every match"
done
grep -qF 'device.profile = "pro-audio"' "$wp_dir/60-huawei-vghh-pro-audio.conf" || fail "the card is pinned to Pro Audio"
grep -qF 'node.description = "Raw speakers (unfiltered - do not use)"' "$wp_dir/60-huawei-vghh-pro-audio.conf" ||
  fail "the raw speaker output is labelled do not use"
grep -qF 'api.alsa.soft-mixer = true' "$wp_dir/60-huawei-vghh-soft-volume.conf" || fail "the card uses software volume"
grep -qF 'session.suspend-timeout-seconds = 0' "$wp_dir/60-huawei-vghh-keepalive.conf" || fail "the speaker output never suspends"

# Session check: stand-in commands log every call, so the test can tell what
# the script would have done.
session="$package_dir/speakers-session"
[[ -f $session ]] || fail "the session check exists"
stubs="$scratch/stubs"
calls="$scratch/calls.log"
mkdir -p "$stubs"
for cmd in amixer notify-send pw-cli systemctl sleep; do
  printf '#!/bin/bash\necho "%s $*" >>"%s"\n' "$cmd" "$calls" >"$stubs/$cmd"
done
# pactl lists the tuning sink only when FAKE_TUNING_SINK=1.
# shellcheck disable=SC2016  # the stub's $* and $FAKE_TUNING_SINK expand when it runs
printf '#!/bin/bash\necho "pactl $*" >>"%s"\n[[ ${FAKE_TUNING_SINK:-0} == 1 ]] && printf "57\\tomarchy_speaker_tuning\\tPipeWire\\n"\nexit 0\n' "$calls" >"$stubs/pactl"
chmod +x "$stubs"/*

tuning_case() {
  local fragment=$1 sink=$2 config="$scratch/config-$RANDOM"
  mkdir -p "$config/pipewire/omarchy-speaker-tuning.conf.d"
  [[ $fragment == 1 ]] && : >"$config/pipewire/omarchy-speaker-tuning.conf.d/90-tuning.conf"
  PATH="$stubs:$PATH" XDG_CONFIG_HOME="$config" FAKE_TUNING_SINK=$sink \
    bash -c 'source "$1"; tuning_problem' _ "$session"
}
out=$(tuning_case 0 0) && fail "a tuning switched off on purpose is not a problem"
[[ -z $out ]] || fail "a tuning switched off on purpose prints nothing"
tuning_case 1 1 >/dev/null && fail "a running tuning is not a problem"
out=$(tuning_case 1 0) || fail "an installed tuning without its sink is a problem"
[[ $out == "the Omarchy speaker tuning is installed but not running" ]] || fail "the failed-tuning message reads right: $out"

: >"$calls"
other_sys="$scratch/other-sys"
mkdir -p "$other_sys/class/dmi/id"
echo "MateBook D 15" >"$other_sys/class/dmi/id/product_name"
echo "BOHB-WAX9-PCB" >"$other_sys/class/dmi/id/board_name"
PATH="$stubs:$PATH" HUAWEI_VGHH_SYSFS="$other_sys" bash "$session" || fail "the session check exits 0 on other hardware"
! grep -qE '^(amixer|notify-send) ' "$calls" || fail "the session check touches nothing on other hardware"

! grep -q '/usr/local' "$session" || fail "the session check points at no /usr/local scripts"
! grep -q 'tuning off' "$session" || fail "the session check never recommends switching the tuning off"
grep -qx 'ExecStart=/usr/lib/huawei-vghh-audio/speakers-session' "$pkgdir/usr/lib/systemd/user/huawei-vghh-speakers.service" ||
  fail "the user unit runs the installed session check"
[[ -x $pkgdir/usr/lib/huawei-vghh-audio/speakers-session ]] || fail "the session check is installed executable"
link="$pkgdir/usr/lib/systemd/user/wireplumber.service.wants/huawei-vghh-speakers.service"
[[ -L $link && $(readlink "$link") == "../huawei-vghh-speakers.service" ]] ||
  fail "the session check runs with every user's WirePlumber"

[[ -f $pkgdir/usr/share/doc/huawei-vghh-audio/README.md ]] || fail "the package README is installed"
[[ -f $pkgdir/usr/share/licenses/huawei-vghh-audio/LICENSE ]] || fail "the licence is installed"
grep -q '^## Retirement' "$package_dir/README.package.md" || fail "the README says when each part can go"
grep -q 'HDMI / DisplayPort 1' "$package_dir/README.package.md" ||
  fail "the README says where sound goes when no tuning runs"

echo "ok - huawei-vghh-audio"
