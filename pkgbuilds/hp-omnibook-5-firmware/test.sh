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
[[ " ${provides[*]} " == *" qcom-firmware-x1p42100-hp-omnibook-5 "* ]] ||
  fail "provides qcom-firmware-x1p42100-hp-omnibook-5"

srcdir="$scratch/src"
osp="$srcdir/hp-sp173598/src/OSPart"
fw_files=(
  qcsubsys_ext_adsp8380_DUA_Efuse_WHQL/adsp_dtbs.elf
  qcsubsys_ext_adsp8380_DUA_Efuse_WHQL/adspr.jsn
  qcsubsys_ext_adsp8380_DUA_Efuse_WHQL/adsps.jsn
  qcsubsys_ext_adsp8380_DUA_Efuse_WHQL/adspua.jsn
  qcsubsys_ext_adsp8380_DUA_Efuse_WHQL/battmgr.jsn
  qcnspmcdm_ext_cdsp8380/cdsp_dtbs.elf
  qcnspmcdm_ext_cdsp8380/cdspr.jsn
  qcsubsys_ext_adsp8380_DUA_Efuse_WHQL/qcadsp8380.mbn
  qcnspmcdm_ext_cdsp8380/qccdsp8380.mbn
  qcdx8380/qcdxkmsucpurwa.mbn
  qcdx8380/qcvss8380_pa.mbn
)
dsp_files=(
  qcnspmcdm_ext_cdsp8380/CDSP/fastrpc_shell_3
  qcnspmcdm_ext_cdsp8380/CDSP/fastrpc_shell_unsigned_3
  qcnspmcdm_ext_cdsp8380/CDSP/libc++.so.1
  qcnspmcdm_ext_cdsp8380/CDSP/libc++abi.so.1
)
for f in "${fw_files[@]}" "${dsp_files[@]}"; do
  mkdir -p "$osp/$(dirname "$f")"
  echo "$f" >"$osp/$f"
done
cp \
  "$package_dir/hp-omnibook-5-npu-hexagon-dsp.yaml" \
  "$package_dir/hp-omnibook-5-npu-environment.conf" \
  "$srcdir/"

sha256sum() { cat >>"$scratch/sums"; }

pkgdir="$scratch/pkg"
(cd "$srcdir" && package)

fw="$pkgdir/usr/lib/firmware"
dir=qcom/x1p42100/hp/omnibook-5
for f in "${fw_files[@]}"; do
  [[ $(xz -dc "$fw/$dir/${f##*/}.xz") == "$f" ]] ||
    fail "installs ${f##*/}.xz unmodified where the device tree asks for ${f##*/}"
  grep -qE "^[0-9a-f]{64}  $dir/${f##*/}\$" "$scratch/sums" ||
    fail "checks ${f##*/} against its sha256"
done
[[ -z $(find "$fw" -type f ! -name '*.xz') ]] ||
  fail "installs no uncompressed firmware path linux-firmware could also ship"

cdsp="$pkgdir/usr/share/qcom/x1p42100/hp/omnibook-5/dsp/cdsp"
for f in "${dsp_files[@]}"; do
  [[ $(cat "$cdsp/${f##*/}") == "$f" ]] ||
    fail "installs ${f##*/} where libcdsprpc looks for the CDSP shell"
  awk -v target="${f##*/}" '$1 ~ /^[0-9a-f]{64}$/ && $2 == target { found = 1 } END { exit !found }' "$scratch/sums" ||
    fail "checks ${f##*/} against its sha256"
done

yaml="$pkgdir/usr/share/qcom/conf.d/hexagon-dsp-binaries-hp-omnibook-5.yaml"
[[ -f $yaml ]] || fail "installs the conf.d YAML that maps the model to the shell"
grep -qx '  "HP OmniBook 5":' "$yaml" || fail "maps HP OmniBook 5 to a DSP library path"
grep -qx '    DSP_LIBRARY_PATH: x1p42100/hp/omnibook-5/dsp' "$yaml" || fail "points libcdsprpc at the OmniBook 5 DSP path"
grep -qx '    CDSP_ARCH: v73' "$yaml" || fail "declares Hexagon v73 for the CDSP"

envconf="$pkgdir/usr/lib/environment.d/60-hexagon-npu-hp-omnibook-5.conf"
[[ -f $envconf ]] || fail "installs the environment.d entry the CDSP firmware needs to drain dspqueues"
grep -qx 'DSPQUEUE_QUEUE_MONITOR=2' "$envconf" || fail "sets DSPQUEUE_QUEUE_MONITOR=2 for dspqueue clients"

[[ $(find "$pkgdir" -type f | wc -l) -eq $((${#fw_files[@]} + ${#dsp_files[@]} + 2)) ]] ||
  fail "installs nothing else"

echo "ok - hp-omnibook-5-firmware"
