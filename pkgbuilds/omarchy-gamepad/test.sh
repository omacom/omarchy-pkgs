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

# Verify CLI validation exits with exact status 2 (bounded against hangs).
for bad_args in "--bogus" "--grace-seconds 0" "--state-file"; do
  set +e
  # shellcheck disable=SC2086
  timeout 5 "$tmpdir/omarchy-gamepadd" $bad_args >/dev/null 2>&1
  rc=$?
  set -e
  if (( rc != 2 )); then
    echo "FAIL: '$bad_args' exited $rc (expected 2)" >&2
    exit 1
  fi
done

echo "ok - omarchy-gamepad"
