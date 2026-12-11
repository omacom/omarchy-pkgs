#!/bin/bash
# The remote clipboard provider, in headless Neovim and through tmux.
set -euo pipefail
package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
NVIM_LOG_FILE=$(mktemp)
export NVIM_LOG_FILE TEST_PROVIDER="$package_dir/remote_clipboard.lua"
trap 'rm -f "$NVIM_LOG_FILE"' EXIT
nvim --clean -n --headless -i NONE -l "$package_dir/tests/remote-clipboard.lua"
python3 "$package_dir/tests/clipboard-tmux.py"
