#!/bin/bash
set -euo pipefail

PKG_DIR=$(realpath "${BASH_SOURCE[0]%/*}")
# package() changes directory, so the fixture paths must be absolute.
work=$(realpath "$(mktemp -d)")
trap 'rm -rf "$work"' EXIT

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# Write a minimal 64-byte ELF64 little-endian header with a given e_machine.
write_elf() {
  local path="$1" machine_lo="$2"
  # 16-byte e_ident + e_type=2 (ET_EXEC) + e_machine (2 bytes LE) + 44 zero bytes = 64 bytes
  printf '\x7fELF\x02\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x00%b\x00' "$machine_lo" > "$path"
  printf '\x00%.0s' {1..44} >> "$path"
}

run_package() {
  local case_dir="$1" target_arch="$2" elf_machine="$3" elf_mode="$4" xdg_mode="${5:-caller}"
  local src="$case_dir/src" pkg="$case_dir/pkg"
  # build() stages its output under $srcdir/build-home.
  local cfg="$src/build-home/.config" data="$src/build-home/.local/share"

  mkdir -p "$src" "$pkg" "$cfg/nvim/lua/plugins" \
    "$data/nvim/site" "$data/nvim/mason/bin" "$data/nvim/mason/packages/shfmt"
  printf '#!/bin/bash\n' > "$src/omarchy-nvim-setup"
  printf 'return {}\n' > "$cfg/nvim/init.lua"
  chmod 644 "$cfg/nvim/init.lua"
  printf '{"name":"shfmt"}\n' > "$data/nvim/mason/packages/shfmt/mason-receipt.json"
  chmod 644 "$data/nvim/mason/packages/shfmt/mason-receipt.json"
  write_elf "$data/nvim/mason/packages/shfmt/shfmt" "$elf_machine"
  chmod "$elf_mode" "$data/nvim/mason/packages/shfmt/shfmt"
  ln -s ../packages/shfmt/shfmt "$data/nvim/mason/bin/shfmt"

  (
    export CARCH="$target_arch" srcdir="$src" pkgdir="$pkg"
    # makepkg --repackage skips build(), so package() sees the caller's XDG
    # paths, or none, instead of the ones build() exports.
    export XDG_CONFIG_HOME="$caller/config" XDG_DATA_HOME="$caller/data"
    if [[ $xdg_mode == unset ]]; then
      unset XDG_CONFIG_HOME XDG_DATA_HOME
    fi
    # shellcheck disable=SC1091  # PKGBUILD is sourced dynamically from $PKG_DIR
    source "$PKG_DIR/PKGBUILD"
    package
  )
}

# A caller's own Neovim trees, which package() must never copy.
caller="$work/caller"
mkdir -p "$caller/config/nvim/lua/plugins" "$caller/data/nvim/site"
printf 'caller config\n' > "$caller/config/nvim/caller-marker"
printf 'caller data\n' > "$caller/data/nvim/caller-marker"

arch=()
# shellcheck disable=SC1091  # PKGBUILD is sourced dynamically from $PKG_DIR
source "$PKG_DIR/PKGBUILD"

# Recipe must build per-architecture packages (not arch=('any')) because Mason
# installs native ELF binaries under /etc/skel/.local/share/nvim/mason/.
for required in x86_64 aarch64; do
  printf '%s\n' "${arch[@]}" | grep -qxF "$required" || fail "omarchy-nvim arch=() missing $required"
done
if printf '%s\n' "${arch[@]}" | grep -qxF 'any'; then
  fail "omarchy-nvim must not be arch=('any') while shipping Mason ELFs"
fi

# 1. package() on x86_64 preserves +x on shfmt while keeping config/receipt 644.
run_package "$work/x86_ok" x86_64 '\x3e' 755
[[ ! -e "$work/x86_ok/pkg/etc/skel/.config/nvim/caller-marker" ]] || fail "package() copied the caller's XDG config tree"
[[ ! -e "$work/x86_ok/pkg/etc/skel/.local/share/nvim/caller-marker" ]] || fail "package() copied the caller's XDG data tree"
[[ -f "$work/x86_ok/pkg/etc/skel/.config/nvim/init.lua" ]] || fail "staged init.lua missing from package"
[[ -x "$work/x86_ok/pkg/etc/skel/.local/share/nvim/mason/bin/shfmt" ]] || fail "x86_64 shfmt lost execute bit"
[[ ! -x "$work/x86_ok/pkg/etc/skel/.local/share/nvim/mason/packages/shfmt/mason-receipt.json" ]] || fail "receipt became executable"
[[ ! -x "$work/x86_ok/pkg/etc/skel/.config/nvim/init.lua" ]] || fail "init.lua became executable"

# 2. package() on aarch64 accepts native AArch64 ELFs and keeps them executable.
run_package "$work/arm_ok" aarch64 '\xb7' 755
[[ -x "$work/arm_ok/pkg/etc/skel/.local/share/nvim/mason/bin/shfmt" ]] || fail "aarch64 shfmt lost execute bit"

# 3. package() rejects a wrong-architecture ELF (x86_64 binary in aarch64 build).
if run_package "$work/arm_wrong" aarch64 '\x3e' 755 2>/dev/null; then
  fail "expected package() to reject x86_64 ELF under CARCH=aarch64"
fi

# 4. package() rejects a non-executable Mason binary (mode 644, regression #2068).
if run_package "$work/mode644" x86_64 '\x3e' 644 2>/dev/null; then
  fail "expected package() to reject mode-644 Mason binary"
fi

# 5. package() reads the staged build tree when no XDG paths are set.
run_package "$work/unset_xdg" x86_64 '\x3e' 755 unset
[[ -f "$work/unset_xdg/pkg/etc/skel/.config/nvim/init.lua" ]] || fail "staged init.lua missing with XDG paths unset"
[[ -x "$work/unset_xdg/pkg/etc/skel/.local/share/nvim/mason/bin/shfmt" ]] || fail "staged shfmt missing with XDG paths unset"

echo "PASS: omarchy-nvim package() reads the staged build tree, preserves Mason +x and enforces per-arch ELFs"
