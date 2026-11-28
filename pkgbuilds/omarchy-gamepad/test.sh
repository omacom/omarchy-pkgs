#!/bin/bash
set -euo pipefail

pkg_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT

# Build and run unit tests out-of-tree so /workspace can stay read-only in CI.
# Also verify -DNDEBUG does not drop test checks or trip unused warnings.
g++ -std=c++20 -O2 -DNDEBUG -Wall -Wextra -Werror -Wpedantic \
  -DOMARCHY_GAMEPADD_TESTING \
  -I"$pkg_dir" \
  -o "$tmpdir/test_gamepadd" \
  "$pkg_dir/test_gamepadd.cpp" "$pkg_dir/omarchy-gamepadd.cpp"
"$tmpdir/test_gamepadd"

# Build the production binary too so daemon-only code paths stay warning-clean.
g++ -std=c++20 -O2 -Wall -Wextra -Werror -Wpedantic \
  -I"$pkg_dir" \
  -o "$tmpdir/omarchy-gamepadd" \
  "$pkg_dir/omarchy-gamepadd.cpp"

# Verify CLI validation rejects unknown flags and bad grace-seconds values.
if "$tmpdir/omarchy-gamepadd" --bogus >/dev/null 2>&1; then
  echo "FAIL: --bogus should exit non-zero" >&2
  exit 1
fi
if "$tmpdir/omarchy-gamepadd" --grace-seconds 0 >/dev/null 2>&1; then
  echo "FAIL: --grace-seconds 0 should exit non-zero" >&2
  exit 1
fi

echo "ok - omarchy-gamepad"
