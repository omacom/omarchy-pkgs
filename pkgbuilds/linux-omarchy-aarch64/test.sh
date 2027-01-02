#!/bin/bash
set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if (( $# == 0 )); then
  bash -n "$package_dir/PKGBUILD"
  python -c 'import ast, pathlib, sys; ast.parse(pathlib.Path(sys.argv[1]).read_text())' "$package_dir/test_asus_rsoc.py"
else
  python "$package_dir/test_asus_rsoc.py" "$1"
fi
