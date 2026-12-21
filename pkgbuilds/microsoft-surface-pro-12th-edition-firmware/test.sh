#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
# shellcheck source=/dev/null
source "$package_dir/PKGBUILD"

srcdir="$scratch/src"
pkgdir="$scratch/pkg"
cdsp="$srcdir/microsoft-surfacepro12withsnapdragon/SurfaceUpdate/qcnspmcdm8480/CDSP"
mkdir -p "$cdsp"
files=(fastrpc_shell_3 fastrpc_shell_unsigned_3 libc++.so.1 libc++abi.so.1)
for file in "${files[@]}"; do
  echo "$file" > "$cdsp/$file"
done
cp "$package_dir/microsoft-surface-pro-12th-edition-npu.yaml" "$srcdir/"
_install_cdsp_runtime

base="$pkgdir/usr/share/qcom"
config="$base/conf.d/hexagon-dsp-binaries-microsoft-surface-pro-12th-edition.yaml"
path="glymur/microsoft/surface-pro-12th-edition/dsp"
for suffix in "" ", LCD"; do
  model="Microsoft Surface Pro 12th Edition (13in, Snapdragon X2$suffix)"
  grep -FxA2 "  \"$model\":" "$config" | grep -Fxq "    DSP_LIBRARY_PATH: $path"
  grep -FxA2 "  \"$model\":" "$config" | grep -Fxq '    CDSP_ARCH: v81'
done
for file in "${files[@]}"; do
  cmp "$cdsp/$file" "$base/$path/cdsp/$file"
done
echo "ok - Surface Pro 12th Edition CDSP runtime"
