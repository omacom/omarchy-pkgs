#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

export ATH12K_BOARD_SYSFS="$scratch/sys"
export ATH12K_BOARD_FIRMWARE="$scratch/fw"
export ATH12K_BOARD_CARDS="$scratch/cards"
export ATH12K_BOARD_FIXES="$scratch/firmware-fixes"
export ATH12K_BOARD_STATE="$scratch/state/installed"
tool="$package_dir/ath12k-board-fallback"
qcc="$scratch/fw/ath12k/QCC2072/hw1.0"
copy="$scratch/fw/updates/ath12k/QCC2072/hw1.0/board.bin"

cat >"$ATH12K_BOARD_CARDS" <<'CARDS'
record ncm820a bus=pci,vendor=17cb,device=1112,subsystem-vendor=105b,subsystem-device=e15a,qmi-chip-id=33,qmi-board-id=24
card 17cb:1112 105b:e14f ncm820a
card 17cb:1112 105b:e15a ncm820a
CARDS

: >"$ATH12K_BOARD_FIXES"

# A Wi-Fi card on the PCI bus, by its IDs.
card() {
  local dev="$scratch/sys/0004:01:00.0"
  mkdir -p "$dev"
  printf '0x%s\n' "$1" >"$dev/vendor"
  printf '0x%s\n' "$2" >"$dev/device"
  printf '0x%s\n' "$3" >"$dev/subsystem_vendor"
  printf '0x%s\n' "$4" >"$dev/subsystem_device"
}

# A board-2.bin with one record per name=data argument.
board2() {
  python3 - "$@" <<'PY'
import struct, sys
import os
out = bytearray(os.environ.get("MAGIC", "QCA-ATH12K-BOARD").encode() + b"\0" * 4)
def ie(kind, payload):
    return struct.pack("<II", kind, len(payload)) + payload + b"\0" * (-len(payload) % 4)
path, records = sys.argv[1], sys.argv[2:]
for record in records:
    name, data = record.rsplit("=", 1)
    name = "bus=pci," + name
    out += ie(0, ie(0, name.encode()) + ie(1, data.encode()))
open(path, "wb").write(out)
PY
}

e15a="vendor=17cb,device=1112,subsystem-vendor=105b,subsystem-device=e15a,qmi-chip-id=33,qmi-board-id=24"
e14f="vendor=17cb,device=1112,subsystem-vendor=105b,subsystem-device=e14f,qmi-chip-id=33,qmi-board-id=24"
mkdir -p "$qcc"

# A card linux-firmware does not list gets its family's record.
card 17cb 1112 105b e14f
board2 "$qcc/board-2.bin" "$e15a=NCM820A-DATA"
out=$("$tool")
[[ $(<"$copy") == NCM820A-DATA ]] || fail "installs the family's record as board.bin for a card linux-firmware does not list"
[[ $out == *"105b:e14f"* ]] || fail "says which card it installed board data for"
grep -q "^ath12k/QCC2072/hw1.0/board.bin " "$ATH12K_BOARD_STATE" || fail "records the copy it installed"
echo "ok - a card linux-firmware does not list gets its family's record"

[[ -z $("$tool") ]] || fail "a second run changes nothing"
echo "ok - a second run changes nothing"

# A compressed board-2.bin works too.
rm "$copy" "$ATH12K_BOARD_STATE"
zstd -q --rm "$qcc/board-2.bin"
"$tool" >/dev/null
[[ $(<"$copy") == NCM820A-DATA ]] || fail "reads a zstd-compressed board-2.bin"
rm "$qcc/board-2.bin.zst"
board2 "$qcc/board-2.bin" "$e15a=NCM820A-DATA"
echo "ok - reads a compressed board-2.bin"

# A newer record for the family replaces the copy.
board2 "$qcc/board-2.bin" "$e15a=NCM820A-NEWER"
"$tool" >/dev/null
[[ $(<"$copy") == NCM820A-NEWER ]] || fail "follows linux-firmware's record when it changes"
echo "ok - follows linux-firmware's record when it changes"

# Once linux-firmware lists the card, the copy goes.
board2 "$qcc/board-2.bin" "$e15a=NCM820A-NEWER" "$e14f=E14F-DATA"
"$tool" >/dev/null
[[ ! -e $copy ]] || fail "removes its copy once linux-firmware lists the card"
[[ ! -s $ATH12K_BOARD_STATE ]] || fail "forgets the copy it removed"
echo "ok - removes its copy once linux-firmware lists the card"

# A card linux-firmware lists never gets a copy.
card 17cb 1112 105b e15a
board2 "$qcc/board-2.bin" "$e15a=NCM820A-DATA"
"$tool" >/dev/null
[[ ! -e $copy ]] || fail "leaves a card linux-firmware lists alone"
echo "ok - leaves a card linux-firmware lists alone"

# A card of unknown family gets nothing.
card 17cb 1112 1234 5678
out=$("$tool")
[[ ! -e $copy && $out == *"family is not known"* ]] || fail "installs nothing for a card of unknown family, and says so"
echo "ok - installs nothing for a card of unknown family"

# A package's own board.bin wins, and the tool's copy goes.
card 17cb 1112 105b e14f
"$tool" >/dev/null
[[ -e $copy ]] || fail "installs a copy before the package arrives"
printf 'PACKAGE' >"$qcc/board.bin"
"$tool" >/dev/null
[[ ! -e $copy ]] || fail "removes its copy when a package installs board.bin for the chip"
rm "$qcc/board.bin"
echo "ok - steps aside for a package's own board.bin"

# A file it did not install is never touched.
mkdir -p "$(dirname "$copy")"
printf 'SOMEONE-ELSE' >"$copy"
"$tool" >/dev/null
[[ $(<"$copy") == SOMEONE-ELSE ]] || fail "leaves a board.bin it did not install"
board2 "$qcc/board-2.bin" "$e15a=NCM820A-DATA" "$e14f=E14F-DATA"
"$tool" >/dev/null
[[ $(<"$copy") == SOMEONE-ELSE ]] || fail "does not remove a board.bin it did not install"
rm "$copy"
# Not even one that holds the same record.
board2 "$qcc/board-2.bin" "$e15a=NCM820A-DATA"
printf 'NCM820A-DATA' >"$copy"
"$tool" >/dev/null
"$tool" --remove >/dev/null
[[ $(<"$copy") == NCM820A-DATA ]] || fail "does not take over a board.bin it did not install that holds the same record"
rm "$copy"
echo "ok - never touches a board.bin it did not install"

# --check changes nothing, and --remove removes every copy.
board2 "$qcc/board-2.bin" "$e15a=NCM820A-DATA"
"$tool" --check >/dev/null
[[ ! -e $copy ]] || fail "--check changes nothing"
"$tool" >/dev/null
"$tool" --remove >/dev/null
[[ ! -e $copy ]] || fail "--remove removes its copies"
echo "ok - --check changes nothing and --remove removes its copies"

# An ath11k card reads ath11k's board-2.bin, magic included, and gets its copy in ath11k's folder.
rm -rf "$scratch/sys" "$scratch/fw" "$ATH12K_BOARD_STATE"
wcn="$scratch/fw/ath11k/WCN6855/hw2.1"
mkdir -p "$wcn"
cat >>"$ATH12K_BOARD_CARDS" <<'CARDS'
record nfa765a bus=pci,vendor=17cb,device=1103,subsystem-vendor=105b,subsystem-device=e105,qmi-chip-id=18,qmi-board-id=255
card 17cb:1103 105b:e108 nfa765a
CARDS
e105="vendor=17cb,device=1103,subsystem-vendor=105b,subsystem-device=e105,qmi-chip-id=18,qmi-board-id=255"
card 17cb 1103 105b e108
MAGIC=QCA-ATH11K-BOARD board2 "$wcn/board-2.bin" "$e105=NFA765A-DATA"
"$tool" >/dev/null
[[ $(<"$scratch/fw/updates/ath11k/WCN6855/hw2.1/board.bin") == NFA765A-DATA ]] ||
  fail "installs the family's record as board.bin for an ath11k card linux-firmware does not list"
# An ath12k magic in ath11k's folder is not ath11k's file.
rm -rf "$scratch/fw/updates" "$ATH12K_BOARD_STATE"
board2 "$wcn/board-2.bin" "$e105=NFA765A-DATA"
out=$("$tool")
[[ ! -e $scratch/fw/updates/ath11k/WCN6855/hw2.1/board.bin && $out == *"not an ath11k board-2.bin"* ]] ||
  fail "reads ath11k's board-2.bin only with ath11k's magic"
echo "ok - covers ath11k cards with ath11k's board-2.bin"

# The card list it ships reads, and names a record for every card.
ATH12K_BOARD_CARDS="$package_dir/cards" ATH12K_BOARD_SYSFS="$scratch/none" "$tool" --check >/dev/null ||
  fail "reads the card list it ships"
echo "ok - reads the card list it ships"

# With the card list it ships, ASUS's WCN6855 gets the generic NFA765 record and Lenovo's the
# nfa765a family's.
e0ce="vendor=17cb,device=1103,subsystem-vendor=105b,subsystem-device=e0ce,qmi-chip-id=18,qmi-board-id=255"
for want in "105b e130 NFA765-DATA" "17aa e12a NFA765A-DATA"; do
  read -r vendor device data <<<"$want"
  rm -rf "$scratch/sys" "$scratch/fw/updates" "$ATH12K_BOARD_STATE"
  card 17cb 1103 "$vendor" "$device"
  MAGIC=QCA-ATH11K-BOARD board2 "$wcn/board-2.bin" "$e105=NFA765A-DATA" "$e0ce=NFA765-DATA"
  ATH12K_BOARD_CARDS="$package_dir/cards" "$tool" >/dev/null
  [[ $(<"$scratch/fw/updates/ath11k/WCN6855/hw2.1/board.bin") == "$data" ]] ||
    fail "gives the $vendor:$device card the record the card list names"
done
echo "ok - the card list it ships gives ASUS's and Lenovo's WCN6855 board data"

# A firmware file a linux-firmware release broke is replaced by the working one, only on a machine
# with the chip and only while linux-firmware has the broken version.
rm -rf "$scratch/sys" "$scratch/fw" "$ATH12K_BOARD_STATE"
amss="$scratch/fw/ath11k/WCN6855/hw2.1/amss.bin"
fixed="$scratch/fw/updates/ath11k/WCN6855/hw2.1/amss.bin"
real="$scratch/fw/ath11k/WCN6855/hw2.0/amss.bin"
mkdir -p "$(dirname "$amss")" "$(dirname "$real")" "$scratch/fw/shipped"
printf 'BROKEN' >"$real"
ln -s ../hw2.0/amss.bin "$amss"
printf 'WORKING' | xz >"$scratch/fw/shipped/working.bin.xz"
echo "fix 17cb:1103 ath11k/WCN6855/hw2.1/amss.bin $(printf 'BROKEN' | sha256sum | cut -d' ' -f1) shipped/working.bin.xz" >"$ATH12K_BOARD_FIXES"
card 17cb 1112 105b e15a
"$tool" >/dev/null
[[ ! -e $fixed ]] || fail "leaves the firmware alone on a machine without the chip"
card 17cb 1103 17aa 9309
out=$("$tool" --check)
[[ ! -e $fixed && $out == *"installing $fixed"* && $out != *"shut this machine down"* ]] ||
  fail "--check says it would replace broken firmware and changes nothing"
out=$("$tool")
[[ $(<"$fixed") == WORKING && $(<"$real") == BROKEN ]] || fail "puts the working firmware before the broken version"
[[ $out == *"shut this machine down"* ]] || fail "says to shut the machine down"
[[ $("$tool") != *"amss.bin"* ]] || fail "a second run leaves the working firmware alone"
printf 'NEWER' >"$real"
out=$("$tool" --check)
[[ $(<"$fixed") == WORKING && $out == *"removing $fixed"* && $out != *"by hand"* ]] ||
  fail "--check says it would remove its own copy and changes nothing"
"$tool" >/dev/null
[[ ! -e $fixed ]] || fail "removes the working firmware once linux-firmware has another version"
echo "ok - replaces broken firmware until linux-firmware has another version"

# x86's linux-firmware is compressed.
printf 'BROKEN' >"$real"
zstd -q --rm "$real"
rm "$amss"
ln -s ../hw2.0/amss.bin.zst "$amss.zst"
"$tool" >/dev/null
[[ $(<"$fixed") == WORKING ]] || fail "recognises the broken version in a compressed file"
"$tool" --remove >/dev/null
[[ ! -e $fixed ]] || fail "--remove removes the working firmware"
echo "ok - recognises broken firmware in a compressed file, and --remove removes the fix"

# A file put there by hand stays, and the tool says when it can go.
mkdir -p "$(dirname "$fixed")"
printf 'WORKING' >"$fixed"
[[ $("$tool") != *"by hand"* && $(<"$fixed") == WORKING ]] || fail "leaves working firmware put there by hand"
rm "$amss.zst"
printf 'NEWER' >"$amss"
out=$("$tool")
[[ $(<"$fixed") == WORKING && $out == *"by hand"* ]] || fail "says when firmware put there by hand can go"
printf 'SOMETHING-ELSE' >"$fixed"
[[ $("$tool") != *"by hand"* && $(<"$fixed") == SOMETHING-ELSE ]] || fail "leaves other firmware put there by hand"
echo "ok - never touches firmware put there by hand"

# On x86 a compressed file by hand comes before linux-firmware's compressed one. On ARM
# linux-firmware's plain file comes first.
rm "$fixed" "$amss"
printf 'NEWER' | zstd -q >"$amss.zst"
printf 'WORKING' | zstd -q >"$fixed.zst"
out=$("$tool")
[[ -e $fixed.zst && $out == *"$fixed.zst was put there by hand"* ]] ||
  fail "says when compressed firmware put there by hand can go"
rm "$amss.zst"
printf 'BROKEN' >"$amss"
"$tool" >/dev/null
printf 'NEWER' | zstd -q >"$amss.zst"
rm "$amss"
out=$("$tool" --check)
[[ $out == *"removing $fixed:"* && $out == *"$fixed.zst was put there by hand"* ]] ||
  fail "--check sees the compressed file behind its own copy"
out=$("$tool")
[[ ! -e $fixed && -e $fixed.zst && $out == *"$fixed.zst was put there by hand"* ]] ||
  fail "removes its own copy and names the compressed file by hand"
rm "$amss.zst"
printf 'NEWER' >"$amss"
[[ $("$tool") != *"by hand"* ]] || fail "says nothing about a compressed file the kernel does not load"
printf 'damaged' >"$fixed.zst"
rm "$amss"
printf 'NEWER' | zstd -q >"$amss.zst"
[[ $("$tool") == *"cannot decompress $fixed.zst"* ]] || fail "names a damaged file put there by hand"
rm "$amss.zst" "$fixed.zst"
echo "ok - sees compressed firmware put there by hand"

# A damaged linux-firmware file does not stop the tool, and it still knows its copies.
printf 'BROKEN' >"$amss"
printf 'damaged' >"$(dirname "$amss")/board-2.bin.zst"
out=$("$tool") || fail "a damaged board-2.bin does not stop the tool"
[[ $(<"$fixed") == WORKING && $out == *"cannot read ath11k/WCN6855/hw2.1/board-2.bin"* ]] ||
  fail "installs the working firmware next to a damaged board-2.bin"
rm "$amss" "$(dirname "$amss")/board-2.bin.zst"
printf 'damaged' >"$amss.zst"
out=$("$tool") || fail "a damaged amss.bin does not stop the tool"
[[ $(<"$fixed") == WORKING && $out == *"cannot decompress $amss.zst"* ]] ||
  fail "keeps its copy while linux-firmware's file is damaged"
rm "$amss.zst"
printf 'NEWER' >"$amss"
"$tool" >/dev/null
[[ ! -e $fixed ]] || fail "removes its copy after a damaged file is replaced"
echo "ok - gets past damaged files and still knows its copies"

# Whatever stops the tool, the copies made until then are recorded.
printf 'BROKEN' >"$amss"
mkdir -p "$scratch/fw/ath11k/WCN6855/hw2.2"
printf 'BROKEN' >"$scratch/fw/ath11k/WCN6855/hw2.2/amss.bin"
cp "$ATH12K_BOARD_FIXES" "$scratch/one-fix"
sed 's|hw2.1/amss.bin|hw2.2/amss.bin|; s|shipped/working|shipped/missing|' "$scratch/one-fix" >>"$ATH12K_BOARD_FIXES"
! "$tool" >/dev/null 2>&1 || fail "stops at a replacement that is missing"
[[ $(<"$fixed") == WORKING ]] || fail "installs the first of two fixes"
cp "$scratch/one-fix" "$ATH12K_BOARD_FIXES"
printf 'NEWER' >"$amss"
"$tool" >/dev/null
[[ ! -e $fixed ]] || fail "removes a copy made by a run that stopped"
echo "ok - records each copy as it makes it"

# Dropping a fix from the list removes its copy, but not one that changed since.
printf 'BROKEN' >"$amss"
"$tool" >/dev/null
[[ $(<"$fixed") == WORKING ]] || fail "installs the fix before it is dropped"
: >"$ATH12K_BOARD_FIXES"
[[ $("$tool" --check) == *"removing $fixed"* && -e $fixed ]] || fail "--check says a dropped fix goes"
"$tool" >/dev/null
[[ ! -e $fixed && ! -s $ATH12K_BOARD_STATE ]] || fail "removes the copy of a fix dropped from the list"
cp "$scratch/one-fix" "$ATH12K_BOARD_FIXES"
"$tool" >/dev/null
printf 'SOMETHING-ELSE' >"$fixed"
: >"$ATH12K_BOARD_FIXES"
"$tool" >/dev/null
[[ $(<"$fixed") == SOMETHING-ELSE ]] || fail "leaves a dropped fix's file that changed since"
echo "ok - removes the copy of a fix dropped from the list"

# The fix list it ships reads, and names files the package installs.
while read -r _ _ _ _ replacement; do
  name=${replacement##*/}
  grep -q "^  \"${name%.xz}::" "$package_dir/PKGBUILD" || fail "the package ships $replacement"
done < <(grep '^fix ' "$package_dir/firmware-fixes")
ATH12K_BOARD_FIXES="$package_dir/firmware-fixes" ATH12K_BOARD_SYSFS="$scratch/none" "$tool" --check >/dev/null ||
  fail "reads the fix list it ships"
for revision in hw2.0 hw2.1; do
  grep -q "^fix 17cb:1103 ath11k/WCN6855/$revision/amss.bin " "$package_dir/firmware-fixes" ||
    fail "covers the WCN6855 $revision"
done
echo "ok - reads the fix list it ships"
