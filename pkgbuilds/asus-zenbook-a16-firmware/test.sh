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
[[ " ${arch[*]} " == " aarch64 " ]] || fail "the package is aarch64-only"
# board.bin is ath12k's fallback for every QCC2072, so no other laptop may get it.
[[ -z ${groups[*]:-} ]] || fail "the package is in no group, so only the UX3607OA installs it"

# Stand in for the unpacked board support package.
srcdir="$scratch/src"
bsp="$srcdir/bsp/QualcommBSP"
mkdir -p "$bsp/Subsystem/qcsubsys_ext_adsp8480" "$bsp/NPU/qcnspmcdm8480" "$bsp/NPU/qcnspmcdm8480/CDSP" "$bsp/WIFI_BT/qcwlancol8480" "$bsp/GFX/qcdx8480" "$bsp/USB"
for f in Subsystem/qcsubsys_ext_adsp8480/qcadsp8480.mbn Subsystem/qcsubsys_ext_adsp8480/adsp_dtbs.elf \
  NPU/qcnspmcdm8480/qccdsp8480.mbn NPU/qcnspmcdm8480/cdsp_dtbs.elf \
  NPU/qcnspmcdm8480/CDSP/fastrpc_shell_unsigned_3 NPU/qcnspmcdm8480/CDSP/fastrpc_shell_3 \
  NPU/qcnspmcdm8480/CDSP/libc++.so.1 NPU/qcnspmcdm8480/CDSP/libc++abi.so.1 \
  GFX/qcdx8480/qcvss8480.mbn \
  USB/usb4-router-legacy.bin USB/usb4-router-v2.bin \
  WIFI_BT/qcwlancol8480/bdwlan_qcc2072_1p0_ncm820A.elf; do
  echo "$f" > "$bsp/$f"
done
cp "$package_dir/asus,zenbook-a16-ux3607oa.list" "$package_dir/asus-zenbook-a16-npu-hexagon-dsp.yaml" \
  "$package_dir/asus-zenbook-a16-npu-environment.conf" "$package_dir/60-asus-zenbook-a16-usb4.conf" "$srcdir/"

pkgdir="$scratch/pkg"
(cd "$srcdir" && package)

fw="$pkgdir/usr/lib/firmware"
# The names glymur-asus-zenbook-a16-ux3607oa.dts gives the ADSP and CDSP, compressed with xz so a
# copy linux-firmware ships under the same name is the one the kernel loads.
for f in qcadsp8480.mbn adsp_dtbs.elf qccdsp8480.mbn cdsp_dtbs.elf qcvss8480.mbn \
  usb4-router-legacy.bin usb4-router-v2.bin; do
  [[ $(xz -dc "$fw/qcom/glymur/ASUSTeK/UX3607OA/$f.xz") == */$f ]] || fail "installs $f.xz where the device tree asks for $f"
done
[[ $(xz -dc "$fw/ath12k/QCC2072/hw1.0/board.bin.xz") == WIFI_BT/qcwlancol8480/bdwlan_qcc2072_1p0_ncm820A.elf ]] ||
  fail "installs the NCM820A board data as ath12k's board.bin"
[[ -z $(find "$fw" -type f ! -name '*.xz') ]] || fail "installs no firmware path linux-firmware could also ship"

cdsp="$pkgdir/usr/share/qcom/glymur/ASUSTeK/UX3607OA/dsp/cdsp"
for f in fastrpc_shell_unsigned_3 fastrpc_shell_3 'libc++.so.1' 'libc++abi.so.1'; do
  [[ $(cat "$cdsp/$f") == *"NPU/qcnspmcdm8480/CDSP/$f"* ]] || fail "installs $f where libcdsprpc looks for the CDSP shell"
done
yaml="$pkgdir/usr/share/qcom/conf.d/hexagon-dsp-binaries-ux3607oa.yaml"
[[ -f $yaml ]] || fail "installs the conf.d YAML that maps the model to the shell"
grep -qx '  "ASUS Zenbook A16 (UX3607OA)":' "$yaml" || fail "maps the UX3607OA model name to a DSP library path"
grep -qx '    CDSP_ARCH: v81' "$yaml" || fail "declares Hexagon v81 for the CDSP"
envconf="$pkgdir/usr/lib/environment.d/60-hexagon-npu-zenbook-a16.conf"
[[ -f $envconf ]] || fail "installs the environment.d entry the CDSP firmware needs to drain dspqueues"
grep -qx 'DSPQUEUE_QUEUE_MONITOR=2' "$envconf" || fail "sets DSPQUEUE_QUEUE_MONITOR=2 for dspqueue clients"

list="$pkgdir/usr/share/qcom-firmware-extract/provided.d/asus,zenbook-a16-ux3607oa.list"
[[ -f $list ]] || fail "tells qcom-firmware-extract which firmware the board does not need from Windows"
for f in qcadsp8480.mbn adsp_dtbs.elf qccdsp8480.mbn cdsp_dtbs.elf qcvss8480.mbn soccp.mbn soccp_dtb.mbn \
  usb4-router-legacy.bin usb4-router-v2.bin; do
  grep -qx "qcom/glymur/ASUSTeK/UX3607OA/$f" "$list" || fail "lists $f as provided"
done

# The display waits for the USB4 router driver, so both have to be in the initramfs.
(
  OMARCHY_ZENBOOK_A16_FIRMWARE_ROOT="$fw"
  KERNELVERSION=7.3-test
  modinfo() {
    [[ $* == "-k 7.3-test -F filename thunderbolt_qcom" ]] || return 1
    echo /usr/lib/modules/7.3-test/thunderbolt_qcom.ko
  }
  MODULES=(existing) FILES=(existing)
  source "$pkgdir/etc/mkinitcpio.conf.d/60-asus-zenbook-a16-usb4.conf"
  usb4="qcom/glymur/ASUSTeK/UX3607OA/usb4-router"
  [[ ${MODULES[*]} == "existing thunderbolt_qcom" ]] || fail "adds the USB4 router driver to the initramfs"
  [[ ${FILES[*]} == "existing $fw/$usb4-legacy.bin.xz $fw/$usb4-v2.bin.xz" ]] || fail "adds the packaged router firmware"
  mkdir -p "$fw/updates/${usb4%/*}"
  touch "$fw/updates/$usb4-v2.bin"
  modinfo() { echo "(builtin)"; }
  MODULES=(existing) FILES=()
  source "$pkgdir/etc/mkinitcpio.conf.d/60-asus-zenbook-a16-usb4.conf"
  [[ ${MODULES[*]} == existing ]] || fail "omits built-in drivers from modules-load.d"
  [[ ${FILES[*]} == "$fw/$usb4-legacy.bin.xz $fw/updates/$usb4-v2.bin" ]] || fail "prefers firmware in updates/ like the kernel"
)

echo "ok - asus-zenbook-a16-firmware"
