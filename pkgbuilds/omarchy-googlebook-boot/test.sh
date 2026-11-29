#!/bin/bash
# Tests omarchy-googlebook-boot unprivileged, against a fixture root and
# file-backed partitions. Needs android-tools, lz4, zstd, libarchive, dtc and
# mkinitcpio (lsinitcpio). Runs on any architecture.
#
# With OMARCHY_GOOGLEBOOK_BOOT_GOLDEN set to a directory holding the images
# proven on a Dell XPS 13 9345 Googlebook (Image, boot.img, vendor_boot.img,
# dtbo.img, mica.dtb, overlay.dtbo), it also checks the tool rebuilds them.

set -euo pipefail
export LC_ALL=C

HERE=$(cd "$(dirname "$0")" && pwd)
DTC=${DTC:-dtc}
GOLDEN=${OMARCHY_GOOGLEBOOK_BOOT_GOLDEN:-}

((EUID != 0)) || { echo "run the tests unprivileged" >&2; exit 1; }

SCRATCH=$(mktemp -d "${TMPDIR:-/tmp}/omarchy-googlebook-boot-test.XXXXXX")
trap 'rm -rf "$SCRATCH"' EXIT
export TMPDIR=$SCRATCH/tmp
mkdir -p "$TMPDIR"

PASS=0
FAIL=0
ok() { PASS=$((PASS + 1)); echo "ok - $*"; }
not_ok() { FAIL=$((FAIL + 1)); echo "not ok - $*"; }
check() {
  local name=$1
  shift
  if "$@"; then ok "$name"; else not_ok "$name"; fi
}

KVER=7.3.0-test

# Package build outputs, once.
SHARE_SRC=$SCRATCH/share
mkdir -p "$SHARE_SRC"
cp "$HERE/bootconfig" "$SHARE_SRC/"
"$DTC" -q -@ -I dts -O dtb -o "$SHARE_SRC/empty-overlay.dtbo" "$HERE/empty-overlay.dts"
bsdcpio -o -H newc </dev/null 2>/dev/null | gzip -n -9 >"$SHARE_SRC/empty-ramdisk.cpio.gz"

# A ramdisk with one module directory, optionally holding extra files.
make_ramdisk() {
  local out=$1 dir
  shift
  dir=$(mktemp -d "$SCRATCH/ramdisk.XXXXXX")
  mkdir -p "$dir/usr/lib/modules/$KVER"
  : >"$dir/usr/lib/modules/$KVER/modules.dep"
  local file
  for file in "$@"; do
    mkdir -p "$dir/$(dirname "$file")"
    echo key >"$dir/$file"
  done
  (cd "$dir" && find . -mindepth 1 | sed 's|^\./||' | sort | bsdcpio -o -H newc 2>/dev/null) | zstd -q -c >"$out"
  rm -rf "$dir"
}

# A fixture root and partitions. $1 names it; the kernel is a few random
# bytes unless $2 names a real one.
new_fixture() {
  local name=$1 kernel=${2:-}
  ROOT=$SCRATCH/$name/root
  PARTS=$SCRATCH/$name/parts
  mkdir -p "$ROOT"/{usr/bin,proc/device-tree,boot/dtbs/linux-omarchy/qcom,etc/default,usr/lib/modules/$KVER} "$PARTS"
  install -m755 "$HERE/omarchy-googlebook-boot" "$ROOT/usr/bin/omarchy-googlebook-boot"
  mkdir -p "$ROOT/usr/share/omarchy-googlebook-boot"
  cp "$SHARE_SRC"/* "$ROOT/usr/share/omarchy-googlebook-boot/"
  printf 'google,mica-sku1\0google,mica\0qcom,x1e80100\0' >"$ROOT/proc/device-tree/compatible"
  # Like an installed Omarchy: the kernel only in its module directory.
  if [[ -n $kernel ]]; then
    cp "$kernel" "$ROOT/usr/lib/modules/$KVER/vmlinuz"
  else
    head -c 300000 /dev/urandom >"$ROOT/usr/lib/modules/$KVER/vmlinuz"
  fi
  echo linux-omarchy >"$ROOT/usr/lib/modules/$KVER/pkgbase"
  make_ramdisk "$ROOT/boot/initramfs-linux-omarchy.img"
  printf '/dts-v1/; / { compatible = "google,mica"; model = "fixture"; };\n' |
    "$DTC" -q -I dts -O dtb -o "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" -
  cat >"$ROOT/etc/default/limine" <<'EOF'
TARGET_OS_NAME="Omarchy"
ESP_PATH="/boot"
KERNEL_CMDLINE[default]+="cryptdevice=UUID=1111-2222:omarchy_root:allow-discards root=/dev/mapper/omarchy_root rw rd.luks.name=1111-2222=omarchy_root"
KERNEL_CMDLINE[default]+=" quiet splash" # boot quietly
EOF
  local part size
  for part in boot_a:64 init_boot_a:8 vendor_boot_a:32 dtbo_a:8 vbmeta_a:1 \
    boot_b:64 init_boot_b:8 vendor_boot_b:32 dtbo_b:8 vbmeta_b:1; do
    size=${part#*:}
    truncate -s "${size}M" "$PARTS/${part%%:*}"
  done
  printf 'slot b stays' | dd of="$PARTS/boot_b" conv=notrunc status=none
}

gb() {
  OMARCHY_GOOGLEBOOK_BOOT_ROOT=$ROOT OMARCHY_GOOGLEBOOK_BOOT_PARTS=$PARTS \
    "$ROOT/usr/bin/omarchy-googlebook-boot" "$@"
}

succeeds() { "$@" >/dev/null 2>&1; }
fails() { ! "$@" >/dev/null 2>&1; }
output_is() {
  local want=$1 got
  shift
  got=$("$@" 2>/dev/null) || return 1
  [[ $got == "$want" ]] || { echo "  got: $got" >&2; return 1; }
}
output_has() {
  local want=$1 got
  shift
  got=$("$@" 2>&1) || true
  [[ $got == *"$want"* ]] || { echo "  got: $got" >&2; return 1; }
}

guard_sums() { (cd "$PARTS" && sha256sum vbmeta_a boot_b init_boot_b vendor_boot_b dtbo_b vbmeta_b); }

# ---------------------------------------------------------------------------
echo "# command line"
new_fixture cmdline
LUKS="cryptdevice=UUID=1111-2222:omarchy_root:allow-discards root=/dev/mapper/omarchy_root rw rd.luks.name=1111-2222=omarchy_root"
check "composes Limine's default lines and adds the Googlebook's own" output_is \
  "$LUKS quiet splash clk_ignore_unused pd_ignore_unused mem_sleep_default=s2idle console=tty0" gb cmdline
mkdir -p "$ROOT/etc/limine-entry-tool.d" "$ROOT/usr/share/limine-entry-tool.d"
echo 'KERNEL_CMDLINE[default]+="loglevel=3"' >"$ROOT/usr/share/limine-entry-tool.d/10-vendor.conf"
echo 'KERNEL_CMDLINE[default]+=" console=ttyMSM0"' >"$ROOT/etc/limine-entry-tool.d/50-console.conf"
echo 'KERNEL_CMDLINE[fallback]+=" single"' >"$ROOT/etc/limine-entry-tool.d/60-other.conf"
check "reads the drop-ins in Limine's order and keeps a console they set" output_is \
  "loglevel=3 console=ttyMSM0 $LUKS quiet splash clk_ignore_unused pd_ignore_unused mem_sleep_default=s2idle" gb cmdline
echo 'KERNEL_CMDLINE[default]="reset=1"' >"$ROOT/etc/limine-entry-tool.d/56-reset.conf"
check "= replaces what came before it" output_is \
  "reset=1 $LUKS quiet splash clk_ignore_unused pd_ignore_unused mem_sleep_default=s2idle console=tty0" gb cmdline
sed -i 's|root=/dev/mapper/omarchy_root ||' "$ROOT/etc/default/limine"
check "build refuses a command line without root=" output_has "has no root=" gb build "$SCRATCH/noroot"
check "the hook writes nothing before root= exists" succeeds gb update --hook

# ---------------------------------------------------------------------------
echo "# board and kernel"
new_fixture board
printf 'google,other\0qcom,x1e80100\0' >"$ROOT/proc/device-tree/compatible"
check "refuses a Googlebook it has no device tree for" output_has "not a supported Googlebook" gb build "$SCRATCH/b1"
printf 'lenovo,yoga\0qcom,x1e80100\0' >"$ROOT/proc/device-tree/compatible"
check "the hook is a no-op off Googlebooks" output_has "not a Googlebook" gb update --hook
new_fixture coherence
rm "$ROOT/usr/lib/modules/$KVER/vmlinuz"
check "refuses when the initramfs's kernel image is missing" output_has "is linux-omarchy installed" gb build "$SCRATCH/c1"
new_fixture coherence2
echo linux-other >"$ROOT/usr/lib/modules/$KVER/pkgbase"
check "refuses an initramfs of another kernel package" output_has "not the installed linux-omarchy" gb build "$SCRATCH/c2"
new_fixture coherence3
rm "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb"
check "refuses a missing device tree" output_has "linux-omarchy-dtbs installed" gb build "$SCRATCH/c3"

# ---------------------------------------------------------------------------
echo "# images"
new_fixture images
gb build "$SCRATCH/img" >/dev/null 2>&1
check "builds with no kernel in /boot (Omarchy's UKI layout)" test ! -e "$ROOT/boot/vmlinuz-linux-omarchy"
check "builds all four images" test -s "$SCRATCH/img/boot.img" -a -s "$SCRATCH/img/init_boot.img" \
  -a -s "$SCRATCH/img/vendor_boot.img" -a -s "$SCRATCH/img/dtbo.img"
unpack_bootimg --boot_img "$SCRATCH/img/vendor_boot.img" --out "$SCRATCH/img/v" >/dev/null
check "vendor_boot carries the initramfs unchanged" cmp -s "$SCRATCH/img/v/vendor_ramdisk00" "$ROOT/boot/initramfs-linux-omarchy.img"
check "vendor_boot carries the bootconfig" cmp -s "$SCRATCH/img/v/bootconfig" "$HERE/bootconfig"
check "vendor_boot carries the command line" output_has "console=tty0" \
  unpack_bootimg --boot_img "$SCRATCH/img/vendor_boot.img" --out "$SCRATCH/img/v2"
unpack_bootimg --boot_img "$SCRATCH/img/boot.img" --out "$SCRATCH/img/b" >/dev/null
check "boot carries the kernel as legacy lz4" cmp -s "$SCRATCH/img/b/kernel" <(lz4 -q -l -9 -c "$ROOT/usr/lib/modules/$KVER/vmlinuz")
check "boot's kernel decompresses to the installed one" cmp -s <(lz4 -q -d -c "$SCRATCH/img/b/kernel") "$ROOT/usr/lib/modules/$KVER/vmlinuz"
unpack_bootimg --boot_img "$SCRATCH/img/init_boot.img" --out "$SCRATCH/img/i" >/dev/null
check "init_boot has no kernel and an empty archive" bash -c \
  "[[ ! -s '$SCRATCH/img/i/kernel' ]] && [[ -z \$(bsdtar -tf '$SCRATCH/img/i/ramdisk') ]]"

# Parses the DT table: two lz4 entries that decompress to the tree and overlay.
dtbo_ok() {
  local img=$1 dtb=$2 overlay=$3 work
  work=$(mktemp -d "$SCRATCH/dtbo.XXXXXX")
  [[ $(od -An -tx1 -N4 "$img" | tr -d ' \n') == d7b7ab1e ]] || return 1
  local i size offset
  for i in 0 1; do
    size=$((16#$(od -An -tx1 -j $((32 + i * 32)) -N4 "$img" | tr -d ' \n')))
    offset=$((16#$(od -An -tx1 -j $((36 + i * 32)) -N4 "$img" | tr -d ' \n')))
    tail -c +$((offset + 1)) "$img" | head -c "$size" | lz4 -q -d -c >"$work/$i" || return 1
  done
  cmp -s "$work/0" "$dtb" && cmp -s "$work/1" "$overlay"
}
check "dtbo holds the board's tree, then the empty overlay" dtbo_ok "$SCRATCH/img/dtbo.img" \
  "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" "$SHARE_SRC/empty-overlay.dtbo"
check "dtbo header: magic, total size, two 32-byte entries, page 2048, v1" bash -c "
  h=\$(od -An -tx1 -N32 '$SCRATCH/img/dtbo.img' | tr -d ' \n')
  total=\$((16#\${h:8:8}))
  [[ \${h:0:8} == d7b7ab1e && \$total == \$(stat -c %s '$SCRATCH/img/dtbo.img') && \${h:16:48} == 000000200000002000000002000000200000080000000001 ]]"
check "two builds are byte-identical" bash -c "$(declare -f gb); ROOT=$ROOT PARTS=$PARTS
  gb build '$SCRATCH/img2' >/dev/null 2>&1 && for f in boot init_boot vendor_boot dtbo; do cmp -s '$SCRATCH/img/'\$f.img '$SCRATCH/img2/'\$f.img || exit 1; done"

# An image builder packs given files on a machine that is no Googlebook.
printf 'qcom,x1e80100\0' >"$ROOT/proc/device-tree/compatible"
gb pack "$SCRATCH/pack" "$ROOT/usr/lib/modules/$KVER/vmlinuz" "$ROOT/boot/initramfs-linux-omarchy.img" \
  "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" "$(cat "$SCRATCH/img/cmdline")" >/dev/null 2>&1
check "pack gives build's images from the same files, off a Googlebook" bash -c "
  for f in boot init_boot vendor_boot dtbo; do cmp -s '$SCRATCH/img/'\$f.img '$SCRATCH/pack/'\$f.img || exit 1; done"
check "pack takes a command line without root=" succeeds gb pack "$SCRATCH/pack2" \
  "$ROOT/usr/lib/modules/$KVER/vmlinuz" "$ROOT/boot/initramfs-linux-omarchy.img" \
  "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" "archisobasedir=arch archisosearchuuid=x"
check "pack refuses a missing file" output_has "is missing" gb pack "$SCRATCH/pack3" \
  "$ROOT/usr/lib/modules/$KVER/vmlinuz" "$SCRATCH/none" "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" "x"
check "boards lists Mica's device tree" output_is "google,mica qcom/x1e80100-google-mica.dtb" gb boards

# ---------------------------------------------------------------------------
echo "# writing the A slot"
new_fixture writer
before=$(guard_sums)
check "verify reports a blank slot stale" output_has "boot_a: STALE" gb verify
check "update writes all four" output_is $'dtbo_a: written\ninit_boot_a: written\nvendor_boot_a: written\nboot_a: written' gb update
check "verify passes after the update" output_is $'boot_a: current\ninit_boot_a: current\nvendor_boot_a: current\ndtbo_a: current' gb verify
check "a second update writes nothing" output_is $'dtbo_a: unchanged\ninit_boot_a: unchanged\nvendor_boot_a: unchanged\nboot_a: unchanged' gb update
check "slot B and vbmeta are untouched" test "$(guard_sums)" == "$before"
check "update-verify passes" succeeds gb update-verify
echo 'KERNEL_CMDLINE[default]+=" mitigations=off"' >>"$ROOT/etc/default/limine"
check "a command line change makes vendor_boot_a stale" output_has "vendor_boot_a: STALE" gb verify
check "update-verify fails on a stale slot" fails gb update-verify
check "the update rewrites only vendor_boot_a" output_is $'dtbo_a: unchanged\ninit_boot_a: unchanged\nvendor_boot_a: written\nboot_a: unchanged' gb update
check "the hook writes on a Googlebook with root=" output_has "unchanged" gb update --hook
truncate -s 100K "$PARTS/boot_a"
check "refuses an image larger than its partition, writing nothing" bash -c "
  $(declare -f gb); ROOT=$ROOT PARTS=$PARTS
  out=\$(gb update 2>&1); [[ \$out == *'boot_a holds'* && \$out != *written* ]]"
truncate -s 64M "$PARTS/boot_a"
rm "$PARTS/vbmeta_b"
check "refuses when a guard partition is missing" output_has "missing test partition" gb update

# ---------------------------------------------------------------------------
echo "# staged unlock"
new_fixture staged
gb update >/dev/null 2>&1
check "absent on a clean system" output_is absent gb staged-unlock
check "provision-verify passes" succeeds gb provision-verify
mkdir -p "$ROOT/etc/omarchy"
echo key >"$ROOT/etc/omarchy/provisioning.key"
check "present while the provisioning key file exists" output_is "present: /etc/omarchy/provisioning.key" gb staged-unlock
check "provision-verify fails while it does" fails gb provision-verify
rm "$ROOT/etc/omarchy/provisioning.key"
mkdir -p "$ROOT/etc/limine-entry-tool.d"
echo 'KERNEL_CMDLINE[default]+=" cryptkey=rootfs:/etc/other.key"' >"$ROOT/etc/limine-entry-tool.d/70-key.conf"
check "present with cryptkey= on the configured command line" output_has "cryptkey= on the configured" gb staged-unlock
rm "$ROOT/etc/limine-entry-tool.d/70-key.conf"
make_ramdisk "$ROOT/boot/initramfs-linux-omarchy.img" etc/omarchy/provisioning.key
gb update >/dev/null 2>&1
check "present with a key in vendor_boot_a's ramdisk" output_is "present: a key in vendor_boot_a's ramdisk" gb staged-unlock
make_ramdisk "$ROOT/boot/initramfs-linux-omarchy.img"
gb update >/dev/null 2>&1
printf 'garbage' | dd of="$PARTS/vendor_boot_a" conv=notrunc status=none
check "an unreadable vendor_boot_a is an error, not absent" fails gb staged-unlock
check "provision-verify fails closed on it" fails gb provision-verify

# ---------------------------------------------------------------------------
echo "# provisioning"
new_fixture provision
mkdir -p "$ROOT/etc/omarchy" "$ROOT/etc/limine-entry-tool.d" "$ROOT/etc/mkinitcpio.conf.d" "$ROOT/var/lib/omarchy/provisioning"
echo key >"$ROOT/etc/omarchy/provisioning.key"
echo key >"$ROOT/var/lib/omarchy/provisioning/luks-key"
echo 'KERNEL_CMDLINE[default]+=" cryptkey=rootfs:/etc/omarchy/provisioning.key"' >"$ROOT/etc/limine-entry-tool.d/99-omarchy-provisioning-unlock.conf"
echo 'FILES+=(/etc/omarchy/provisioning.key)' >"$ROOT/etc/mkinitcpio.conf.d/99-omarchy-provisioning-key.conf"
gb update >/dev/null 2>&1
check "commit drops the staged unlock and rewrites the slot" succeeds gb provision-commit
check "no provisioning file remains" bash -c "! ls '$ROOT/etc/omarchy/provisioning.key' '$ROOT/etc/limine-entry-tool.d/99-omarchy-provisioning-unlock.conf' '$ROOT/etc/mkinitcpio.conf.d/99-omarchy-provisioning-key.conf' 2>/dev/null"
check "vendor_boot_a no longer carries cryptkey=" bash -c "! head -c 2076 '$PARTS/vendor_boot_a' | tr '\\0' '\\n' | grep -q cryptkey="
check "provision-verify passes after commit" succeeds gb provision-verify
check "commit is idempotent" succeeds gb provision-commit
new_fixture provision-fail
mkdir -p "$ROOT/etc/omarchy" "$ROOT/var/lib/omarchy/provisioning"
echo key >"$ROOT/etc/omarchy/provisioning.key"
echo key >"$ROOT/var/lib/omarchy/provisioning/luks-key"
rm "$PARTS/dtbo_b"
check "a failed commit fails" fails gb provision-commit
check "and restores the staged unlock for the retry" bash -c "
  [[ -f '$ROOT/etc/omarchy/provisioning.key' ]] &&
  grep -q cryptkey=rootfs:/etc/omarchy/provisioning.key '$ROOT/etc/limine-entry-tool.d/99-omarchy-provisioning-unlock.conf' &&
  grep -qF 'FILES+=(/etc/omarchy/provisioning.key)' '$ROOT/etc/mkinitcpio.conf.d/99-omarchy-provisioning-key.conf'"

# ---------------------------------------------------------------------------
echo "# LUKS slots"
new_fixture luks
mkdir -p "$SCRATCH/bin"
cat >"$SCRATCH/bin/cryptsetup" <<'EOF'
#!/bin/bash
[[ $1 == luksDump && $2 == /dev/disk/by-uuid/1111-2222 ]] || { echo "unexpected: $*" >&2; exit 1; }
cat <<'DUMP'
LUKS header information
Version:       	2

Data segments:
  0: crypt

Keyslots:
  0: luks2
	Key:        512 bits
  2: luks2
	Key:        512 bits
Tokens:
Digests:
  0: pbkdf2
DUMP
EOF
chmod 755 "$SCRATCH/bin/cryptsetup"
lgb() { PATH=$SCRATCH/bin:$PATH gb "$@"; }
check "--owner without a record exits 4" bash -c "$(declare -f gb lgb); ROOT=$ROOT PARTS=$PARTS SCRATCH=$SCRATCH
  lgb luks-slots --owner 2>/dev/null; [[ \$? == 4 ]]"
check "records the owner slot" succeeds lgb luks-slots owner=2 recovery=
check "--owner prints it" output_is 2 lgb luks-slots --owner
check "refuses a slot the header lacks" fails lgb luks-slots owner=1
check "keeps an earlier recovery slot when the argument is left out" bash -c "
  $(declare -f gb lgb); ROOT=$ROOT PARTS=$PARTS SCRATCH=$SCRATCH
  lgb luks-slots owner=0 recovery=2 && lgb luks-slots owner=2 &&
  grep -qx recovery=2 '$ROOT/var/lib/omarchy-googlebook-boot/luks-slots'"
echo owner=x >"$ROOT/var/lib/omarchy-googlebook-boot/luks-slots"
check "--owner exits 1 on a record that is not a slot" bash -c "$(declare -f gb lgb); ROOT=$ROOT PARTS=$PARTS SCRATCH=$SCRATCH
  lgb luks-slots --owner 2>/dev/null; [[ \$? == 1 ]]"

# ---------------------------------------------------------------------------
echo "# update takeover"
check "allows unrelated files" succeeds gb update-takeover /usr/share/foo /etc/bar
check "refuses the kernel and initramfs in /boot" fails gb update-takeover /usr/share/foo /boot/initramfs-linux-omarchy.img
check "refuses the provisioning key" fails gb update-takeover /etc/omarchy/provisioning.key

# ---------------------------------------------------------------------------
echo "# setup-boot"
new_fixture setup
check "image-first-boot asks for the rebuild" bash -c "$(declare -f gb); ROOT=$ROOT PARTS=$PARTS
  gb setup-boot image-first-boot && [[ -f '$ROOT/var/lib/omarchy/image/boot-rebuild' ]]"
check "setup-boot writes the slot" output_has "boot_a: written" gb setup-boot

# ---------------------------------------------------------------------------
if [[ -n $GOLDEN ]]; then
  echo "# images proven on Mica"
  new_fixture golden "$GOLDEN/Image"
  cp "$GOLDEN/mica.dtb" "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb"
  cp "$GOLDEN/overlay.dtbo" "$ROOT/usr/share/omarchy-googlebook-boot/empty-overlay.dtbo"
  # The proven vendor_boot's own ramdisk and command line.
  unpack_bootimg --boot_img "$GOLDEN/vendor_boot.img" --out "$SCRATCH/gold-v" >/dev/null
  cp "$SCRATCH/gold-v/vendor_ramdisk00" "$ROOT/boot/initramfs-linux-omarchy.img"
  gver=$(lsinitcpio -l "$ROOT/boot/initramfs-linux-omarchy.img" | sed -n 's|^\(usr/\)\{0,1\}lib/modules/\([^/]*\)/.*|\2|p' | sort -u)
  mkdir -p "$ROOT/usr/lib/modules/$gver"
  cp "$GOLDEN/Image" "$ROOT/usr/lib/modules/$gver/vmlinuz"
  echo linux-omarchy >"$ROOT/usr/lib/modules/$gver/pkgbase"
  rm -rf "$ROOT/usr/lib/modules/$KVER"
  gcmd=$(unpack_bootimg --boot_img "$GOLDEN/vendor_boot.img" --format mkbootimg --out "$SCRATCH/gold-v2" |
    sed -n "s/.*--vendor_cmdline '\([^']*\)'.*/\1/p")
  printf 'KERNEL_CMDLINE[default]="%s"\n' "$gcmd" >"$ROOT/etc/default/limine"
  gb build "$SCRATCH/gold" >/dev/null 2>&1
  check "boot.img is byte-identical to the proven one" cmp -s "$SCRATCH/gold/boot.img" "$GOLDEN/boot.img"
  check "vendor_boot.img differs from the proven one only in its ramdisk's name" bash -c "
    a=\$(unpack_bootimg --boot_img '$SCRATCH/gold/vendor_boot.img' --format mkbootimg --out '$SCRATCH/ga' | sed 's/--ramdisk_name [^ ]*//; s|$SCRATCH/ga|D|g')
    b=\$(unpack_bootimg --boot_img '$GOLDEN/vendor_boot.img' --format mkbootimg --out '$SCRATCH/gb' | sed 's/--ramdisk_name [^ ]*//; s|$SCRATCH/gb|D|g')
    [[ \$a == \"\$b\" ]] && cmp -s '$SCRATCH/ga/vendor_ramdisk00' '$SCRATCH/gb/vendor_ramdisk00' &&
      cmp -s '$SCRATCH/ga/bootconfig' '$SCRATCH/gb/bootconfig' &&
      [[ \$(stat -c %s '$SCRATCH/gold/vendor_boot.img') == \$(stat -c %s '$GOLDEN/vendor_boot.img') ]]"
  check "dtbo.img matches the proven one" bash -c "
    size=\$(stat -c %s '$SCRATCH/gold/dtbo.img')
    cmp -s '$SCRATCH/gold/dtbo.img' <(head -c \$size '$GOLDEN/dtbo.img') &&
      [[ -z \$(tail -c +\$((size + 1)) '$GOLDEN/dtbo.img' | tr -d '\\0') ]]"
fi

echo "# $PASS passed, $FAIL failed"
((FAIL == 0))
