#!/bin/bash
set -euo pipefail

pkg_dir="$(cd "$(dirname "$0")" && pwd)"
build_dir="$(mktemp -d)"
trap 'rm -rf "$build_dir"' EXIT

cmake -S "$pkg_dir" -B "$build_dir" -DCMAKE_BUILD_TYPE=Debug
cmake --build "$build_dir"
ctest --test-dir "$build_dir" --output-on-failure --no-tests=error
python3 -m unittest discover -s "$pkg_dir/tests" -p "test_*.py" -v
