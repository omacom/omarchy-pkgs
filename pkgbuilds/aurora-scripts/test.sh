#!/bin/bash
# aurora-scripts: update-m1n1-boot-ctxr.patch on the tag's update-m1n1. Where the
# system ESP has m1n1/boot-ctxr.bin (an M4 or later), update-m1n1 writes it the same
# image as boot.bin, and refuses both when that image overflows the 16 MiB slot.
set -euo pipefail

package_dir=$(realpath "${BASH_SOURCE[0]%/*}")
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  [[ $# -lt 2 ]] || printf '%s\n' "$2" >&2
  exit 1
}
pass() {
  echo "ok - $1"
}

# tests/update-m1n1.upstream is asahi-scripts 20261023's update-m1n1, byte for byte.
upstream=$package_dir/tests/update-m1n1.upstream
[[ $(sha256sum "$upstream" | cut -d' ' -f1) == "7a91a24aea0abe3e5df0d88b8681ed98ca9c9a9faac96201490e258bff232d53" ]] ||
  fail "tests/update-m1n1.upstream is not asahi-scripts 20261023's update-m1n1"
grep -Fqx "        update-m1n1-boot-ctxr.patch" "$package_dir/PKGBUILD" ||
  fail "the PKGBUILD does not list update-m1n1-boot-ctxr.patch as a source"

# /bin/sh is bash on Arch, which cleans up on SIGTERM by itself; dash needs the signal trap.
update_shell=${UPDATE_M1N1_SHELL:-sh}
work=$scratch/work
esp=$scratch/esp
mkdir -p "$work" "$scratch/bin" "$scratch/inputs"
cp "$upstream" "$work/update-m1n1"
(cd "$work" && patch -sNp1 <"$package_dir/update-m1n1-boot-ctxr.patch") || fail "the patch does not apply to the tag's update-m1n1"
# The script's fixed paths, pointed into the scratch tree.
sed -i -e "s#/run/.system-efi#$esp#g" -e "s#/run/m1n1.conf#$work/m1n1.conf#g" \
  -e "s#/etc/default/update-m1n1#$work/default#g" "$work/update-m1n1"
cat >"$work/functions.sh" <<EOF
warn() { echo "\$*" >&2; }
info() { :; }
mount_sys_esp() { echo "mount \$1" >>"$scratch/calls"; mkdir -p "\$1/m1n1"; }
EOF
cat >"$scratch/bin/umount" <<EOF
#!/bin/bash
echo "umount \$*" >>"$scratch/calls"
EOF
# CP_FAIL names a destination suffix cp refuses, to stand in for a full ESP;
# CP_TERM one at which update-m1n1 itself gets SIGTERM.
cat >"$scratch/bin/cp" <<'EOF'
#!/bin/bash
if [[ -n ${CP_FAIL:-} && ${!#} == *"$CP_FAIL" ]]; then
  echo "cp: no space left on device" >&2
  exit 1
fi
if [[ -n ${CP_TERM:-} && ${!#} == *"$CP_TERM" ]]; then
  kill -TERM "$PPID"
  exit 0
fi
exec /usr/bin/cp "$@"
EOF
chmod +x "$scratch/bin/umount" "$scratch/bin/cp"

printf 'm1n1 stage 2\n' >"$scratch/inputs/m1n1.bin"
printf 'u-boot\n' >"$scratch/inputs/u-boot-nodtb.bin"
printf 'dtb a\n' >"$scratch/inputs/a.dtb"
printf 'dtb b\n' >"$scratch/inputs/b.dtb"

run_update() {
  : >"$scratch/calls"
  PATH=$scratch/bin:$PATH M1N1=$scratch/inputs/m1n1.bin U_BOOT=$scratch/inputs/u-boot-nodtb.bin \
    DTBS="$scratch/inputs/a.dtb $scratch/inputs/b.dtb" CONFIG=$work/no-m1n1.conf \
    OMARCHY_DT_COMPATIBLE="${OMARCHY_DT_COMPATIBLE:-/dev/null}" \
    "$update_shell" "$work/update-m1n1" "$@"
}
expected() {
  cat "$scratch/inputs/m1n1.bin" "$scratch/inputs/a.dtb" "$scratch/inputs/b.dtb"
  gzip -c "$scratch/inputs/u-boot-nodtb.bin"
}
reset_esp() {
  rm -rf "$esp"
  mkdir -p "$esp/m1n1"
  printf 'old boot.bin\n' >"$esp/m1n1/boot.bin"
}
same() { cmp -s "$1" "$2"; }

expected >"$scratch/expected.bin"

# M1 to M3: only boot.bin, and no boot-ctxr.bin appears.
reset_esp
out=$(run_update 2>&1) || fail "update-m1n1 failed without boot-ctxr.bin" "$out"
same "$esp/m1n1/boot.bin" "$scratch/expected.bin" || fail "boot.bin is not the new image"
[[ ! -e $esp/m1n1/boot-ctxr.bin ]] || fail "update-m1n1 created a boot-ctxr.bin on a Mac without one"
[[ $out != *boot-ctxr* ]] || fail "update-m1n1 mentioned boot-ctxr.bin on a Mac without one" "$out"
grep -qx "umount $esp" "$scratch/calls" || fail "update-m1n1 left the ESP mounted"
pass "without boot-ctxr.bin only boot.bin is written"

# M4 and later: a stale boot-ctxr.bin takes the new image and keeps the old one.
reset_esp
printf 'old boot-ctxr.bin\n' >"$esp/m1n1/boot-ctxr.bin"
out=$(run_update 2>&1) || fail "update-m1n1 failed with boot-ctxr.bin" "$out"
same "$esp/m1n1/boot-ctxr.bin" "$scratch/expected.bin" || fail "boot-ctxr.bin is not the new image"
same "$esp/m1n1/boot.bin" "$scratch/expected.bin" || fail "boot.bin is not the new image beside boot-ctxr.bin"
[[ $(cat "$esp/m1n1/boot-ctxr.bin.old") == "old boot-ctxr.bin" ]] || fail "boot-ctxr.bin.old is not the previous image"
[[ ! -e $esp/m1n1/boot-ctxr.bin.new ]] || fail "boot-ctxr.bin.new was left behind"
[[ $out == *"m1n1 updated at $esp/m1n1/boot-ctxr.bin"* ]] || fail "update-m1n1 did not report boot-ctxr.bin" "$out"
pass "a stale boot-ctxr.bin takes the new image and keeps boot-ctxr.bin.old"

# Again with nothing changed: boot-ctxr.bin.old stays the previous image.
out=$(run_update 2>&1) || fail "the second update-m1n1 failed" "$out"
[[ $(cat "$esp/m1n1/boot-ctxr.bin.old") == "old boot-ctxr.bin" ]] || fail "an unchanged rebuild replaced boot-ctxr.bin.old"
same "$esp/m1n1/boot-ctxr.bin" "$scratch/expected.bin" || fail "an unchanged rebuild changed boot-ctxr.bin"
pass "an unchanged rebuild keeps boot-ctxr.bin.old"

# A boot-ctxr.bin that already holds the image is not written again.
reset_esp
expected >"$esp/m1n1/boot-ctxr.bin"
inode=$(stat -c %i "$esp/m1n1/boot-ctxr.bin")
out=$(run_update 2>&1) || fail "update-m1n1 failed beside a current boot-ctxr.bin" "$out"
[[ $(stat -c %i "$esp/m1n1/boot-ctxr.bin") == "$inode" && ! -e $esp/m1n1/boot-ctxr.bin.old ]] ||
  fail "update-m1n1 rewrote a boot-ctxr.bin that was already current"
[[ $out != *boot-ctxr* ]] || fail "update-m1n1 reported a boot-ctxr.bin it did not change" "$out"
pass "a current boot-ctxr.bin is not rewritten"

# No room to stage boot-ctxr.bin.new: neither image changes and the ESP is unmounted.
reset_esp
printf 'old boot-ctxr.bin\n' >"$esp/m1n1/boot-ctxr.bin"
if out=$(CP_FAIL=boot-ctxr.bin.new run_update 2>&1); then
  fail "update-m1n1 succeeded without staging boot-ctxr.bin" "$out"
fi
[[ $(cat "$esp/m1n1/boot.bin") == "old boot.bin" && $(cat "$esp/m1n1/boot-ctxr.bin") == "old boot-ctxr.bin" ]] ||
  fail "a failed staging changed an image"
[[ ! -e $esp/m1n1/boot.bin.new && ! -e $esp/m1n1/boot-ctxr.bin.new ]] || fail "a failed staging left files behind" "$(ls -a "$esp/m1n1")"
grep -qx "umount $esp" "$scratch/calls" || fail "update-m1n1 left the ESP mounted after a failed staging"
pass "a failed staging changes neither image"

# Room for both staged images but not boot.bin.old: what was staged goes and the ESP is unmounted.
reset_esp
printf 'old boot-ctxr.bin\n' >"$esp/m1n1/boot-ctxr.bin"
if out=$(CP_FAIL=boot.bin.old run_update 2>&1); then
  fail "update-m1n1 succeeded without boot.bin.old" "$out"
fi
[[ $(cat "$esp/m1n1/boot.bin") == "old boot.bin" && $(cat "$esp/m1n1/boot-ctxr.bin") == "old boot-ctxr.bin" ]] ||
  fail "a failed boot.bin.old changed an image"
[[ ! -e $esp/m1n1/boot.bin.new && ! -e $esp/m1n1/boot-ctxr.bin.new ]] || fail "a failed boot.bin.old left staged files behind" "$(ls -a "$esp/m1n1")"
grep -qx "umount $esp" "$scratch/calls" || fail "update-m1n1 left the ESP mounted after a failed boot.bin.old"
pass "a failed boot.bin.old removes what was staged"

# SIGTERM after staging: the same cleanup, and a failing exit.
reset_esp
printf 'old boot-ctxr.bin\n' >"$esp/m1n1/boot-ctxr.bin"
if out=$(CP_TERM=boot.bin.old run_update 2>&1); then
  fail "update-m1n1 succeeded after SIGTERM" "$out"
fi
[[ $(cat "$esp/m1n1/boot.bin") == "old boot.bin" && $(cat "$esp/m1n1/boot-ctxr.bin") == "old boot-ctxr.bin" ]] ||
  fail "SIGTERM after staging changed an image"
[[ ! -e $esp/m1n1/boot.bin.new && ! -e $esp/m1n1/boot-ctxr.bin.new ]] || fail "SIGTERM after staging left staged files behind" "$(ls -a "$esp/m1n1")"
grep -qx "umount $esp" "$scratch/calls" || fail "update-m1n1 left the ESP mounted after SIGTERM"
pass "SIGTERM after staging removes what was staged"

# No room for boot-ctxr.bin.old: the new image still goes in, with a warning.
reset_esp
printf 'old boot-ctxr.bin\n' >"$esp/m1n1/boot-ctxr.bin"
out=$(CP_FAIL=boot-ctxr.bin.old run_update 2>&1) || fail "update-m1n1 failed when it could not keep boot-ctxr.bin.old" "$out"
same "$esp/m1n1/boot-ctxr.bin" "$scratch/expected.bin" || fail "boot-ctxr.bin is not the new image without boot-ctxr.bin.old"
[[ $out == *"could not keep $esp/m1n1/boot-ctxr.bin.old"* ]] || fail "update-m1n1 did not warn about boot-ctxr.bin.old" "$out"
pass "a missing boot-ctxr.bin.old does not hold back the update"

# A link is never followed or replaced.
reset_esp
printf 'elsewhere\n' >"$scratch/elsewhere.bin"
ln -s "$scratch/elsewhere.bin" "$esp/m1n1/boot-ctxr.bin"
out=$(run_update 2>&1) || fail "update-m1n1 failed beside a linked boot-ctxr.bin" "$out"
[[ -L $esp/m1n1/boot-ctxr.bin && $(cat "$scratch/elsewhere.bin") == "elsewhere" ]] || fail "update-m1n1 wrote through a linked boot-ctxr.bin"
pass "a linked boot-ctxr.bin is left alone"

# A TARGET given, as omarchy-mac-boot's boot-ctxr hook passes, writes only that file.
reset_esp
printf 'old boot-ctxr.bin\n' >"$esp/m1n1/boot-ctxr.bin"
out=$(run_update "$scratch/staged.bin" 2>&1) || fail "update-m1n1 failed with a TARGET" "$out"
same "$scratch/staged.bin" "$scratch/expected.bin" || fail "the TARGET is not the new image"
[[ $(cat "$esp/m1n1/boot-ctxr.bin") == "old boot-ctxr.bin" ]] || fail "update-m1n1 with a TARGET changed boot-ctxr.bin"
[[ ! -s $scratch/calls ]] || fail "update-m1n1 with a TARGET mounted the ESP" "$(cat "$scratch/calls")"
pass "a TARGET leaves the system ESP alone"

# An image over the 16 MiB slot changes neither file on an M4, and is still written on an M3.
head -c $((16 << 20)) /dev/zero >"$scratch/inputs/m1n1.bin"
reset_esp
printf 'old boot-ctxr.bin\n' >"$esp/m1n1/boot-ctxr.bin"
if out=$(run_update 2>&1); then
  fail "update-m1n1 accepted an image over the 16 MiB slot" "$out"
fi
[[ $(cat "$esp/m1n1/boot.bin") == "old boot.bin" ]] || fail "an oversized image replaced boot.bin"
[[ $(cat "$esp/m1n1/boot-ctxr.bin") == "old boot-ctxr.bin" ]] || fail "an oversized image replaced boot-ctxr.bin"
[[ ! -e $esp/m1n1/boot.bin.new && ! -e $esp/m1n1/boot.bin.old && ! -e $esp/m1n1/boot-ctxr.bin.old ]] ||
  fail "an oversized image left files behind" "$(ls -a "$esp/m1n1")"
[[ $out == *"16 MiB slot"* ]] || fail "update-m1n1 did not name the 16 MiB slot" "$out"
grep -qx "umount $esp" "$scratch/calls" || fail "update-m1n1 left the ESP mounted after refusing"
reset_esp
out=$(run_update 2>&1) || fail "update-m1n1 refused a large image on a Mac without boot-ctxr.bin" "$out"
[[ $(stat -c %s "$esp/m1n1/boot.bin") -gt $((16 << 20)) ]] || fail "the large image did not reach boot.bin"
pass "an image over 16 MiB is refused only where boot-ctxr.bin exists"

# Execute-window chips (M4, A18 Pro / j700, M5+) proactively seed boot-ctxr.bin
# when absent only once aura (##aura_ver##) and a CTXR-capable U-Boot
# (aurora,ctxr-exec-window) are installed, still enforce the 16 MiB cap, and
# never follow symlinks; M1-M3 do not seed.
write_compat() {
  printf '%s\0%s\0apple,arm-platform\0' "$1" "$2" >"$scratch/compatible"
}

write_compat "apple,j700" "apple,t8140"
printf 'm1n1-aurora legacy stage 2\n' >"$scratch/inputs/m1n1.bin"
printf 'u-boot without ctxr\n' >"$scratch/inputs/u-boot-nodtb.bin"
reset_esp
out=$(OMARCHY_DT_COMPATIBLE="$scratch/compatible" run_update 2>&1) ||
  fail "update-m1n1 failed on j700 with legacy m1n1/u-boot" "$out"
[[ ! -e $esp/m1n1/boot-ctxr.bin ]] || fail "update-m1n1 seeded boot-ctxr.bin without aura/CTXR U-Boot"

printf 'aura ##aura_ver##1.0.0b18-test\0\n' >"$scratch/inputs/m1n1.bin"
reset_esp
out=$(OMARCHY_DT_COMPATIBLE="$scratch/compatible" run_update 2>&1) ||
  fail "update-m1n1 failed on j700 without CTXR U-Boot" "$out"
[[ ! -e $esp/m1n1/boot-ctxr.bin ]] || fail "update-m1n1 seeded boot-ctxr.bin without aurora,ctxr-exec-window in U-Boot"

printf 'm1n1-aurora legacy stage 2\n' >"$scratch/inputs/m1n1.bin"
printf 'u-boot aurora,ctxr-exec-window\n' >"$scratch/inputs/u-boot-nodtb.bin"
reset_esp
out=$(OMARCHY_DT_COMPATIBLE="$scratch/compatible" run_update 2>&1) ||
  fail "update-m1n1 failed on j700 without aura" "$out"
[[ ! -e $esp/m1n1/boot-ctxr.bin ]] || fail "update-m1n1 seeded boot-ctxr.bin without ##aura_ver## in m1n1"
pass "proactive seeding waits for both aura and CTXR-capable U-Boot"

printf 'aura ##aura_ver##1.0.0b18-test\0\n' >"$scratch/inputs/m1n1.bin"
printf 'u-boot aurora,ctxr-exec-window\n' >"$scratch/inputs/u-boot-nodtb.bin"
expected >"$scratch/expected.bin"

for pair in "apple,j700 apple,t8140" "apple,j604 apple,t8132" "apple,j616s apple,t6040" \
            "apple,j815 apple,t8142" "apple,j716c apple,t6050"; do
  set -- $pair
  write_compat "$1" "$2"
  reset_esp
  out=$(OMARCHY_DT_COMPATIBLE="$scratch/compatible" run_update 2>&1) ||
    fail "update-m1n1 failed to seed boot-ctxr.bin on $2" "$out"
  same "$esp/m1n1/boot.bin" "$scratch/expected.bin" || fail "boot.bin mismatch when seeding on $2"
  same "$esp/m1n1/boot-ctxr.bin" "$scratch/expected.bin" || fail "boot-ctxr.bin was not seeded on $2"
  [[ ! -e $esp/m1n1/boot-ctxr.bin.old && ! -e $esp/m1n1/boot-ctxr.bin.new ]] ||
    fail "initial seed left extra files on $2" "$(ls -a "$esp/m1n1")"
  [[ $out == *"m1n1 updated at $esp/m1n1/boot-ctxr.bin"* && $out != *"boot-ctxr.bin.old"* ]] ||
    fail "unexpected output on initial seed for $2" "$out"
  grep -qx "umount $esp" "$scratch/calls" || fail "ESP left mounted after seeding on $2"
done
pass "execute-window chips proactively seed boot-ctxr.bin without spurious .old warnings"

# A subsequent change after seeding keeps the seeded copy in boot-ctxr.bin.old.
write_compat "apple,j700" "apple,t8140"
printf 'aura ##aura_ver##1.0.0b18-v2\0\n' >"$scratch/inputs/m1n1.bin"
expected >"$scratch/expected-v2.bin"
out=$(OMARCHY_DT_COMPATIBLE="$scratch/compatible" run_update 2>&1) ||
  fail "update-m1n1 failed on second run after seeding" "$out"
same "$esp/m1n1/boot-ctxr.bin" "$scratch/expected-v2.bin" || fail "second run did not update seeded boot-ctxr.bin"
same "$esp/m1n1/boot-ctxr.bin.old" "$scratch/expected.bin" || fail "second run did not back up seeded boot-ctxr.bin"
printf 'aura ##aura_ver##1.0.0b18-test\0\n' >"$scratch/inputs/m1n1.bin"
pass "a seeded boot-ctxr.bin keeps boot-ctxr.bin.old on subsequent updates"

# Non-execute-window chips (M1-M3) do not seed boot-ctxr.bin when absent.
for pair in "apple,j274 apple,t8103" "apple,j413 apple,t8112" "apple,j613 apple,t8122" \
            "apple,j314s apple,t6000" "apple,j516m apple,t6034"; do
  set -- $pair
  write_compat "$1" "$2"
  reset_esp
  out=$(OMARCHY_DT_COMPATIBLE="$scratch/compatible" run_update 2>&1) ||
    fail "update-m1n1 failed on non-execute-window chip $2" "$out"
  [[ ! -e $esp/m1n1/boot-ctxr.bin ]] || fail "update-m1n1 seeded boot-ctxr.bin on M1-M3 chip $2"
  [[ $out != *boot-ctxr* ]] || fail "update-m1n1 mentioned boot-ctxr.bin on $2" "$out"
done
pass "M1-M3 chips do not seed boot-ctxr.bin"

# Symlink (valid or dangling) is still untouched on an execute-window chip.
write_compat "apple,j700" "apple,t8140"
reset_esp
ln -s "$scratch/nonexistent-target" "$esp/m1n1/boot-ctxr.bin"
out=$(OMARCHY_DT_COMPATIBLE="$scratch/compatible" run_update 2>&1) ||
  fail "update-m1n1 failed beside a dangling boot-ctxr.bin link on j700" "$out"
[[ -L $esp/m1n1/boot-ctxr.bin && ! -e $scratch/nonexistent-target ]] ||
  fail "update-m1n1 replaced or followed a dangling boot-ctxr.bin link on j700"
pass "a dangling boot-ctxr.bin link is left alone on execute-window chips"

# Explicit TARGET leaves the ESP untouched even on an execute-window chip.
reset_esp
out=$(OMARCHY_DT_COMPATIBLE="$scratch/compatible" run_update "$scratch/staged-j700.bin" 2>&1) ||
  fail "update-m1n1 failed with a TARGET on j700" "$out"
[[ ! -e $esp/m1n1/boot-ctxr.bin && ! -s $scratch/calls ]] ||
  fail "update-m1n1 with a TARGET touched the ESP on j700"
pass "a TARGET leaves the ESP alone on execute-window chips"

# Over-16-MiB image is refused during initial proactive seeding on j700.
{ printf 'aura ##aura_ver##1.0.0b18-test\0'; head -c $((16 << 20)) /dev/zero; } >"$scratch/inputs/m1n1.bin"
reset_esp
if out=$(OMARCHY_DT_COMPATIBLE="$scratch/compatible" run_update 2>&1); then
  fail "update-m1n1 seeded an oversized boot-ctxr.bin on j700" "$out"
fi
[[ $(cat "$esp/m1n1/boot.bin") == "old boot.bin" && ! -e $esp/m1n1/boot-ctxr.bin ]] ||
  fail "an oversized initial seed modified the ESP"
[[ $out == *"16 MiB slot"* ]] || fail "oversized initial seed did not name the 16 MiB slot" "$out"
grep -qx "umount $esp" "$scratch/calls" || fail "ESP left mounted after oversized initial seed"
pass "an oversized image is refused on initial proactive seeding"

# 96-aurora-grub-mkconfig.hook: aurora-grub-mkconfig runs grub-mkconfig only where GRUB is the boot loader.
hook=$package_dir/96-aurora-grub-mkconfig.hook
grep -Fqx "Exec = /usr/share/libalpm/scripts/aurora-grub-mkconfig" "$hook" || fail "the hook does not run aurora-grub-mkconfig"
grep -Fqx "When = PostTransaction" "$hook" || fail "the hook is not a PostTransaction hook"
for operation in Install Upgrade Remove; do
  grep -Fqx "Operation = $operation" "$hook" || fail "the hook does not trigger on $operation"
done
grep -Fqx "Target = usr/lib/modules/*/vmlinuz" "$hook" || fail "the hook does not watch the kernel image"
grep -Fqx "        96-aurora-grub-mkconfig.hook" "$package_dir/PKGBUILD" &&
  grep -Fqx "        aurora-grub-mkconfig)" "$package_dir/PKGBUILD" ||
  fail "the PKGBUILD does not list the hook and its script as sources"

grub_script=$scratch/aurora-grub-mkconfig
grub_boot=$scratch/grubroot/boot/grub
mac_boot_hook=$scratch/grubroot/usr/share/libalpm/hooks/93-omarchy-mac-boot-grub.hook
sed -e "s#/boot/grub/grub.cfg#$grub_boot/grub.cfg#g" \
  -e "s#/usr/share/libalpm/hooks/93-omarchy-mac-boot-grub.hook#$mac_boot_hook#g" \
  "$package_dir/aurora-grub-mkconfig" >"$grub_script"
generated_cfg() { printf '#\n# DO NOT EDIT THIS FILE\n#\n# It is automatically generated by grub-mkconfig\n' >"$grub_boot/grub.cfg"; }
cat >"$scratch/bin/grub-mkconfig" <<EOF
#!/bin/bash
echo "grub-mkconfig \$*" >>"$scratch/grub-calls"
[[ -z \${GRUB_FAIL:-} ]]
EOF
chmod +x "$scratch/bin/grub-mkconfig"
# A PATH that has sh and no grub-mkconfig.
mkdir -p "$scratch/nogrub"
ln -s "$(command -v sh)" "$scratch/nogrub/sh"
run_grub() { : >"$scratch/grub-calls"; env PATH="$1" "${@:2}" sh "$grub_script"; }

mkdir -p "$grub_boot"
generated_cfg
run_grub "$scratch/bin:$PATH" || fail "aurora-grub-mkconfig failed on a GRUB Mac"
[[ $(cat "$scratch/grub-calls") == "grub-mkconfig -o $grub_boot/grub.cfg" ]] ||
  fail "aurora-grub-mkconfig did not run grub-mkconfig -o grub.cfg" "$(cat "$scratch/grub-calls")"
pass "grub-mkconfig regenerates grub.cfg where GRUB is the boot loader"

out=$(run_grub "$scratch/nogrub" 2>&1) || fail "aurora-grub-mkconfig failed without grub-mkconfig" "$out"
[[ ! -s $scratch/grub-calls && -z $out ]] || fail "aurora-grub-mkconfig did something without grub-mkconfig" "$out"
pass "nothing runs and nothing is printed without grub-mkconfig"

rm -f "$grub_boot/grub.cfg"
out=$(run_grub "$scratch/bin:$PATH" 2>&1) || fail "aurora-grub-mkconfig failed without a grub.cfg" "$out"
[[ ! -s $scratch/grub-calls && -z $out ]] || fail "aurora-grub-mkconfig ran grub-mkconfig without a grub.cfg" "$out"
pass "nothing runs without a grub.cfg"

generated_cfg
out=$(run_grub "$scratch/bin:$PATH" GRUB_FAIL=1 2>&1) || fail "a failing grub-mkconfig failed the transaction" "$out"
[[ $out == *"grub-mkconfig failed"* ]] || fail "a failing grub-mkconfig was not reported" "$out"
pass "a failing grub-mkconfig warns and exits 0"

printf 'menuentry "by hand" {\n}\n' >"$grub_boot/grub.cfg"
out=$(run_grub "$scratch/bin:$PATH" 2>&1) || fail "aurora-grub-mkconfig failed beside a hand-written grub.cfg" "$out"
[[ ! -s $scratch/grub-calls ]] || fail "aurora-grub-mkconfig replaced a hand-written grub.cfg"
[[ $out == *"not written by grub-mkconfig"* ]] || fail "aurora-grub-mkconfig did not warn about a hand-written grub.cfg" "$out"
pass "a hand-written grub.cfg is left alone, with a warning"

generated_cfg
mkdir -p "${mac_boot_hook%/*}"
: >"$mac_boot_hook"
out=$(run_grub "$scratch/bin:$PATH" 2>&1) || fail "aurora-grub-mkconfig failed beside omarchy-mac-boot's GRUB hook" "$out"
[[ ! -s $scratch/grub-calls && -z $out ]] || fail "aurora-grub-mkconfig ran beside omarchy-mac-boot's GRUB hook" "$out"
rm -f "$mac_boot_hook"
pass "omarchy-mac-boot's GRUB hook is left to refresh grub.cfg"

# package() fixes the mode of upstream's 0755 macsmc battery systemd unit files to 0644.
pkg_test=$scratch/pkg-test
mkdir -p "$pkg_test/src" "$pkg_test/pkg"
(
  set -euo pipefail
  srcdir=$pkg_test/src
  pkgdir=$pkg_test/pkg
  # shellcheck source=/dev/null
  source "$package_dir/PKGBUILD"
  mkdir -p "$srcdir/asahi-scripts-$pkgver"
  : >"$srcdir/asahi-scripts-$pkgver/LICENSE"
  : >"$srcdir/96-aurora-grub-mkconfig.hook"
  : >"$srcdir/aurora-grub-mkconfig"
  make() {
    install -d "$pkgdir/usr/bin" "$pkgdir/usr/lib/systemd/system"
    printf '#!/bin/sh\n${CONFIG}\n' >"$pkgdir/usr/bin/update-m1n1"
    install -m0755 /dev/null "$pkgdir/usr/lib/systemd/system/macsmc-battery-charge-control-end-threshold.path"
    install -m0755 /dev/null "$pkgdir/usr/lib/systemd/system/macsmc-battery-charge-control-end-threshold.service"
  }
  cd "$srcdir"
  package
) || fail "PKGBUILD package() failed in mode test"
for unit in macsmc-battery-charge-control-end-threshold.path macsmc-battery-charge-control-end-threshold.service; do
  mode=$(stat -c '%a' "$pkg_test/pkg/usr/lib/systemd/system/$unit")
  [[ $mode == "644" ]] || fail "$unit has mode $mode, expected 644"
done
pass "package() sets macsmc battery systemd unit files to 0644"

if [[ -z ${UPDATE_M1N1_SHELL:-} ]] && command -v dash >/dev/null; then
  UPDATE_M1N1_SHELL=dash bash "${BASH_SOURCE[0]}" | sed 's/$/ (dash)/'
fi
