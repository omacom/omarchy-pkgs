#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
extractor="$package_dir/qcom-firmware-extract"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

# Never inspect or mount the contributor's real disks. Later fixtures replace
# these exported stubs with synthetic listings and directory-backed mounts.
lsblk() { return 0; }
mount() { echo "unexpected non-fixture mount" >&2; return 1; }
umount() { echo "unexpected non-fixture unmount" >&2; return 1; }
export -f lsblk mount umount

# macOS' install(1) gives -D a different meaning. Prefer GNU coreutils when
# this focused test runs on a contributor's Mac; Arch uses GNU install already.
test_bin="$scratch/bin"
mkdir -p "$test_bin"
if command -v ginstall >/dev/null 2>&1; then
  ln -s "$(command -v ginstall)" "$test_bin/install"
fi

# Curated executable search path: never discover installed host boot writers.
# Exported mount/lsblk/rebuild fixtures below are the only privileged interfaces.
for tool in awk bash basename cat chmod cmp cp cut date dd dirname find grep gzip head iconv install ln lsblk mkdir mktemp mount mv od readlink realpath rm rmdir sed sha256sum sort stat tail touch tr truncate umount wc xz zstd; do
  [[ -e $test_bin/$tool ]] || ln -s "$(command -v "$tool")" "$test_bin/$tool"
done
# Preserve the optional root capability probe without exposing host boot tools.
# type -P resolves the external true binary rather than Bash's builtin.
for tool in setpriv true; do
  if target=$(type -P "$tool"); then
    ln -s "$target" "$test_bin/$tool"
  fi
done
export PATH=$test_bin

dt_root="$scratch/device-tree"
firmware_root="$scratch/firmware"
driver_store="$scratch/DriverStore"
stage="$scratch/stage"
node="$dt_root/remoteproc@0"
firmware_path="qcom/x1e80100/LENOVO/83ED"

# Pin the kernel's firmware decompressors instead of reading /proc/config.gz.
export QCOM_FW_KERNEL_CONFIG="$scratch/config.gz"
set_kernel_config() { printf '%s\n' "$@" | gzip >"$QCOM_FW_KERNEL_CONFIG"; }
set_kernel_config CONFIG_FW_LOADER_COMPRESS_ZSTD=y CONFIG_FW_LOADER_COMPRESS_XZ=y

mkdir -p "$scratch/root/run" "$node" "$firmware_root/$firmware_path" \
  "$driver_store/wrong" "$driver_store/matching"
printf '%s\0%s\0' \
  "$firmware_path/qccdsp8380.mbn" \
  "$firmware_path/cdsp_dtbs.elf" >"$node/firmware-name"

# Make the incompatible Windows firmware newer than the matching variant.
printf 'installed-cdsp' >"$firmware_root/$firmware_path/qccdsp8380.mbn"
printf 'other-cdsp' >"$driver_store/wrong/qccdsp8380.mbn"
printf 'wrong-dtb' >"$driver_store/wrong/cdsp_dtbs.elf"
printf 'installed-cdsp' >"$driver_store/matching/qccdsp8380.mbn"
printf 'matching-dtb' >"$driver_store/matching/cdsp_dtbs.elf"
touch -t 203001010000 "$driver_store/wrong/cdsp_dtbs.elf"
touch -t 202001010000 "$driver_store/matching/cdsp_dtbs.elf"

QCOM_FW_DT_ROOT="$dt_root" \
  QCOM_FW_FIRMWARE_ROOT="$firmware_root" \
  PATH="$test_bin:$PATH" \
  bash "$extractor" --stage "$stage" -d "$driver_store"

[[ $(<"$stage/$firmware_path/cdsp_dtbs.elf") == matching-dtb ]] || {
  echo "not ok - extractor did not select the DTB matching the installed DSP image" >&2
  exit 1
}

echo "ok - extractor selects an ambiguous DTB by its companion firmware hash"

# Runs under a test root prefix, as if root.
run_extractor() {
  QCOM_FW_DT_ROOT="$dt_root" \
    QCOM_FW_FIRMWARE_ROOT="$firmware_root" \
    QCOM_FW_ROOT="$scratch/root" \
    QCOM_FW_TEST_EUID=0 \
    PATH="$test_bin:$PATH" \
    bash "$extractor" "$@"
}

# A different remote processor must not supply the matching companion.
mkdir -p "$dt_root/remoteproc@1" "$driver_store/unrelated"
printf '%s\0' "$firmware_path/qcadsp8380.mbn" >"$dt_root/remoteproc@1/firmware-name"
printf 'installed-adsp' >"$firmware_root/$firmware_path/qcadsp8380.mbn"
printf 'installed-adsp' >"$driver_store/unrelated/qcadsp8380.mbn"
printf 'unrelated-dtb' >"$driver_store/unrelated/cdsp_dtbs.elf"
printf 'missing-cdsp' >"$firmware_root/$firmware_path/qccdsp8380.mbn"
run_extractor --stage "$scratch/unmatched" -d "$driver_store"
[[ ! -e $scratch/unmatched/$firmware_path/cdsp_dtbs.elf ]]
echo "ok - companion matching stays within the exact device-tree node"

# Firmware not found in Windows must not stop other files from being staged.
printf '%s\0%s\0%s\0' "$firmware_path/not-in-windows.mbn" \
  "$firmware_path/cdsp_dtbs.elf" "$firmware_path/qccdsp8380.mbn" >"$node/firmware-name"
printf 'installed-cdsp' >"$firmware_root/$firmware_path/qccdsp8380.mbn"
run_extractor --stage "$scratch/partial" -d "$driver_store"
[[ $(<"$scratch/partial/$firmware_path/cdsp_dtbs.elf") == matching-dtb ]]
run_extractor --install --no-rebuild --stage-dir "$scratch/partial"
[[ $(<"$firmware_root/updates/$firmware_path/cdsp_dtbs.elf") == matching-dtb ]]
echo "ok - missing firmware does not abort staging or installation"

# Windows names the Surface Pro 11's DSP device-tree images *_dtbs.elf.
surface_path="qcom/x1e80100/microsoft/Denali"
mkdir -p "$driver_store/surfacepro_ext_adsp8380"
printf '%s\0' "$surface_path/adsp_dtb.mbn" >"$node/firmware-name"
printf 'surface-adsp-dtb' >"$driver_store/surfacepro_ext_adsp8380/adsp_dtbs.elf"
run_extractor --stage "$scratch/windows-name" -d "$driver_store"
[[ $(<"$scratch/windows-name/$surface_path/adsp_dtb.mbn") == surface-adsp-dtb ]] || {
  echo "not ok - extractor did not find a DSP device-tree image under its Windows name" >&2
  exit 1
}
run_extractor --install --no-rebuild --stage-dir "$scratch/windows-name"
[[ $(<"$firmware_root/updates/$surface_path/adsp_dtb.mbn") == surface-adsp-dtb ]]
rm "$firmware_root/updates/$surface_path/adsp_dtb.mbn"
printf 'exact-name' >"$driver_store/surfacepro_ext_adsp8380/adsp_dtb.mbn"
run_extractor --stage "$scratch/exact-name" -d "$driver_store"
[[ $(<"$scratch/exact-name/$surface_path/adsp_dtb.mbn") == exact-name ]]
rm "$driver_store/surfacepro_ext_adsp8380/adsp_dtb.mbn"
echo "ok - DSP device-tree images are found under their Windows names, exact names first"

# With no companion, only byte-identical duplicates are safe to select.
printf '%s\0' "$firmware_path/duplicate.mbn" >"$node/firmware-name"
printf 'one' >"$driver_store/wrong/duplicate.mbn"
printf 'two' >"$driver_store/matching/duplicate.mbn"
run_extractor --stage "$scratch/ambiguous" -d "$driver_store"
[[ ! -e $scratch/ambiguous/$firmware_path/duplicate.mbn ]]
printf 'one' >"$driver_store/matching/duplicate.mbn"
run_extractor --stage "$scratch/identical" -d "$driver_store"
[[ $(<"$scratch/identical/$firmware_path/duplicate.mbn") == one ]]
echo "ok - differing variants require a unique match"

# A name that matches another as a regular expression keeps its manifest line.
printf 'first' >"$driver_store/matching/dotXmbn"
printf 'second' >"$driver_store/matching/dot.mbn"
printf '%s\0' "$firmware_path/dotXmbn" >"$node/firmware-name"
run_extractor --install --no-rebuild -d "$driver_store"
printf '%s\0' "$firmware_path/dot.mbn" >"$node/firmware-name"
run_extractor --install --no-rebuild -d "$driver_store"
[[ $(grep -c /dot "$scratch/root/var/lib/omarchy/qcom-firmware/manifest") == 2 ]]
echo "ok - manifest updates match firmware names exactly"

# A packaged zap shader still needs an initramfs entry when nothing is missing.
printf '%s\0' "$firmware_path/qccdsp8380.mbn" >"$node/firmware-name"
mkdir -p "$dt_root/gpu@0/zap-shader"
printf '%s\0' "$firmware_path/qcdxkmsuc8380.mbn" >"$dt_root/gpu@0/zap-shader/firmware-name"
zap="$firmware_path/qcdxkmsuc8380.mbn"
config="$scratch/root/etc/mkinitcpio.conf.d/qcom-firmware.conf"
for compression in zstd xz; do
  if [[ $compression == zstd ]]; then suffix=zst; else suffix=xz; fi
  printf 'zap' | "$compression" -c >"$firmware_root/$zap.$suffix"
  run_extractor --install --no-rebuild -d "$driver_store"
  [[ -z $(run_extractor --list-missing) ]]
  grep -Fq "$zap.$suffix" "$config"
  rm "$firmware_root/$zap.$suffix"
done
echo "ok - zstd and xz firmware are loadable and included in the initramfs"

# Arch Linux ARM's kernel loads xz firmware but not zstd.
set_kernel_config CONFIG_FW_LOADER_COMPRESS_XZ=y
printf 'zap' | zstd -c >"$firmware_root/$zap.zst"
[[ $(run_extractor --list-missing) == "$zap" ]]
rm "$firmware_root/$zap.zst"
set_kernel_config CONFIG_FW_LOADER_COMPRESS_ZSTD=y CONFIG_FW_LOADER_COMPRESS_XZ=y
echo "ok - zstd firmware counts as missing when the kernel cannot load it"

printf 'zap' | gzip >"$firmware_root/$zap.gz"
[[ $(run_extractor --list-missing) == "$zap" ]]
run_extractor --install --no-rebuild -d "$driver_store"
[[ ! -e $config ]]
printf 'zap' >"$driver_store/matching/qcdxkmsuc8380.mbn"
run_extractor --install --no-rebuild -d "$driver_store"
cmp "$driver_store/matching/qcdxkmsuc8380.mbn" "$firmware_root/updates/$zap"
grep -Fq "updates/$zap" "$config"
echo "ok - gzip does not hide missing firmware or prevent extraction"

# Compressed updates must not take precedence over a plain packaged file.
mv "$firmware_root/updates/$zap" "$firmware_root/$zap"
printf 'update' | zstd -c >"$firmware_root/updates/$zap.zst"
run_extractor --install --no-rebuild -d "$driver_store"
grep -Fq "$firmware_root/$zap" "$config"
if grep -Fq "updates/$zap" "$config"; then
  echo "not ok - firmware selection differs from the kernel search order" >&2
  exit 1
fi
printf 'update' >"$firmware_root/updates/$zap"
run_extractor --install --no-rebuild -d "$driver_store"
grep -Fq "updates/$zap" "$config"
echo "ok - plain firmware is preferred before compressed directory overrides"

# mkinitcpio sources the file and stops on a FILES entry that is gone. A copy
# moved away by hand gives way to what the kernel would load instead.
initramfs_files() { bash -uc 'FILES=(); . "$1" || exit 1; printf "%s\n" "${FILES[@]}"' _ "$config"; }
[[ $(initramfs_files) == "$firmware_root/updates/$zap" ]]
mv "$firmware_root/updates/$zap" "$scratch/moved-update"
[[ $(initramfs_files) == "$firmware_root/$zap" ]]
mv "$firmware_root/$zap" "$scratch/moved-packaged"
[[ $(initramfs_files) == "$firmware_root/updates/$zap.zst" ]]
mv "$firmware_root/updates/$zap.zst" "$scratch/moved-zst"
[[ -z $(initramfs_files) ]]
mv "$scratch/moved-zst" "$firmware_root/updates/$zap.zst"
mv "$scratch/moved-packaged" "$firmware_root/$zap"
mv "$scratch/moved-update" "$firmware_root/updates/$zap"
echo "ok - a zap shader moved away after the configuration was written does not stop the initramfs"

limine-update() { printf 'rebuild\n' >>"$QCOM_FW_ROOT/rebuilds"; }
omarchy-boot-rebuild() { printf 'rebuild\n' >>"$QCOM_FW_ROOT/rebuilds"; }
export -f limine-update omarchy-boot-rebuild
run_extractor --install -d "$driver_store"
[[ ! -e $scratch/root/rebuilds ]]
rm "$scratch/root/etc/mkinitcpio.conf.d/qcom-firmware.conf"
run_extractor --install -d "$driver_store"
[[ $(<"$scratch/root/rebuilds") == rebuild ]]
echo "ok - configuration-only changes rebuild the initramfs once"

# Reruns: an earlier stage, even an empty one, must not hide a later source.
rerun="$scratch/rerun"
rerun_dt="$rerun/device-tree"
adsp="qcom/glymur/vendor/board/qcadsp.mbn"
dtb="qcom/glymur/vendor/board/adsp_dtbs.elf"
windows_store="$rerun/windows/nvme0n1p3/Windows/System32/DriverStore/FileRepository/adsp.inf_1"
mkdir -p "$rerun_dt/remoteproc@0" "$rerun/root/run" "$rerun/empty-store" \
  "$rerun/store" "$rerun/adsp-only-store" "$windows_store"
printf '%s\0%s\0' "$adsp" "$dtb" >"$rerun_dt/remoteproc@0/firmware-name"
printf 'store-adsp' >"$rerun/store/qcadsp.mbn"
printf 'store-dtb' >"$rerun/store/adsp_dtbs.elf"
printf 'first-adsp' >"$rerun/adsp-only-store/qcadsp.mbn"
printf 'windows-adsp' >"$windows_store/qcadsp.mbn"
printf 'windows-dtb' >"$windows_store/adsp_dtbs.elf"

# For a subshell: NTFS partitions holding fake Windows trees $1/<device name>,
# by default one internal partition, or those that $TEST_PARTITIONS lists as
# "PATH|FSTYPE|TRAN|RM|HOTPLUG[|PARTLABEL]" lines, where a field may be empty.
# lsblk prints the requested columns as raw output does, an empty one as an
# empty string. The disk listing and each mount are recorded in $2.
# shellcheck disable=SC2329 # The stubs are exported to the extractor.
stub_windows_partition() {
  lsblk() {
    local arg previous="" path fstype tran rm hotplug partlabel column row
    local -a columns=()
    printf 'lsblk\n' >>"$TEST_SCAN_LOG"
    [[ -z ${TEST_NO_WINDOWS-} ]] || return 0
    for arg; do
      if [[ $previous == -*o ]]; then IFS=, read -ra columns <<<"$arg"; fi
      previous=$arg
    done
    while IFS='|' read -r path fstype tran rm hotplug partlabel; do
      if [[ $* == *-srpno* && ${*: -1} != "$path" ]]; then continue; fi
      row=""
      for column in "${columns[@]}"; do
        case $column in
          PATH) row+=" $path" ;;
          FSTYPE) row+=" $fstype" ;;
          TRAN) row+=" $tran" ;;
          RM) row+=" $rm" ;;
          HOTPLUG) row+=" $hotplug" ;;
          PARTLABEL) row+=" $partlabel" ;;
        esac
      done
      printf '%s\n' "${row# }"
      if [[ $* == *-srpno* && ${TEST_USB_PARENT:-} == "$path" ]]; then
        printf '0 0 usb\n'
      fi
    done <<<"${TEST_PARTITIONS:-/dev/nvme0n1p3|ntfs|nvme|0|0}"
  }
  mount() {
    local device=${*: -2:1} mount_point=${*: -1}
    printf 'mount %s\n' "$device" >>"$TEST_SCAN_LOG"
    cp -R "$TEST_WINDOWS/${device##*/}/." "$mount_point/"
  }
  umount() { find "$1" -mindepth 1 -delete; }
  export -f lsblk mount umount
  export TEST_WINDOWS=$1 TEST_SCAN_LOG=$2
}

(
  stub_windows_partition "$rerun/windows" "$rerun/scan.log"

  run_rerun() {
    QCOM_FW_DT_ROOT="$rerun_dt" \
      QCOM_FW_FIRMWARE_ROOT="$rerun/firmware" \
      QCOM_FW_ROOT="$rerun/root" \
      QCOM_FW_TEST_EUID=${QCOM_FW_TEST_EUID-0} \
      PATH="$test_bin:$PATH" \
      bash "$extractor" "$@"
  }
  reset_installed() { rm -rf "$rerun/firmware" "$rerun/root/var" "$TEST_SCAN_LOG"; mkdir -p "$rerun/firmware"; }
  installed() { cat "$rerun/firmware/updates/$1"; }

  stage="$rerun/stage"
  run_rerun --stage "$stage" -d "$rerun/empty-store"
  [[ -f $stage/manifest && ! -s $stage/manifest ]]
  run_rerun --stage "$stage" -d "$rerun/store"
  [[ $(<"$stage/$adsp") == store-adsp && $(<"$stage/$dtb") == store-dtb ]]
  [[ $(grep -c . "$stage/manifest") == 2 ]]
  output=$(run_rerun --stage "$stage")
  [[ $output == *"already staged"* ]]
  [[ ! -e $TEST_SCAN_LOG ]]
  echo "ok - a stage rerun adds files an earlier, empty stage lacked"

  partial="$rerun/partial-stage"
  run_rerun --stage "$partial" -d "$rerun/adsp-only-store"
  run_rerun --stage "$partial" -d "$rerun/store"
  [[ $(<"$partial/$adsp") == first-adsp && $(<"$partial/$dtb") == store-dtb ]]
  [[ $(grep -c "^$adsp " "$partial/manifest") == 1 && $(grep -c . "$partial/manifest") == 2 ]]
  echo "ok - a stage rerun keeps staged files and their manifest lines"

  # Only the test switch stands in for root, not the test path prefix.
  rm -f "$TEST_SCAN_LOG"
  if output=$(QCOM_FW_TEST_EUID=1000 run_rerun --stage "$rerun/user-stage" 2>&1); then
    echo "not ok - a first stage without root read the partitions" >&2
    exit 1
  fi
  [[ $output == *"must run as root to read the Windows partitions"* && ! -e $TEST_SCAN_LOG ]]
  if QCOM_FW_TEST_EUID=1000 run_rerun --install --no-rebuild -d "$rerun/store" >/dev/null 2>&1; then
    echo "not ok - an install without root went ahead" >&2
    exit 1
  fi
  echo "ok - reading the partitions and installing need root"

  # A rerun without root cannot read Windows, so it keeps the stage it has.
  user_partial="$rerun/user-partial"
  run_rerun --stage "$user_partial" -d "$rerun/adsp-only-store"
  output=$(QCOM_FW_TEST_EUID=1000 run_rerun --stage "$user_partial")
  [[ $output == *"already staged in $user_partial; run as root"* && ! -e $TEST_SCAN_LOG ]]
  [[ $(grep -c . "$user_partial/manifest") == 1 ]]
  echo "ok - a stage rerun without root keeps a partial stage and succeeds"

  # Neither a stage rerun nor an install reads or rewrites the stage manifest
  # once per firmware name. External commands naming it are counted; reads
  # with bash builtins are not.
  probe="$rerun/probe-stage"
  run_rerun --stage "$probe" -d "$rerun/adsp-only-store"
  # shellcheck disable=SC2329 # The wrappers are exported to the extractor.
  (
    manifest_access() {
      local tool=$1 arg
      shift
      for arg; do
        if [[ $arg == "$probe/manifest"* ]]; then
          printf '%s\n' "$tool" >>"$rerun/manifest.log"
          break
        fi
      done
      command "$tool" "$@"
    }
    awk() { manifest_access awk "$@"; }
    cat() { manifest_access cat "$@"; }
    cp() { manifest_access cp "$@"; }
    grep() { manifest_access grep "$@"; }
    mv() { manifest_access mv "$@"; }
    sed() { manifest_access sed "$@"; }
    export -f manifest_access awk cat cp grep mv sed
    export probe rerun

    run_rerun --stage "$probe" -d "$rerun/store"
    [[ $(<"$probe/$dtb") == store-dtb && $(command grep -c . "$rerun/manifest.log") -le 1 ]]
    rm "$rerun/manifest.log"
    reset_installed
    run_rerun --install --no-rebuild --stage-dir "$probe"
    [[ $(installed "$adsp") == first-adsp && $(installed "$dtb") == store-dtb ]]
    [[ ! -e $rerun/manifest.log || $(command grep -c . "$rerun/manifest.log") -le 1 ]]
  )
  echo "ok - no per-name stage manifest scans or rewrites"

  mkdir -p "$rerun/empty-stage"
  : >"$rerun/empty-stage/manifest"
  reset_installed
  run_rerun --install --no-rebuild --stage-dir "$rerun/empty-stage"
  [[ $(installed "$adsp") == windows-adsp && $(installed "$dtb") == windows-dtb ]]
  echo "ok - an empty stage does not hide the Windows partition"

  dtb_stage="$rerun/dtb-stage"
  mkdir -p "$dtb_stage/${dtb%/*}"
  printf 'staged-dtb' >"$dtb_stage/$dtb"
  printf '%s %s %s\n' "$dtb" 0 test >"$dtb_stage/manifest"
  reset_installed
  run_rerun --install --no-rebuild --stage-dir "$dtb_stage"
  [[ $(installed "$dtb") == staged-dtb && $(installed "$adsp") == windows-adsp ]]
  echo "ok - Windows supplies what a partial stage lacks, and the stage comes first"

  reset_installed
  run_rerun --install --no-rebuild --stage-dir "$stage"
  [[ $(installed "$adsp") == store-adsp && $(installed "$dtb") == store-dtb ]]
  [[ ! -e $TEST_SCAN_LOG ]]
  echo "ok - a complete stage is used without mounting Windows"

  printf 'unlisted' >"$dtb_stage/$adsp"
  reset_installed
  run_rerun --install --no-rebuild --stage-dir "$dtb_stage"
  [[ $(installed "$adsp") == windows-adsp ]]
  echo "ok - only files recorded in the stage manifest count as staged"

  # A manifest line whose file is gone does not count as staged either.
  rm "$dtb_stage/$dtb"
  reset_installed
  run_rerun --install --no-rebuild --stage-dir "$dtb_stage"
  [[ $(installed "$dtb") == windows-dtb ]]
  printf 'staged-dtb' >"$dtb_stage/$dtb"
  echo "ok - a manifest line without its file does not count as staged"

  reset_installed
  run_rerun --install --no-rebuild --stage-dir "$stage" -d "$rerun/adsp-only-store"
  [[ $(installed "$adsp") == first-adsp && ! -e $rerun/firmware/updates/$dtb ]]
  [[ ! -e $TEST_SCAN_LOG ]]
  echo "ok - -d replaces the stage and the Windows partitions"

  # After a full-disk install the stage is the only copy, even when a later
  # device tree names a staged image under another path.
  moved="$rerun/moved-stage"
  old_adsp="qcom/glymur/vendor/old-board/qcadsp.mbn"
  mkdir -p "$moved/${old_adsp%/*}" "$moved/${dtb%/*}"
  printf 'moved-adsp' >"$moved/$old_adsp"
  printf 'staged-dtb' >"$moved/$dtb"
  printf '%s 0 test\n%s 0 test\n' "$old_adsp" "$dtb" >"$moved/manifest"
  reset_installed
  run_rerun --install --no-rebuild --stage-dir "$moved"
  [[ $(installed "$adsp") == windows-adsp && $(installed "$dtb") == staged-dtb ]]
  reset_installed
  TEST_NO_WINDOWS=1 run_rerun --install --no-rebuild --stage-dir "$moved"
  [[ -s $TEST_SCAN_LOG ]]
  [[ $(installed "$adsp") == moved-adsp && $(installed "$dtb") == staged-dtb ]]
  printf '%s 0 test\n' "$dtb" >"$moved/manifest"
  reset_installed
  TEST_NO_WINDOWS=1 run_rerun --install --no-rebuild --stage-dir "$moved"
  [[ ! -e $rerun/firmware/updates/$adsp ]]
  echo "ok - a staged file under an older device-tree path is used after Windows"

  # The stage does not override Windows refusing ambiguous variants.
  mkdir -p "${windows_store%_1}_2"
  printf 'other-adsp' >"${windows_store%_1}_2/qcadsp.mbn"
  printf '%s 0 test\n%s 0 test\n' "$old_adsp" "$dtb" >"$moved/manifest"
  reset_installed
  run_rerun --install --no-rebuild --stage-dir "$moved" 2>"$rerun/warnings"
  grep -Fq "refusing ambiguous qcadsp.mbn" "$rerun/warnings"
  [[ ! -e $rerun/firmware/updates/$adsp && $(installed "$dtb") == staged-dtb ]]
  rm -r "${windows_store%_1}_2"
  echo "ok - a staged file by name does not replace a refused ambiguous match"

  # An installed system reads only internal disks; --stage, in the live
  # session, also reads removable and external ones. The disks: a USB stick,
  # a removable card that is neither USB nor hotplug, an internal disk whose
  # TRAN lsblk leaves empty, and a hotplug NVMe disk.
  (
    export TEST_WINDOWS="$rerun/disks"
    export TEST_PARTITIONS=$'/dev/sda1|ntfs|usb|1|0\n/dev/mmcblk0p1|ntfs|mmc|1|0\n/dev/nvme0n1p3|ntfs||0|0\n/dev/nvme1n1p3|ntfs|nvme|0|1'
    external=(sda1 mmcblk0p1 nvme1n1p3)
    inf="Windows/System32/DriverStore/FileRepository/adsp.inf_1"
    mkdir -p "$TEST_WINDOWS"/{sda1,mmcblk0p1,nvme0n1p3,nvme1n1p3}/"$inf"
    printf 'internal-adsp' >"$TEST_WINDOWS/nvme0n1p3/$inf/qcadsp.mbn"
    for disk in "${external[@]}"; do
      printf 'external-dtb' >"$TEST_WINDOWS/$disk/$inf/adsp_dtbs.elf"
    done
    reset_installed
    output=$(run_rerun --install --no-rebuild)
    [[ $(installed "$adsp") == internal-adsp && ! -e $rerun/firmware/updates/$dtb ]]
    [[ $output == *"not reading removable or external disk partition(s): /dev/sda1 /dev/mmcblk0p1 /dev/nvme1n1p3;"* ]]
    for disk in "${external[@]}"; do
      if grep -qx "mount /dev/$disk" "$TEST_SCAN_LOG"; then
        echo "not ok - an installed system mounted the removable or external /dev/$disk" >&2
        exit 1
      fi
    done
    reset_installed
    run_rerun --stage "$rerun/all-disks"
    [[ $(<"$rerun/all-disks/$adsp") == internal-adsp && $(<"$rerun/all-disks/$dtb") == external-dtb ]]
    for disk in nvme0n1p3 "${external[@]}"; do
      grep -qx "mount /dev/$disk" "$TEST_SCAN_LOG"
    done
  )
  echo "ok - an installed system reads only internal disks, the live session all"
)

# A board package can list firmware names that must not come from Windows.
board="$scratch/board"
board_dt="$board/device-tree"
provided_dir="$board/provided.d"
router="qcom/glymur/vendor/board/usb4-router.bin"
mkdir -p "$board_dt/remoteproc@0" "$board_dt/usb4@0" "$board/store" "$board/root" "$provided_dir"
printf 'vendor,board\0qcom,glymur\0' >"$board_dt/compatible"
printf '%s\0%s\0' "$adsp" "$dtb" >"$board_dt/remoteproc@0/firmware-name"
printf '%s\0' "$router" >"$board_dt/usb4@0/firmware-name"
printf 'store-adsp' >"$board/store/qcadsp.mbn"
printf 'store-dtb' >"$board/store/adsp_dtbs.elf"
printf 'store-router' >"$board/store/usb4-router.bin"

# Runs the extractor through any command in $board_wrapper.
board_wrapper=()
run_board() {
  QCOM_FW_DT_ROOT="$board_dt" \
    QCOM_FW_FIRMWARE_ROOT="$board/firmware" \
    QCOM_FW_ROOT="$board/root" \
    QCOM_FW_TEST_EUID=0 \
    QCOM_FW_PROVIDED_DIR="$provided_dir" \
    PATH="$test_bin:$PATH" \
    "${board_wrapper[@]}" bash "$extractor" "$@"
}
expected_missing=$(printf '%s\n' "$adsp" "$dtb")

[[ $(run_board --list-missing) == "$expected_missing"$'\n'"$router" ]]
printf '# Made by the board package from the Windows driver.\n  %s  # router image\n\n' "$router" \
  >"$provided_dir/other,board.list"
[[ $(run_board --list-missing) == "$expected_missing"$'\n'"$router" ]]
# A compatible string names a list in provided.d, never one in a subdirectory.
cp "$board_dt/compatible" "$board/compatible.saved"
printf 'vendor/board\0' >"$board_dt/compatible"
mkdir -p "$provided_dir/vendor"
printf '%s\n' "$router" >"$provided_dir/vendor/board.list"
[[ $(run_board --list-missing) == "$expected_missing"$'\n'"$router" ]]
mv "$board/compatible.saved" "$board_dt/compatible"
rm -r "$provided_dir/vendor"
echo "ok - firmware listed for another board, or under a path, is still reported missing"

mv "$provided_dir/other,board.list" "$provided_dir/vendor,board.list"
[[ $(run_board --list-missing) == "$expected_missing" ]]
run_board --stage "$board/stage" -d "$board/store"
[[ -f $board/stage/$adsp && ! -e $board/stage/$router ]]
[[ $(grep -c . "$board/stage/manifest") == 2 ]]
run_board --install --no-rebuild -d "$board/store"
[[ $(<"$board/firmware/updates/$adsp") == store-adsp && ! -e $board/firmware/updates/$router ]]
if grep -Fq "$router" "$board/root/var/lib/omarchy/qcom-firmware/manifest"; then
  echo "not ok - provided firmware is recorded as extracted" >&2
  exit 1
fi
[[ -z $(run_board --list-missing) ]]
echo "ok - listed firmware is neither searched for, installed nor reported missing"

# List syntax: a '#' is a comment only at the start of a line or after a space,
# and an entry with a space inside is skipped with a warning, not joined up.
board_list="$provided_dir/vendor,board.list"
cp "$board_list" "$board/list.saved"
printf '%s\n' "${router%/*}/usb4- router.bin" "$router#2" >"$board_list"
[[ $(run_board --list-missing 2>"$board/warnings") == "$router" ]]
grep -Fq "ignoring '${router%/*}/usb4- router.bin' in $board_list" "$board/warnings"
printf '\t%s\t# router image\r\n' "$router" >"$board_list"
[[ -z $(run_board --list-missing) ]]
echo "ok - list comments need a space before '#', and names with spaces are skipped"

# Root reads any file, so as root (CI runs these tests in a root container)
# run without the capabilities that let it.
unreadable_skip=""
if ((EUID == 0)); then
  board_wrapper=(setpriv '--bounding-set=-dac_override,-dac_read_search'
    '--inh-caps=-dac_override,-dac_read_search' --)
  if ! "${board_wrapper[@]}" true 2>/dev/null; then
    unreadable_skip="root can read it, and setpriv could not drop that capability"
  fi
fi
chmod 000 "$board_list"
if [[ -z $unreadable_skip ]] && "${board_wrapper[@]}" cat "$board_list" >/dev/null 2>&1; then
  unreadable_skip="this user can still read a mode 000 file"
fi
if [[ -z $unreadable_skip ]]; then
  output=$(run_board --list-missing 2>"$board/warnings")
fi
board_wrapper=()
chmod 644 "$board_list"
if [[ -z $unreadable_skip ]]; then
  [[ $output == "$router" ]]
  grep -Fq "ignoring $board_list: it cannot be read" "$board/warnings"
  echo "ok - an unreadable list is skipped with a warning"
else
  echo "ok - an unreadable list is skipped with a warning # SKIP $unreadable_skip"
fi
cp "$board/list.saved" "$board_list"

# A copy an earlier run installed before the name was listed is left in place,
# with a note, and no longer recorded. It is never removed, even with the same
# bytes, because a board's own tool may have written that file.
board_manifest="$board/root/var/lib/omarchy/qcom-firmware/manifest"
board_updates="$board/firmware/updates"
install_unlisted_router() {
  rm -f "$board_updates/$router"
  mv "$board_list" "$board/list.off"
  run_board --install --no-rebuild -d "$board/store" >/dev/null
  mv "$board/list.off" "$board_list"
  [[ $(<"$board_updates/$router") == store-router ]]
  grep -q "^$router " "$board_manifest"
}
install_listed_router() {
  local output
  output=$(run_board --install --no-rebuild -d "$board/store")
  [[ $(<"$board_updates/$router") == store-router ]]
  [[ $output == *"note: an earlier run installed $board_updates/$router, but $router is now listed in $board_list; the file is left in place and no longer recorded"* ]]
  if grep -q "^$router " "$board_manifest"; then
    echo "not ok - a listed name is still recorded as installed" >&2
    exit 1
  fi
}
install_unlisted_router
install_listed_router
[[ $(<"$board_updates/$adsp") == store-adsp ]]
install_unlisted_router
# The board's tool writes the same bytes there as a new file.
rm "$board_updates/$router"
printf 'store-router' >"$board_updates/$router"
install_listed_router
rm "$board_updates/$router"
echo "ok - a listed name's earlier copy is left in place and no longer recorded"

# A board also lists names nothing in Windows should supply: SOCCP firmware
# the machine's boot firmware loads before Linux, which no driver store holds,
# and a CDSP image the board holds back although Windows and the stage have it.
soccp="qcom/glymur/vendor/board/soccp.mbn"
soccp_dtb="qcom/glymur/vendor/board/soccp_dtb.mbn"
cdsp="qcom/glymur/vendor/board/qccdsp.mbn"
cdsp_dtb="qcom/glymur/vendor/board/cdsp_dtbs.elf"
board_store="$board/windows/nvme0n1p3/Windows/System32/DriverStore/FileRepository"
mkdir -p "$board_dt/remoteproc@1" "$board_dt/remoteproc@2" "$board/root/run" \
  "$board_store/cdsp.inf_1" "$board_store/adsp.inf_1"
printf '%s\0%s\0' "$soccp" "$soccp_dtb" >"$board_dt/remoteproc@1/firmware-name"
printf '%s\0%s\0' "$cdsp" "$cdsp_dtb" >"$board_dt/remoteproc@2/firmware-name"
printf 'windows-cdsp' >"$board_store/cdsp.inf_1/qccdsp.mbn"
printf 'windows-cdsp-dtb' >"$board_store/cdsp.inf_1/cdsp_dtbs.elf"
printf 'windows-adsp' >"$board_store/adsp.inf_1/qcadsp.mbn"
printf '%s\n' "# Loaded by the boot firmware." "$soccp" "$soccp_dtb" \
  "# Not tested on this board." "$cdsp" "$cdsp_dtb" >>"$board_list"
cdsp_stage="$board/cdsp-stage"
mkdir -p "$cdsp_stage/${cdsp%/*}"
printf 'staged-cdsp' >"$cdsp_stage/$cdsp"
printf 'staged-cdsp-dtb' >"$cdsp_stage/$cdsp_dtb"
printf '%s 0 test\n%s 0 test\n' "$cdsp" "$cdsp_dtb" >"$cdsp_stage/manifest"

(
  stub_windows_partition "$board/windows" "$board/scan.log"

  [[ -z $(run_board --list-missing) ]]
  output=$(run_board --stage "$board/later-stage")
  [[ $output == *"already installed or listed for this board"* && ! -e $board/later-stage ]]
  output=$(run_board --install --no-rebuild)
  [[ $output == *"skipping $soccp: listed in $board_list"* ]]
  run_board --install --no-rebuild --stage-dir "$cdsp_stage"
  [[ ! -e $TEST_SCAN_LOG ]]
  [[ ! -e $board_updates/$soccp && ! -e $board_updates/$cdsp && ! -e $board_updates/$cdsp_dtb ]]
  echo "ok - with only listed names left, nothing reads the disks or installs them"

  # Control: without the list, the same machine looks for them on the disks.
  mv "$board_list" "$board/list.off"
  [[ $(run_board --list-missing | grep -c .) == 5 ]]
  run_board --install --no-rebuild --stage-dir "$cdsp_stage"
  grep -qx lsblk "$TEST_SCAN_LOG"
  grep -qx 'mount /dev/nvme0n1p3' "$TEST_SCAN_LOG"
  [[ $(<"$board_updates/$cdsp") == staged-cdsp ]]
  echo "ok - without the list, the same machine scans the disks for them (control)"

  # Listing them again, without a scan, stops recording the copies that run
  # installed and leaves them in place with a note.
  mv "$board/list.off" "$board_list"
  rm "$TEST_SCAN_LOG"
  output=$(run_board --install --no-rebuild --stage-dir "$cdsp_stage")
  [[ ! -e $TEST_SCAN_LOG ]]
  [[ $(<"$board_updates/$cdsp") == staged-cdsp && $(<"$board_updates/$cdsp_dtb") == staged-cdsp-dtb ]]
  [[ $output == *"note: an earlier run installed $board_updates/$cdsp,"* ]]
  [[ $output == *"note: an earlier run installed $board_updates/$cdsp_dtb,"* ]]
  if grep -qe "^$cdsp " -e "^$cdsp_dtb " "$board_manifest"; then
    echo "not ok - listed names are still recorded as installed" >&2
    exit 1
  fi
  # The board package or the user removes them.
  rm "$board_updates/$cdsp" "$board_updates/$cdsp_dtb"
  echo "ok - listing the names again leaves the copies that run installed, unrecorded"

  # Something else missing still sends the extractor to Windows, for it alone.
  rm "$board_updates/$adsp"
  run_board --install --no-rebuild --stage-dir "$cdsp_stage"
  grep -qx lsblk "$TEST_SCAN_LOG"
  [[ $(<"$board_updates/$adsp") == windows-adsp ]]
  [[ ! -e $board_updates/$soccp && ! -e $board_updates/$cdsp && ! -e $board_updates/$cdsp_dtb ]]
  echo "ok - while Windows is read for other firmware, listed names are not installed"
)

# Windows keeps an older driver package beside the one it uses, and neither
# file of the pair is installed yet: both come from the package whose INF
# Windows ranks first (DriverVer date, then version), never one from each.
(
  newest="$scratch/newest"
  newest_dt="$newest/device-tree"
  newest_store="$newest/DriverStore"
  newest_fw="$newest/firmware"
  path=qcom/glymur/vendor/board
  mkdir -p "$newest_dt/remoteproc@2" "$newest_fw" \
    "$newest_store/qcnspmcdm.inf_arm64_old" "$newest_store/qcnspmcdm.inf_arm64_new"
  printf '%s\0%s\0' "$path/qccdsp.mbn" "$path/cdsp_dtbs.elf" >"$newest_dt/remoteproc@2/firmware-name"
  inf() { printf '\xff\xfe'; printf '[Version]\r\nDriverVer = %s\r\n' "$2" | iconv -f UTF-8 -t UTF-16LE; }
  inf x '01/27/2026,30.0.220.11010' >"$newest_store/qcnspmcdm.inf_arm64_old/qcnspmcdm.inf"
  inf x '05/21/2026,30.0.225.10000' >"$newest_store/qcnspmcdm.inf_arm64_new/qcnspmcdm.inf"
  for v in old new; do
    printf '%s-cdsp' "$v" >"$newest_store/qcnspmcdm.inf_arm64_$v/qccdsp.mbn"
    printf '%s-dtb' "$v" >"$newest_store/qcnspmcdm.inf_arm64_$v/cdsp_dtbs.elf"
  done
  # The older package is the newer file on disk, as after a restore.
  touch -t 203001010000 "$newest_store/qcnspmcdm.inf_arm64_old/"*

  run_newest() {
    QCOM_FW_DT_ROOT="$newest_dt" QCOM_FW_FIRMWARE_ROOT="$newest_fw" \
      QCOM_FW_ROOT="$newest/root" QCOM_FW_TEST_EUID=0 PATH="$test_bin:$PATH" \
      bash "$extractor" "$@"
  }

  run_newest --stage "$newest/stage" -d "$newest_store"
  [[ $(<"$newest/stage/$path/qccdsp.mbn") == new-cdsp && $(<"$newest/stage/$path/cdsp_dtbs.elf") == new-dtb ]]
  run_newest --install --no-rebuild -d "$newest_store"
  [[ $(<"$newest_fw/updates/$path/qccdsp.mbn") == new-cdsp && $(<"$newest_fw/updates/$path/cdsp_dtbs.elf") == new-dtb ]]
  echo "ok - with nothing installed, a pair comes whole from the package Windows ranks first"

  # Once one file of the pair is installed, its companion decides, as before:
  # an installed file matching no package refuses the other.
  rm "$newest_fw/updates/$path/cdsp_dtbs.elf"
  printf 'own-cdsp' >"$newest_fw/updates/$path/qccdsp.mbn"
  run_newest --install --no-rebuild -d "$newest_store" 2>"$newest/warnings" || true
  [[ ! -e $newest_fw/updates/$path/cdsp_dtbs.elf ]]
  grep -Fq "refusing ambiguous cdsp_dtbs.elf" "$newest/warnings"
  echo "ok - an installed companion still decides, and a mismatch still refuses"

  # Same DriverVer with different files, or an unreadable INF: refused.
  rm -r "$newest_fw/updates"
  inf x '05/21/2026,30.0.225.10000' >"$newest_store/qcnspmcdm.inf_arm64_old/qcnspmcdm.inf"
  run_newest --stage "$newest/tie" -d "$newest_store" 2>/dev/null
  [[ ! -e $newest/tie/$path/qccdsp.mbn && ! -e $newest/tie/$path/cdsp_dtbs.elf ]]
  printf '[Version]\nDriverVer = soon\n' >"$newest_store/qcnspmcdm.inf_arm64_old/qcnspmcdm.inf"
  run_newest --stage "$newest/unreadable" -d "$newest_store" 2>/dev/null
  [[ ! -e $newest/unreadable/$path/qccdsp.mbn ]]
  # A package missing half the pair is passed over (plain ASCII INF here).
  printf '[Version]\nDriverVer=12/31/2026,31.0.0.0\n' >"$newest_store/qcnspmcdm.inf_arm64_old/qcnspmcdm.inf"
  rm "$newest_store/qcnspmcdm.inf_arm64_old/cdsp_dtbs.elf"
  run_newest --stage "$newest/half" -d "$newest_store"
  [[ $(<"$newest/half/$path/qccdsp.mbn") == new-cdsp ]]
  echo "ok - equal or unreadable versions refuse, and an incomplete package is passed over"
)

# Retire: copies from Windows load before packaged firmware, so once packages
# ship every file of a device-tree node, its copies step aside and the
# packaged set loads instead of a mix of releases.
(
  rt="$scratch/retire"
  path=qcom/x1e80100/LENOVO/83ED
  set_kernel_config CONFIG_FW_LOADER_COMPRESS_ZSTD=y CONFIG_FW_LOADER_COMPRESS_XZ=y
  mkdir -p "$rt/dt/remoteproc@0" "$rt/dt/remoteproc@1" "$rt/dt/gpu@0/zap-shader" "$rt/fw/$path" \
    "$rt/store/cdsp" "$rt/store/adsp" "$rt/store/gpu"
  printf '%s\0%s\0' "$path/qccdsp8380.mbn" "$path/cdsp_dtbs.elf" >"$rt/dt/remoteproc@0/firmware-name"
  printf '%s\0' "$path/qcadsp8380.mbn" >"$rt/dt/remoteproc@1/firmware-name"
  printf '%s\0' "$path/qcdxkmsuc8380.mbn" >"$rt/dt/gpu@0/zap-shader/firmware-name"
  # Packages ship the CDSP image but not its device-tree image.
  printf 'old-cdsp' >"$rt/fw/$path/qccdsp8380.mbn"
  printf 'windows-dtb' >"$rt/store/cdsp/cdsp_dtbs.elf"
  printf 'windows-adsp' >"$rt/store/adsp/qcadsp8380.mbn"
  printf 'windows-zap' >"$rt/store/gpu/qcdxkmsuc8380.mbn"
  run_retire() {
    QCOM_FW_DT_ROOT="$rt/dt" \
      QCOM_FW_FIRMWARE_ROOT="$rt/fw" \
      QCOM_FW_ROOT="$rt/root" \
      QCOM_FW_TEST_EUID=0 \
      PATH="$test_bin:$PATH" \
      bash "$extractor" "$@"
  }
  run_retire --install --no-rebuild -d "$rt/store" >/dev/null
  run_retire --retire --no-rebuild >/dev/null
  [[ $(<"$rt/fw/updates/$path/cdsp_dtbs.elf") == windows-dtb ]]

  # Packages catch up with the same content (the zap shader compressed); the
  # ADSP copy was changed by hand since.
  printf 'new-cdsp' >"$rt/fw/$path/qccdsp8380.mbn"
  printf 'windows-dtb' >"$rt/fw/$path/cdsp_dtbs.elf"
  printf 'packaged-adsp' >"$rt/fw/$path/qcadsp8380.mbn"
  printf 'windows-zap' | xz -c >"$rt/fw/$path/qcdxkmsuc8380.mbn.xz"
  printf 'edited' >"$rt/fw/updates/$path/qcadsp8380.mbn"
  run_retire --retire --no-rebuild >/dev/null 2>"$rt/err"
  [[ ! -e $rt/fw/updates/$path/cdsp_dtbs.elf && ! -e $rt/fw/updates/$path/qcdxkmsuc8380.mbn ]]
  [[ $(<"$rt/fw/updates/$path/qcadsp8380.mbn") == edited ]]
  grep -Fq "keeping $rt/fw/updates/$path/qcadsp8380.mbn" "$rt/err"
  grep -Fq "it is not the unchanged file this tool installed" "$rt/err"
  [[ $(cut -d' ' -f1 "$rt/root/var/lib/omarchy/qcom-firmware/manifest") == "$path/qcadsp8380.mbn" ]]
  grep -Fq "$rt/fw/$path/qcdxkmsuc8380.mbn.xz" "$rt/root/etc/mkinitcpio.conf.d/qcom-firmware.conf"
  echo "ok - --retire removes unchanged copies once packages ship their whole node, and the zap shader entry follows"
)

# Retire keeps a Windows copy that differs from the packaged file, even when
# it is the unchanged copy this tool installed: the packaged file can be a
# different vendor release, signed for another board.
(
  rd="$scratch/retire-differs"
  path=qcom/x1p42100/ASUSTeK/vivobook-s15
  set_kernel_config CONFIG_FW_LOADER_COMPRESS_ZSTD=y CONFIG_FW_LOADER_COMPRESS_XZ=y
  mkdir -p "$rd/dt/remoteproc@0" "$rd/fw/$path" "$rd/fw/updates/$path" "$rd/root/var/lib/omarchy/qcom-firmware"
  printf '%s\0%s\0' "$path/qcadsp8380.mbn" "$path/adsp_dtbs.elf" >"$rd/dt/remoteproc@0/firmware-name"
  for name in qcadsp8380.mbn adsp_dtbs.elf; do
    printf 'windows-%s' "$name" >"$rd/fw/updates/$path/$name"
    printf '%s %s /windows/%s 2026-01-01T00:00:00Z\n' "$path/$name" \
      "$(sha256sum <"$rd/fw/updates/$path/$name" | cut -d' ' -f1)" "$name" >>"$rd/root/var/lib/omarchy/qcom-firmware/manifest"
  done
  printf 'windows-qcadsp8380.mbn' | xz -c >"$rd/fw/$path/qcadsp8380.mbn.xz"
  printf 'packaged-adsp_dtbs.elf' | xz -c >"$rd/fw/$path/adsp_dtbs.elf.xz"
  QCOM_FW_DT_ROOT="$rd/dt" QCOM_FW_FIRMWARE_ROOT="$rd/fw" QCOM_FW_ROOT="$rd/root" \
    QCOM_FW_TEST_EUID=0 PATH="$test_bin:$PATH" \
    bash "$extractor" --retire --no-rebuild >/dev/null 2>"$rd/err"
  [[ $(<"$rd/fw/updates/$path/qcadsp8380.mbn") == windows-qcadsp8380.mbn ]]
  [[ $(<"$rd/fw/updates/$path/adsp_dtbs.elf") == windows-adsp_dtbs.elf ]]
  grep -Fq "the packaged firmware differs from the extracted copy" "$rd/err"
  grep -Fq "$path/adsp_dtbs.elf" "$rd/root/var/lib/omarchy/qcom-firmware/manifest"

  # The packaged device-tree image catches up with the Windows content: both go.
  rm "$rd/fw/$path/adsp_dtbs.elf.xz"
  printf 'windows-adsp_dtbs.elf' | xz -c >"$rd/fw/$path/adsp_dtbs.elf.xz"
  QCOM_FW_DT_ROOT="$rd/dt" QCOM_FW_FIRMWARE_ROOT="$rd/fw" QCOM_FW_ROOT="$rd/root" \
    QCOM_FW_TEST_EUID=0 PATH="$test_bin:$PATH" \
    bash "$extractor" --retire --no-rebuild >/dev/null 2>&1
  [[ ! -e $rd/fw/updates/$path/qcadsp8380.mbn && ! -e $rd/fw/updates/$path/adsp_dtbs.elf ]]
  echo "ok - --retire keeps a node's Windows copies when a packaged file differs, and retires them once the content matches"
)

# Retire never splits a node: a changed or unrecorded companion, a name an
# incomplete node still uses, a board's provided.d entry, a symlinked updates
# directory and a kernel whose decompressors are unknown all keep the copies.
(
  rs="$scratch/retire-safety"
  p=qcom/x1e80100/TEST/board
  # fresh NODE:NAME,NAME ...
  fresh() {
    local spec name
    rm -rf "$rs"
    mkdir -p "$rs/fw/$p" "$rs/fw/updates/$p" "$rs/root/var/lib/omarchy/qcom-firmware"
    for spec in "$@"; do
      mkdir -p "$rs/dt/${spec%%:*}"
      for name in ${spec#*:}; do
        printf '%s\0' "$p/$name" >>"$rs/dt/${spec%%:*}/firmware-name"
      done
    done
  }
  copied() {
    printf 'windows-%s' "$1" >"$rs/fw/updates/$p/$1"
    printf '%s %s /windows/%s 2026-01-01T00:00:00Z\n' "$p/$1" \
      "$(sha256sum <"$rs/fw/updates/$p/$1" | cut -d' ' -f1)" "$1" >>"$rs/root/var/lib/omarchy/qcom-firmware/manifest"
  }
  # Same content as copied(): retire only removes a copy the packaged file matches.
  packaged() { printf 'windows-%s' "$1" >"$rs/fw/$p/$1"; }
  retire() {
    QCOM_FW_DT_ROOT="$rs/dt" \
      QCOM_FW_FIRMWARE_ROOT="$rs/fw" \
      QCOM_FW_ROOT="$rs/root" \
      QCOM_FW_PROVIDED_DIR="$rs/provided" \
      QCOM_FW_TEST_EUID=0 \
      PATH="$test_bin:$PATH" \
      bash "$extractor" --retire --no-rebuild >/dev/null 2>&1
  }
  kept() {
    local name
    for name; do
      [[ -f $rs/fw/updates/$p/$name ]] || { echo "not ok - $name was retired from a node that keeps its copies" >&2; exit 1; }
    done
  }

  fresh "remoteproc@0:a.mbn b.elf"; copied a.mbn; copied b.elf; packaged a.mbn; packaged b.elf
  retire
  [[ ! -e $rs/fw/updates/$p/a.mbn && ! -e $rs/fw/updates/$p/b.elf ]]

  fresh "remoteproc@0:a.mbn b.elf"; copied a.mbn; copied b.elf; packaged a.mbn; packaged b.elf
  printf 'edited' >"$rs/fw/updates/$p/b.elf"
  retire; kept a.mbn b.elf

  fresh "remoteproc@0:a.mbn b.elf"; copied a.mbn; packaged a.mbn; packaged b.elf
  printf 'unrecorded' >"$rs/fw/updates/$p/b.elf"
  retire; kept a.mbn b.elf

  fresh "remoteproc@0:a.mbn" "remoteproc@1:a.mbn b.elf"; copied a.mbn; copied b.elf; packaged a.mbn
  retire; kept a.mbn b.elf

  # c.elf is not packaged, so the second node keeps a.mbn, and the first node,
  # tied to it through a.mbn, keeps b.elf with it.
  fresh "remoteproc@0:a.mbn b.elf" "remoteproc@1:a.mbn c.elf"; copied a.mbn; copied b.elf; copied c.elf
  packaged a.mbn; packaged b.elf
  retire; kept a.mbn b.elf c.elf

  fresh "remoteproc@0:a.mbn"; copied a.mbn; packaged a.mbn
  printf 'test,board\0' >"$rs/dt/compatible"
  mkdir -p "$rs/provided"
  printf '%s\n' "$p/a.mbn" >"$rs/provided/test,board.list"
  retire; kept a.mbn

  fresh "remoteproc@0:a.mbn"; copied a.mbn; printf 'packaged' | zstd -q >"$rs/fw/$p/a.mbn.zst"
  QCOM_FW_KERNEL_CONFIG="$rs/no-config" retire; kept a.mbn

  # updates/qcom leads into the packaged tree: the packaged file stays.
  fresh "remoteproc@0:a.mbn"; packaged a.mbn
  rm -r "$rs/fw/updates/qcom"
  ln -s ../qcom "$rs/fw/updates/qcom"
  printf '%s %s /windows/a 2026-01-01T00:00:00Z\n' "$p/a.mbn" \
    "$(sha256sum <"$rs/fw/$p/a.mbn" | cut -d' ' -f1)" >"$rs/root/var/lib/omarchy/qcom-firmware/manifest"
  retire
  [[ -f $rs/fw/$p/a.mbn ]]

  # Without a manifest, the zap shader's entry still follows a format change.
  fresh "gpu@0/zap-shader:zap.mbn"
  printf 'zap' | xz -c >"$rs/fw/$p/zap.mbn.xz"
  mkdir -p "$rs/root/etc/mkinitcpio.conf.d"
  printf 'FILES+=(%s)\n' "$rs/fw/$p/zap.mbn.zst" >"$rs/root/etc/mkinitcpio.conf.d/qcom-firmware.conf"
  retire
  grep -Fq "$rs/fw/$p/zap.mbn.xz" "$rs/root/etc/mkinitcpio.conf.d/qcom-firmware.conf"
  echo "ok - --retire keeps a node's copies unless all of them can go, and repairs the zap shader entry without a manifest"
)

# The IdeaCentre Mini 01Q8X10's Snapdragon X Plus model ran the Snapdragon X
# model's tree, and its boot image is built before it first runs its own.
(
  mini="$scratch/ideacentre-mini"
  hamoa=qcom/x1e80100/LENOVO/91B6/qcdxkmsuc8380.mbn
  purwa=qcom/x1p42100/LENOVO/91B6/qcdxkmsucpurwa.mbn
  mini_config="$mini/root/etc/mkinitcpio.conf.d/qcom-firmware.conf"
  # shellcheck disable=SC2329 # Exported callback in the extractor child.
  omarchy-boot-rebuild() { echo rebuilt >>"$QCOM_FW_ROOT/rebuilds"; }
  export -f omarchy-boot-rebuild
  mini_retire() {
    QCOM_FW_DT_ROOT="$mini/dt" QCOM_FW_FIRMWARE_ROOT="$mini/fw" \
      QCOM_FW_ROOT="$mini/root" QCOM_FW_TEST_EUID=0 bash "$extractor" --retire >/dev/null
  }
  mini_files() { bash -uc 'FILES=(); . "$1" || exit 1; printf "%s\n" "${FILES[@]}"' _ "$mini_config"; }
  # Sets the tree's root compatibles and its zap shader.
  mini_tree() {
    rm -rf "$mini/dt"
    mkdir -p "$mini/dt/gpu@0/zap-shader"
    printf '%s\0' "$1" "$2" >"$mini/dt/compatible"
    printf '%s\0' "$3" >"$mini/dt/gpu@0/zap-shader/firmware-name"
  }
  mkdir -p "$mini/root" "$mini/fw/${hamoa%/*}" "$mini/fw/${purwa%/*}"
  printf 'hamoa' | xz -c >"$mini/fw/$hamoa.xz"
  printf 'purwa' | xz -c >"$mini/fw/$purwa.xz"
  both=$(printf '%s\n' "$mini/fw/$hamoa.xz" "$mini/fw/$purwa.xz" | sort)

  mini_tree lenovo,purwa-ideacentre-mini-01q8x10 lenovo,ideacentre-mini-01q8x10 "$purwa"
  mini_retire
  [[ $(mini_files | sort) == "$both" && $(wc -l <"$mini/root/rebuilds") -eq 1 ]]
  # Nothing changes on a second run, so nothing is rebuilt.
  mini_retire
  [[ $(wc -l <"$mini/root/rebuilds") -eq 1 ]]

  mini_tree lenovo,hamoa-ideacentre-mini-01q8x10 lenovo,ideacentre-mini-01q8x10 "$hamoa"
  mini_retire
  [[ $(mini_files | sort) == "$both" ]]

  # A shader that is not installed is left out, and no other board gets both.
  rm "$mini/fw/$purwa.xz"
  mini_retire
  [[ $(mini_files) == "$mini/fw/$hamoa.xz" ]]
  printf 'purwa' | xz -c >"$mini/fw/$purwa.xz"
  mini_tree lenovo,thinkcentre-neo-50q-qc qcom,x1p42100 "$purwa"
  mini_retire
  [[ $(mini_files) == "$mini/fw/$purwa.xz" ]]
  echo "ok - the IdeaCentre Mini's initramfs gets both models' zap shaders, whichever tree runs"
)

# Minimal ELF32 fixtures with loadable split segments at their actual indices.
# No real vendor firmware is included. Sizes, not signatures, are under test.
mdt_u32() {
  local n=$1
  printf '%b' "$(printf '\\%03o\\%03o\\%03o\\%03o' "$((n & 255))" "$(((n >> 8) & 255))" "$(((n >> 16) & 255))" "$(((n >> 24) & 255))")"
}
make_mdt() {
  local out=$1 spec count=2 index i bytes type offset flags memsz metadata_size
  shift
  local -A sizes=()
  for spec; do
    index=${spec%%:*}; sizes[$index]=${spec#*:}
    ((index < count)) || count=$((index + 1))
  done
  {
    mdt_u32 $((0x464c457f)); mdt_u32 $((0x00010101)); mdt_u32 0; mdt_u32 0
    mdt_u32 $((0x00a40002)); mdt_u32 1; mdt_u32 0; mdt_u32 52
    mdt_u32 0; mdt_u32 0; mdt_u32 $(((32 << 16) | 52)); mdt_u32 "$count"; mdt_u32 0
    metadata_size=$((52 + count * 32))
    for ((i = 0; i < count; i++)); do
      type=1; offset=$((65536 + i * 4096)); bytes=${sizes[$i]:-0}; memsz=$bytes; flags=0
      if ((i == 0)); then
        type=0; offset=0; bytes=$metadata_size; memsz=0
      elif ((i == 1)); then
        type=0; bytes=4; memsz=4; flags=$((0x02000000))
      fi
      mdt_u32 "$type"; mdt_u32 "$offset"; mdt_u32 0; mdt_u32 0
      mdt_u32 "$bytes"; mdt_u32 "$memsz"; mdt_u32 "$flags"; mdt_u32 0
    done
    printf hash
  } >"$out"
}

# A Googlebook has no Windows: its DSP images are split (.mdt plus .bNN
# segments) in image/ on the internal FAT partition labelled modem_a.
(
  gb="$scratch/googlebook"
  p=qcom/x1e80100/google/mica
  mkdir -p "$gb/dt/remoteproc@0" "$gb/fw" "$gb/disks/nvme0n1p20/image" "$gb/disks/sda5/image" \
    "$gb/disks/nvme0n1p21/image"
  printf 'google,mica\0qcom,x1e80100\0' >"$gb/dt/compatible"
  printf '%s\0%s\0' "$p/adsp.mdt" "$p/adsp_dtb.mdt" >"$gb/dt/remoteproc@0/firmware-name"
  for f in adsp.mdt adsp.b00 adsp.b01 adsp.b02 adsp.b12 adsp_dtb.mdt adsp_dtb.b00 adsp_dtb.b02 adspua.jsn; do
    printf 'mica-%s' "$f" >"$gb/disks/nvme0n1p20/image/$f"
    printf 'stick-%s' "$f" >"$gb/disks/sda5/image/$f"
  done
  make_mdt "$gb/disks/nvme0n1p20/image/adsp.mdt" \
    "2:$(stat -c %s "$gb/disks/nvme0n1p20/image/adsp.b02")" \
    "12:$(stat -c %s "$gb/disks/nvme0n1p20/image/adsp.b12")"
  # FAT keeps the case it was given; the installed names follow the device tree.
  printf 'mica-ADSP_DTB.B01' >"$gb/disks/nvme0n1p20/image/ADSP_DTB.B01"
  make_mdt "$gb/disks/nvme0n1p20/image/adsp_dtb.mdt" \
    "2:$(stat -c %s "$gb/disks/nvme0n1p20/image/adsp_dtb.b02")"
  # A partition with another label is not read, whatever it holds.
  printf 'other' >"$gb/disks/nvme0n1p21/image/adsp.mdt"
  stub_windows_partition "$gb/disks" "$gb/scan.log"
  partitions=$'/dev/sda5|vfat|usb|1|1|modem_a\n/dev/nvme0n1p20|vfat|nvme|0|0|modem_a\n/dev/nvme0n1p21|vfat|nvme|0|0|modem_b'
  run_gb() {
    TEST_PARTITIONS="$partitions" \
      QCOM_FW_DT_ROOT="$gb/dt" \
      QCOM_FW_FIRMWARE_ROOT="$gb/fw" \
      QCOM_FW_ROOT="$gb/root" \
      QCOM_FW_TEST_EUID=0 \
      PATH="$test_bin:$PATH" \
      bash "$extractor" "$@"
  }
  mkdir -p "$gb/root/run"
  expected=(adsp.mdt adsp.b00 adsp.b01 adsp.b02 adsp.b12 adsp_dtb.mdt adsp_dtb.b00 adsp_dtb.b01 adsp_dtb.b02)
  same_set() {
    local dir=$1 f
    for f in "${expected[@]}"; do
      cmp -s "$dir/$p/$f" "$gb/disks/nvme0n1p20/image/${f/adsp_dtb.b01/ADSP_DTB.B01}" || {
        echo "not ok - $dir/$p/$f is not the internal disk's copy" >&2
        exit 1
      }
    done
    [[ ! -e $dir/$p/adspua.jsn ]]
  }

  # No qualified compatible: do not read a modem partition just for its label.
  printf 'qcom,other-board\0' >"$gb/dt/compatible"
  run_gb --stage "$gb/not-mica" >/dev/null 2>&1
  if grep -q '^mount' "$gb/scan.log"; then
    echo "not ok - an excluded source was mounted" >&2; exit 1
  fi
  printf 'google,mica\0qcom,x1e80100\0' >"$gb/dt/compatible"
  rm -f "$gb/scan.log"
  echo "ok - modem partition scanning is gated to Mica"

  # A second internal source is ambiguous, even if one has no useful images.
  saved_partitions=$partitions
  partitions+=$'\n/dev/nvme1n1p20|vfat|nvme|0|0|modem_a'
  run_gb --stage "$gb/ambiguous" >"$gb/ambiguous.log" 2>&1
  grep -q 'refusing ambiguous firmware sources' "$gb/ambiguous.log"
  if grep -q '^mount' "$gb/scan.log"; then
    echo "not ok - an excluded source was mounted" >&2; exit 1
  fi
  partitions=$saved_partitions

  # A USB-backed partition can have an empty TRAN itself and RM=HOTPLUG=0.
  partitions=$'/dev/sda5|vfat||0|0|modem_a'
  TEST_USB_PARENT=/dev/sda5 run_gb --stage "$gb/usb-parent" >/dev/null 2>&1
  if grep -q '^mount' "$gb/scan.log"; then
    echo "not ok - an excluded source was mounted" >&2; exit 1
  fi
  partitions=$saved_partitions
  rm -f "$gb/scan.log"
  echo "ok - ambiguous internal sources and USB-backed partitions are never mounted"

  # A Windows USB stick must not bypass the Mica source policy either.
  partitions=$'/dev/sda5|ntfs|usb|1|1|Windows'
  run_gb --stage "$gb/ntfs-usb" >/dev/null 2>&1
  if grep -q '^mount' "$gb/scan.log"; then
    echo "not ok - an excluded source was mounted" >&2; exit 1
  fi
  partitions=$saved_partitions
  rm -f "$gb/scan.log"
  echo "ok - Mica automatic scans never fall back to Windows partitions"

  # Live session: the stick's modem_a and the other slot are never read.
  output=$(run_gb --stage "$gb/stage")
  same_set "$gb/stage"
  [[ $(grep -c . "$gb/stage/manifest") == "${#expected[@]}" ]]
  [[ $output == *"not reading the firmware partition on a removable or external disk: /dev/sda5"* ]]
  if grep -Eqx 'mount /dev/(sda5|nvme0n1p21)' "$gb/scan.log"; then
    echo "not ok - a stick's or the other slot's firmware partition was mounted" >&2
    exit 1
  fi
  echo "ok - a Googlebook's split DSP images are staged with their segments, from the internal modem_a only"

  # A stale ledger must not hide lost or corrupt staged segments.
  rm "$gb/stage/$p/adsp.b00"
  run_gb --stage "$gb/stage" >/dev/null
  same_set "$gb/stage"
  printf 'corrupt' >"$gb/stage/$p/adsp.b00"
  run_gb --stage "$gb/stage" >/dev/null
  same_set "$gb/stage"
  echo "ok - staging repairs missing or damaged recorded split segments"

  # Required ELF segments must exist before publishing an image at all,
  # even on the first copy when no manifest can describe the missing file.
  mkdir -p "$gb/incomplete"
  cp "$gb/disks/nvme0n1p20/image/"adsp.* "$gb/incomplete/"
  rm "$gb/incomplete/adsp.b12"
  if run_gb --stage "$gb/incomplete-stage" -d "$gb/incomplete" >/dev/null 2>&1; then
    echo 'not ok - incomplete source was accepted' >&2; exit 1
  fi
  [[ ! -e $gb/incomplete-stage/$p/adsp.mdt ]]
  cp "$gb/disks/nvme0n1p20/image/adsp.b12" "$gb/incomplete/"
  run_gb --stage "$gb/incomplete-stage" -d "$gb/incomplete" >/dev/null 2>&1
  cmp "$gb/incomplete-stage/$p/adsp.b12" "$gb/incomplete/adsp.b12"
  printf x >"$gb/incomplete/adsp.b12"
  if run_gb --stage "$gb/truncated-stage" -d "$gb/incomplete" >/dev/null 2>&1; then
    echo 'not ok - truncated source segment was accepted' >&2; exit 1
  fi
  [[ ! -e $gb/truncated-stage/$p/adsp.mdt ]]
  echo "ok - ELF-required split segments must be present and full-sized before publication"

  # The installer's chroot: everything comes from the stage, no disk is read.
  rm -f "$gb/scan.log"
  run_gb --install --no-rebuild --stage-dir "$gb/stage" >/dev/null
  same_set "$gb/fw/updates"
  if [[ -e $gb/scan.log ]] && grep -q '^mount' "$gb/scan.log"; then
    echo "not ok - complete stage caused a disk mount" >&2; exit 1
  fi
  [[ -z $(run_gb --list-missing) ]]
  manifest="$gb/root/var/lib/omarchy/qcom-firmware/manifest"
  [[ $(grep -c . "$manifest") == "${#expected[@]}" ]]

  # Neither installing a damaged stage nor rerunning an interrupted install
  # may report an MDT complete while a recorded segment is absent.
  rm "$gb/stage/$p/adsp.b00" "$gb/fw/updates/$p/adsp.b00"
  run_gb --install --no-rebuild --stage-dir "$gb/stage" >/dev/null
  same_set "$gb/fw/updates"
  rm "$gb/fw/updates/$p/adsp.b01"
  [[ $(run_gb --list-missing) == "$p/adsp.mdt" ]]
  run_gb --install --no-rebuild -d "$gb/disks/nvme0n1p20/image" >/dev/null
  same_set "$gb/fw/updates"
  echo "ok - installation repairs recorded split segments and rejects an incomplete stage"

  # An installed system without a stage reads the internal partition itself.
  rm -rf "$gb/fw/updates" "$gb/root/var"
  run_gb --install --no-rebuild >/dev/null
  same_set "$gb/fw/updates"
  grep -qx 'mount /dev/nvme0n1p20' "$gb/scan.log"
  echo "ok - --install puts a split image's segments beside it, from the stage or the internal disk"

  # Mica never rebuilds through incidental UEFI tools. A missing or failed
  # board tool must be visible, and --no-rebuild never invokes it.
  # shellcheck disable=SC2329 # Exported fixture stub invoked by the extractor child.
  limine-update() { echo 'unexpected UEFI rebuild' >&2; return 97; }
  # shellcheck disable=SC2329 # Exported fixture stub invoked by the extractor child.
  omarchy-boot-rebuild() { echo 'unexpected generic rebuild' >&2; return 98; }
  export -f limine-update omarchy-boot-rebuild
  rm "$gb/fw/updates/$p/adsp.mdt"
  if run_gb --install -d "$gb/disks/nvme0n1p20/image" >"$gb/rebuild.log" 2>&1; then
    echo 'not ok - missing Mica boot tooling was accepted' >&2; exit 1
  fi
  grep -q 'Mica boot tooling is missing' "$gb/rebuild.log"
  # shellcheck disable=SC2329 # Exported fixture stub invoked by the extractor child.
  omarchy-googlebook-boot() { printf '%s\n' "$*" >>"$QCOM_FW_ROOT/rebuilds"; return "${TEST_REBUILD_STATUS:-0}"; }
  export -f omarchy-googlebook-boot
  rm "$gb/fw/updates/$p/adsp.mdt"
  run_gb --install -d "$gb/disks/nvme0n1p20/image" >/dev/null
  [[ $(<"$gb/root/rebuilds") == rebuild ]]
  rm "$gb/fw/updates/$p/adsp.mdt"
  if TEST_REBUILD_STATUS=7 run_gb --install -d "$gb/disks/nvme0n1p20/image" >/dev/null 2>&1; then
    echo 'not ok - failed Mica rebuild was accepted' >&2; exit 1
  fi
  rm "$gb/root/rebuilds" "$gb/fw/updates/$p/adsp.mdt"
  run_gb --install --no-rebuild -d "$gb/disks/nvme0n1p20/image" >/dev/null
  [[ ! -e $gb/root/rebuilds ]]
  echo "ok - Mica rebuilds only through its board tool and propagates failures"

  # No packaged header means retirement is not yet possible, not a warning.
  # Exercise both the recorded-segment and unrecorded-override warning paths.
  before_manifest=$(cat "$manifest")
  printf 'unrecorded' >"$gb/fw/updates/$p/adsp.b03"
  output=$(run_gb --retire --no-rebuild 2>&1)
  [[ $output != *"keeping split image"* ]]
  same_set "$gb/fw/updates"
  [[ $(cat "$manifest") == "$before_manifest" ]]
  [[ $(<"$gb/fw/updates/$p/adsp.b03") == unrecorded ]]
  rm "$gb/fw/updates/$p/adsp.b03"
  echo "ok - split retirement stays quiet and preserves copies before packaged headers exist"

  # A hand-edited segment keeps the whole node once packages catch up.
  mkdir -p "$gb/fw/$p"
  for f in "${expected[@]}"; do
    cp "$gb/fw/updates/$p/$f" "$gb/fw/$p/$f"
  done
  printf 'edited' >"$gb/fw/updates/$p/adsp.b01"
  run_gb --retire --no-rebuild >/dev/null 2>&1
  [[ -f $gb/fw/updates/$p/adsp.mdt && -f $gb/fw/updates/$p/adsp_dtb.b00 ]]
  # Identical headers alone are insufficient: keep the node if a packaged
  # segment is missing, different, or cannot be decompressed.
  printf 'mica-adsp.b01' >"$gb/fw/updates/$p/adsp.b01"
  for fault in missing different corrupt; do
    rm -f "$gb/fw/$p/adsp.b01" "$gb/fw/$p/adsp.b01.xz"
    case $fault in
      different) printf 'other-board' >"$gb/fw/$p/adsp.b01" ;;
      corrupt) printf 'invalid-xz' >"$gb/fw/$p/adsp.b01.xz" ;;
    esac
    output=$(run_gb --retire --no-rebuild 2>&1)
    [[ $output == *"recorded segment $p/adsp.b01 has no verified matching packaged replacement"* ]]
    same_set "$gb/fw/updates"
    [[ $(grep -c . "$manifest") == "${#expected[@]}" ]]
  done
  printf 'mica-adsp.b01' | xz -c >"$gb/fw/$p/adsp.b01.xz"
  echo "ok - split firmware retirement requires matching loadable packaged segments"

  printf 'unrecorded' >"$gb/fw/updates/$p/adsp.b03"
  printf 'packaged-extra' >"$gb/fw/$p/adsp.b03"
  output=$(run_gb --retire --no-rebuild 2>&1)
  [[ $output == *"unrecorded segment override $gb/fw/updates/$p/adsp.b03"* ]]
  same_set "$gb/fw/updates"
  [[ $(<"$gb/fw/updates/$p/adsp.b03") == unrecorded ]]
  rm "$gb/fw/updates/$p/adsp.b03"
  echo "ok - unrecorded segment overrides hold the whole node without being removed"

  # Unchanged, the segments retire with their images and leave the manifest.
  printf 'mica-adsp.b01' >"$gb/fw/updates/$p/adsp.b01"
  output=$(run_gb --retire --no-rebuild)
  [[ ! -e $gb/fw/updates/$p ]]
  [[ ! -s $manifest ]]
  [[ $output == *"retired $gb/fw/updates/$p/adsp.b12: a segment of $p/adsp.mdt"* ]]
  echo "ok - --retire takes a split image's segments with it, and keeps them all if one changed"
)

# Identical MDT headers do not imply identical DSP segments.
(
  split="$scratch/split-duplicates"
  mkdir -p "$split/dt/remoteproc@0" "$split/fw" "$split/store/a" "$split/store/b"
  printf 'qcom/test/adsp.mdt\0' >"$split/dt/remoteproc@0/firmware-name"
  for dir in a b; do
    make_mdt "$split/store/$dir/adsp.mdt" "2:9"
    printf '%s-segment' "$dir" >"$split/store/$dir/adsp.b02"
  done
  stage_split() {
    QCOM_FW_DT_ROOT="$split/dt" QCOM_FW_FIRMWARE_ROOT="$split/fw" \
      bash "$extractor" --stage "$split/stage" -d "$split/store" >/dev/null 2>&1
  }
  stage_split
  [[ ! -e $split/stage/qcom/test/adsp.mdt ]]
  cp "$split/store/a/adsp.b02" "$split/store/b/adsp.b02"
  stage_split
  [[ $(<"$split/stage/qcom/test/adsp.b02") == a-segment ]]
  echo "ok - duplicate split headers require identical segment sets"
)

# Qualcomm metadata uses the first hash descriptor after a non-load header.
(
  meta="$scratch/mdt-metadata"
  mkdir -p "$meta/dt/remoteproc@0" "$meta/fw" "$meta/packed"
  printf 'qcom/test/adsp.mdt\0' >"$meta/dt/remoteproc@0/firmware-name"
  make_mdt "$meta/packed/adsp.mdt" '2:9'
  printf a-segment >"$meta/packed/adsp.b02"
  metadata_stage() {
    QCOM_FW_DT_ROOT="$meta/dt" QCOM_FW_FIRMWARE_ROOT="$meta/fw" \
      bash "$extractor" --stage "$meta/stage-$1" -d "$meta/$1" >/dev/null 2>&1
  }
  patch_u32() { mdt_u32 "$3" | dd of="$1" bs=1 seek="$2" conv=notrunc status=none; }
  metadata_stage packed
  [[ -f $meta/stage-packed/qcom/test/adsp.mdt ]]

  cp -R "$meta/packed" "$meta/inline"
  printf padding >>"$meta/inline/adsp.mdt"
  patch_u32 "$meta/inline/adsp.mdt" 88 148
  metadata_stage inline
  [[ -f $meta/stage-inline/qcom/test/adsp.mdt ]]
  echo 'ok - packed and inline MDT hashes do not require external hash segments'

  cp -R "$meta/packed" "$meta/external"
  truncate -s -4 "$meta/external/adsp.mdt"
  if metadata_stage external; then echo 'not ok - missing external hash accepted' >&2; exit 1; fi
  printf bad >"$meta/external/adsp.b01"
  if metadata_stage external; then echo 'not ok - truncated external hash accepted' >&2; exit 1; fi
  printf hash >"$meta/external/adsp.b01"
  metadata_stage external
  [[ -f $meta/stage-external/qcom/test/adsp.b01 ]]
  echo 'ok - external MDT hash segments require exact-size payloads'

  mkdir -p "$meta/multi-hash"
  make_mdt "$meta/multi-hash/adsp.mdt" '2:9' '3:1'
  cp "$meta/packed/adsp.b02" "$meta/multi-hash/"
  patch_u32 "$meta/multi-hash/adsp.mdt" 172 "$((0x02000000))"
  metadata_stage multi-hash
  [[ -f $meta/stage-multi-hash/qcom/test/adsp.mdt ]]
  echo 'ok - only the first MDT hash descriptor is selected, matching the kernel'

  for fault in load-header no-hash one-descriptor; do
    cp -R "$meta/packed" "$meta/$fault"
    case $fault in
      load-header) patch_u32 "$meta/$fault/adsp.mdt" 52 1 ;;
      no-hash) patch_u32 "$meta/$fault/adsp.mdt" 108 0 ;;
      one-descriptor) patch_u32 "$meta/$fault/adsp.mdt" 44 1 ;;
    esac
    if metadata_stage "$fault"; then echo "not ok - invalid metadata $fault accepted" >&2; exit 1; fi
    [[ ! -e $meta/stage-$fault/qcom/test/adsp.mdt ]]
  done
  echo 'ok - PAS-invalid MDT metadata layouts are refused before publication'
)

# The ISO copies only manifest-backed stages; retain completed work on failure.
(
  partial="$scratch/split-partial-stage"
  mkdir -p "$partial/dt/remoteproc@0" "$partial/fw" "$partial/store"
  printf 'qcom/test/adsp.mdt\0qcom/test/adsp_dtb.mdt\0' >"$partial/dt/remoteproc@0/firmware-name"
  make_mdt "$partial/store/adsp.mdt" '2:9'
  printf a-segment >"$partial/store/adsp.b02"
  make_mdt "$partial/store/adsp_dtb.mdt" '2:9'
  partial_run() {
    QCOM_FW_TEST_EUID=0 QCOM_FW_DT_ROOT="$partial/dt" QCOM_FW_FIRMWARE_ROOT="$partial/fw" QCOM_FW_ROOT="$partial/root" \
      bash "$extractor" "$@" >/dev/null 2>&1
  }
  if partial_run --stage "$partial/stage" -d "$partial/store"; then
    echo 'not ok - incomplete second image accepted' >&2; exit 1
  fi
  [[ -f $partial/stage/manifest && -f $partial/stage/qcom/test/adsp.mdt ]]
  grep -q 'qcom/test/adsp.mdt' "$partial/stage/manifest"
  grep -q 'qcom/test/adsp.b02' "$partial/stage/manifest"
  if grep -q 'qcom/test/adsp_dtb' "$partial/stage/manifest"; then exit 1; fi
  [[ ! -e $partial/stage/qcom/test/adsp_dtb.mdt ]]
  rm -rf "$partial/store"
  partial_run --install --no-rebuild -d "$partial/stage"
  [[ -f $partial/fw/updates/qcom/test/adsp.mdt && -f $partial/fw/updates/qcom/test/adsp.b02 ]]
  echo 'ok - partial stage failure retains a manifest for completed images after source loss'
)

# Installation must finish valid files/config/rebuild before reporting bad MDTs.
(
  ic="$scratch/split-partial-install"
  ic_root="$ic/root"
  mkdir -p "$ic/dt/remoteproc@0" "$ic/dt/gpu@0/zap-shader" "$ic/store"
  printf 'qcom/test/a.mbn\0qcom/test/b.mdt\0qcom/test/c.mbn\0' >"$ic/dt/remoteproc@0/firmware-name"
  printf 'qcom/test/zap.mbn\0' >"$ic/dt/gpu@0/zap-shader/firmware-name"
  printf first >"$ic/store/a.mbn"
  printf last >"$ic/store/c.mbn"
  printf shader >"$ic/store/zap.mbn"
  make_mdt "$ic/store/b.mdt" '2:9'
  # shellcheck disable=SC2329 # Exported callback in the extractor child.
  omarchy-boot-rebuild() { printf rebuilt >"$QCOM_FW_ROOT/rebuild-called"; }
  export -f omarchy-boot-rebuild
  partial_install() {
    QCOM_FW_TEST_EUID=0 QCOM_FW_DT_ROOT="$ic/dt" QCOM_FW_ROOT="$ic_root" \
      QCOM_FW_FIRMWARE_ROOT="$ic_root/usr/lib/firmware" bash "$extractor" --install -d "$ic/store" >/dev/null 2>&1
  }
  if partial_install; then echo 'not ok - incomplete install image accepted' >&2; exit 1; fi
  for file in a.mbn c.mbn zap.mbn; do
    [[ -f $ic_root/usr/lib/firmware/updates/qcom/test/$file ]]
    grep -q "qcom/test/$file" "$ic_root/var/lib/omarchy/qcom-firmware/manifest"
  done
  [[ ! -e $ic_root/usr/lib/firmware/updates/qcom/test/b.mdt && -f $ic_root/rebuild-called ]]
  grep -q 'qcom/test/zap.mbn' "$ic_root/etc/mkinitcpio.conf.d/qcom-firmware.conf"
  echo 'ok - incomplete install images do not skip valid files, initramfs config or rebuild'

  ic_root="$ic/empty-root"
  printf 'qcom/test/b.mdt\0' >"$ic/dt/remoteproc@0/firmware-name"
  rm -rf "$ic/dt/gpu@0"
  if partial_install; then echo 'not ok - all-invalid install returned success' >&2; exit 1; fi
  [[ ! -e $ic_root/rebuild-called && ! -e $ic_root/usr/lib/firmware/updates/qcom/test/b.mdt ]]
  echo 'ok - an all-invalid install fails even when no config or rebuild is needed'
)
