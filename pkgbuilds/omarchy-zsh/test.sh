#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

# shellcheck disable=SC1091
source "$package_dir/PKGBUILD"

srcdir="$scratch/src"
pkgdir="$scratch/pkg"
# shellcheck disable=SC2154
repo="$srcdir/${pkgname}-${pkgver}"
# shellcheck disable=SC2154
omadots="$srcdir/omadots-${_omadots_commit}"

mkdir -p "$repo/shell/completions" "$repo/templates" "$repo/bin" "$omadots/config/shell"
printf '# zoptions\n' >"$repo/shell/zoptions"
printf '#compdef omarchy\n' >"$repo/shell/completions/_omarchy"
printf '# zshrc\n' >"$repo/templates/zshrc"
printf 'MIT\n' >"$repo/LICENSE"
printf '# omarchy-zsh\n' >"$repo/README.md"
printf '#!/bin/sh\n' >"$repo/bin/omarchy-setup-zsh"
cat >"$omadots/config/shell/inits" <<'EOF'
if command -v try &> /dev/null; then
  eval "$(try init ~/Work/tries)"
fi
EOF

(cd "$srcdir" && package)

packaged_inits="$pkgdir/usr/share/${pkgname}/shell/inits"
grep -Fqx '  eval "$(command try init ~/Work/tries)"' "$packaged_inits" ||
  fail "packaged shell/inits does not call command try init"

mkdir -p "$scratch/bin" "$scratch/home"
cat >"$scratch/bin/try" <<'EOF'
#!/bin/sh
printf '%s\n' "$*" >>"$TRY_LOG"
if [ "${1:-}" = "init" ]; then
  printf 'try() { "%s" exec --path "%s" "$@"; }\n' "$MOCK_TRY_BIN" "${2:-$HOME/src/tries}"
fi
EOF
chmod 0755 "$scratch/bin/try"

bash_bin=$(type -P bash) || fail "bash not found in PATH"
zsh_bin=$(type -P zsh) || fail "zsh not found in PATH"
expected_log=$(printf 'init %s/Work/tries\ninit %s/Work/tries' "$scratch/home" "$scratch/home")

check_reload() {
  local shell_name="$1"
  local shell_bin="$2"
  local log_file="$scratch/try-${shell_name}.log"
  : >"$log_file"

  if [[ $shell_name == "zsh" ]]; then
    env -i HOME="$scratch/home" ZDOTDIR="$scratch/home" PATH="$scratch/bin:/usr/bin:/bin" \
      TRY_LOG="$log_file" MOCK_TRY_BIN="$scratch/bin/try" \
      "$shell_bin" -f -c 'source "$1" && source "$1"' _ "$packaged_inits"
  else
    env -i HOME="$scratch/home" PATH="$scratch/bin:/usr/bin:/bin" \
      TRY_LOG="$log_file" MOCK_TRY_BIN="$scratch/bin/try" \
      "$shell_bin" --noprofile --norc -c 'source "$1" && source "$1"' _ "$packaged_inits"
  fi

  cmp -s "$log_file" <(printf '%s\n' "$expected_log") || fail "$shell_name expected two init calls"
}

check_reload bash "$bash_bin"
check_reload zsh "$zsh_bin"

echo "ok - omarchy-zsh"
