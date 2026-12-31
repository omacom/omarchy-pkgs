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
[[ " ${provides[*]} " == *" qcom-firmware-glymur-lenovo-83rl "* ]] || fail "provides qcom-firmware-glymur-lenovo-83rl"

srcdir="$scratch/src"
mkdir -p "$srcdir"
tar -xf "$package_dir/lenovo-ideapad-slim-5-15q8y11-firmware-${pkgver}.tar.xz" -C "$srcdir"
cp \
  "$package_dir/lenovo,ideapad-slim5x-15q8y11.list" \
  "$package_dir/lenovo-ideapad-slim-5-15q8y11-npu-hexagon-dsp.yaml" \
  "$package_dir/lenovo-ideapad-slim-5-15q8y11-npu-environment.conf" \
  "$srcdir/"

pkgdir="$scratch/pkg"
(cd "$srcdir" && package)

fw="$pkgdir/usr/lib/firmware"
for f in qcadsp8480.mbn adsp_dtbs.elf adspr.jsn adsps.jsn adspua.jsn qccdsp8480.mbn cdsp_dtbs.elf qcvss8480-rel0048.mbn; do
  [[ -s "$fw/qcom/glymur/LENOVO/83RL/$f.xz" ]] || fail "installs $f.xz where the device tree asks for $f"
done
[[ -z $(find "$fw" -type f ! -name '*.xz') ]] || fail "installs no uncompressed firmware path linux-firmware could also ship"

cdsp="$pkgdir/usr/share/qcom/glymur/LENOVO/83RL/dsp/cdsp"
for f in fastrpc_shell_unsigned_3 fastrpc_shell_3 'libc++.so.1' 'libc++abi.so.1'; do
  [[ -s "$cdsp/$f" ]] || fail "installs $f where libcdsprpc looks for the CDSP shell"
done

yaml="$pkgdir/usr/share/qcom/conf.d/hexagon-dsp-binaries-83rl.yaml"
[[ -f $yaml ]] || fail "installs the conf.d YAML that maps the model to the shell"
grep -qx '  "Lenovo IdeaPad Slim 5x 15 Gen 11 (15Q8Y11)":' "$yaml" || fail "maps the 83RL model name to a DSP library path"
grep -qx '    CDSP_ARCH: v81' "$yaml" || fail "declares Hexagon v81 for the CDSP"

envconf="$pkgdir/usr/lib/environment.d/60-hexagon-npu-ideapad-slim-5-15q8y11.conf"
[[ -f $envconf ]] || fail "installs the environment.d entry the CDSP firmware needs to drain dspqueues"
grep -qx 'DSPQUEUE_QUEUE_MONITOR=2' "$envconf" || fail "sets DSPQUEUE_QUEUE_MONITOR=2 for dspqueue clients"

list="$pkgdir/usr/share/qcom-firmware-extract/provided.d/lenovo,ideapad-slim5x-15q8y11.list"
[[ -f $list ]] || fail "tells qcom-firmware-extract which firmware UEFI boots before Linux"
for f in soccp.mbn soccp_dtb.mbn; do
  grep -qx "qcom/glymur/LENOVO/83RL/$f" "$list" || fail "lists $f as provided"
done
for f in qcadsp8480.mbn adsp_dtbs.elf qccdsp8480.mbn cdsp_dtbs.elf qcvss8480-rel0048.mbn; do
  ! grep -qx "qcom/glymur/LENOVO/83RL/$f" "$list" || fail "leaves $f out of provided.d so --retire cleans up Windows updates"
done

echo "ok - lenovo-ideapad-slim-5-15q8y11-firmware"
