#!/bin/bash
# Run the omarchy-settings and omarchy-settings-dev recipes' package() against
# synthetic source trees: an older source keeps today's per-architecture
# package, and a source that selects its platform profile at runtime ships the
# same files, backup and optdepends on aarch64 as on x86_64.
set -euo pipefail
export LC_ALL=C

BUILD_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  printf 'FAIL: %s\n' "$@" >&2
  exit 1
}

files=(
  applications/example.desktop
  bin/omarchy-debug
  bin/omarchy-debug-idle
  bin/omarchy-hw-platform
  bin/omarchy-security-functions
  bin/omarchy-sudo-passwordless
  bin/omarchy-upload-log
  config/autostart/limine-snapper-notify.desktop
  config/hypr/hyprland.lua
  default/applications/mimeapps.list
  default/bashrc
  default/environment.d/10-omarchy-fcitx.conf
  default/fontconfig/conf.avail/50-omarchy.conf
  default/fonts/omarchy/omarchy.ttf
  default/libalpm/hooks/05-omarchy-passwordless-revoke.hook
  default/hypr/toggles/flags.lua
  default/libalpm/hooks/00-omarchy-platform-guard.hook
  default/libalpm/scripts/omarchy-platform-guard
  default/limine/default.conf
  default/limine/limine.conf
  default/nautilus-python/extensions/localsend.py
  default/nautilus-python/extensions/transcode.py
  default/plymouth/omarchy.plymouth
  default/sddm/hyprland.lua
  default/sddm/omarchy/Main.qml
  default/snapper/root
  default/systemd/system-sleep/omarchy-sleep-stats
  default/systemd/system-sleep/unmount-fuse
  default/systemd/system/plocate-updatedb.service.d/10-omarchy.conf
  default/systemd/user/app.slice.d/10-oomd.conf
  default/systemd/user/bt-agent.service
  default/systemd/user/omarchy-crash-watch.service
  default/systemd/user/omarchy-fcitx5.service
  default/systemd/user/omarchy-migrate-notify.service
  default/systemd/user/omarchy-recover-internal-monitor.service
  default/systemd/user/omarchy-sleep-lock.service
  default/systemd/user/omarchy-tailscale-bridge@.service
  default/systemd/user/omarchy-tailscale-bridge-receive@.service
  default/systemd/user/omarchy-tailscale-receive.service
  default/systemd/zram-generator.conf.d/90-omarchy.conf
  default/tensaku/state.toml
  default/uwsm/env.d/10-omarchy
  default/wayland-sessions/omarchy.desktop
  default/xdg-terminal-exec/hyprland-xdg-terminals.list
  etc/cups/cups-browsed.conf
  etc/cups/cups-files.conf
  etc/fastfetch/config.jsonc
  etc/limine-entry-tool.d/omarchy-defaults.conf
  etc/limine-entry-tool.d/omarchy-uki.conf
  etc/mkinitcpio.conf.d/omarchy_hooks.conf
  etc/mkinitcpio.conf.d/thunderbolt_module.conf
  etc/modprobe.d/omarchy-usb-autosuspend.conf
  etc/nsswitch.conf
  etc/plymouth/plymouthd.conf
  etc/security/faillock.conf
  etc/sysctl.d/99-omarchy-sysctl.conf
  etc/systemd/oomd.conf.d/10-omarchy.conf
  etc/systemd/zram-generator.conf
  etc/tmpfiles.d/omarchy-zswap.conf
  icon.png
  icon.txt
  logo.svg
  logo.txt
)
# Left out of an older source's aarch64 package, and nothing else is. Its boot
# drop-ins ship on both (omacom/omarchy-pkgs#380).
legacy_aarch64_absent=(
  etc/mkinitcpio.conf.d/thunderbolt_module.conf
  etc/modprobe.d/omarchy-usb-autosuspend.conf
  etc/systemd/oomd.conf.d/10-omarchy.conf
  etc/systemd/zram-generator.conf
  etc/tmpfiles.d/omarchy-zswap.conf
  usr/lib/systemd/user/app.slice.d/10-oomd.conf
  usr/lib/systemd/zram-generator.conf.d/90-omarchy.conf
)
x86_backup=(
  etc/mkinitcpio.conf.d/thunderbolt_module.conf
  etc/modprobe.d/omarchy-usb-autosuspend.conf
  etc/systemd/oomd.conf.d/10-omarchy.conf
  etc/systemd/zram-generator.conf
)
keyboard_unit=default/systemd/user/omarchy-brightness-keyboard-auto.service
nvpcr_dropins=(
  default/systemd/system/systemd-tpm2-setup-early.service.d/10-omarchy-nvpcr.conf
  default/systemd/system/systemd-pcrproduct.service.d/10-omarchy-nvpcr.conf
  default/systemd/system/systemd-pcrlogin@.service.d/10-omarchy-nvpcr.conf
)
camera_dropin=default/systemd/user/wireplumber.service.d/10-omarchy-camera-access.conf
soundwire_dropin=default/systemd/user/wireplumber.service.d/20-omarchy-soundwire.conf
platform_guard=(
  usr/share/libalpm/hooks/00-omarchy-platform-guard.hook
  usr/share/libalpm/scripts/omarchy-hw-platform
  usr/share/libalpm/scripts/omarchy-platform-guard
)

# $1: source tree. Extra arguments are files to add to it.
make_source() {
  local tree=$1 path
  shift
  for path in "${files[@]}" "$@"; do
    mkdir -p "$(dirname "$tree/$path")"
    printf 'fixture for %s\n' "$path" >"$tree/$path"
  done
}

# Runs package() as makepkg would for one architecture (arch-specific arrays
# merged first) and records the package tree and its metadata. $1: recipe,
# $2: source tree, $3: CARCH, $4: output name, $5: "checkout" to build through
# OMARCHY_SRC, "pinned" for the git source.
package_as() {
  local recipe=$1 tree=$2 carch=$3 name=$4 mode=$5
  (
    unset OMARCHY_SRC
    [[ $mode == "pinned" ]] || export OMARCHY_SRC=$tree
    export CARCH=$carch srcdir=$scratch/$name-src pkgdir=$scratch/$name
    mkdir -p "$srcdir" "$pkgdir"
    ln -sfn "$tree" "$srcdir/omarchy"
    backup=()
    # shellcheck disable=SC1090 # Exercise the recipe's own package function.
    source "$BUILD_ROOT/pkgbuilds/$recipe/PKGBUILD"
    eval "optdepends+=(\"\${optdepends_${carch}[@]}\")"
    package
    printf '%s\n' "${backup[@]}" | sort >"$scratch/$name.backup"
    # shellcheck disable=SC2154 # Set by the recipe.
    printf '%s\n' "${optdepends[@]}" >"$scratch/$name.optdepends"
    (cd "$pkgdir" && find . \( -type f -o -type l \) | sed 's|^\./||' | sort) >"$scratch/$name.files"
  )
}

in_list() {
  grep -Fxq -- "$1" "$2"
}

fixtures=$BUILD_ROOT/tests/fixtures/settings-boot
make_source "$scratch/legacy"
cp "$fixtures/omarchy_hooks-v4.0.4.conf" "$scratch/legacy/etc/mkinitcpio.conf.d/omarchy_hooks.conf"
make_source "$scratch/profile" default/settings-runtime-profile "$keyboard_unit" "${nvpcr_dropins[@]}" "$camera_dropin" "$soundwire_dropin"
cp "$fixtures"/omarchy-13362/*.conf "$scratch/profile/etc/mkinitcpio.conf.d/"

for recipe in omarchy-settings omarchy-settings-dev; do
  rm -rf "${scratch:?}"/legacy-* "${scratch:?}"/profile-*
  # An older source keeps the per-architecture package it has always had.
  package_as "$recipe" "$scratch/legacy" x86_64 legacy-x86_64 pinned
  package_as "$recipe" "$scratch/legacy" aarch64 legacy-aarch64 pinned
  for path in "${legacy_aarch64_absent[@]}"; do
    in_list "$path" "$scratch/legacy-x86_64.files" || fail "older source ships $path on x86_64"
    ! in_list "$path" "$scratch/legacy-aarch64.files" || fail "older source leaves $path out on aarch64"
  done
  missing=$(comm -23 "$scratch/legacy-x86_64.files" "$scratch/legacy-aarch64.files")
  [[ $missing == "$(printf '%s\n' "${legacy_aarch64_absent[@]}" | sort)" ]] ||
    fail "older source's aarch64 package differs from x86_64 only by the boot and memory drop-ins" "$missing"
  grep -Fxq 'if [[ " ${HOOKS[*]:-} " != *" asahi "* ]]; then' "$scratch/legacy-aarch64/etc/mkinitcpio.conf.d/omarchy_hooks.conf" ||
    fail "older source's aarch64 HOOKS line applies only without asahi"
  cmp -s "$scratch/legacy/etc/mkinitcpio.conf.d/omarchy_hooks.conf" "$scratch/legacy-x86_64/etc/mkinitcpio.conf.d/omarchy_hooks.conf" ||
    fail 'x86_64 ships the source HOOKS line as it is'
  cmp -s "$scratch/legacy/etc/sysctl.d/99-omarchy-sysctl.conf" "$scratch/legacy-x86_64/etc/sysctl.d/99-omarchy-sysctl.conf" ||
    fail 'x86_64 ships the source sysctl file'
  [[ $(grep -v '^#' "$scratch/legacy-aarch64/etc/sysctl.d/99-omarchy-sysctl.conf") == net.ipv4.tcp_mtu_probing=1 ]] ||
    fail 'older source keeps only the network tuning on aarch64'
  for path in "${x86_backup[@]}"; do
    in_list "$path" "$scratch/legacy-x86_64.backup" || fail "x86_64 backs up $path"
    ! in_list "$path" "$scratch/legacy-aarch64.backup" || fail "older source's aarch64 backup leaves out $path"
  done
  for path in etc/mkinitcpio.conf.d/omarchy_hooks.conf etc/limine-entry-tool.d/omarchy-defaults.conf; do
    in_list "$path" "$scratch/legacy-aarch64.backup" || fail "older source's aarch64 package backs up $path"
  done
  grep -q '^limine:' "$scratch/legacy-x86_64.optdepends" || fail 'x86_64 suggests the boot stack its drop-ins are for'
  ! grep -q '^limine:' "$scratch/legacy-aarch64.optdepends" || fail "older source's aarch64 package suggests no boot stack"
  ! in_list usr/lib/systemd/user/omarchy-brightness-keyboard-auto.service "$scratch/legacy-x86_64.files" ||
    fail 'a source without the keyboard unit ships none'
  ! grep -q 'nvpcr' "$scratch/legacy-x86_64.files" ||
    fail 'a source without the NvPCR drop-ins ships none'
  ! in_list "usr/lib/${camera_dropin#default/}" "$scratch/legacy-x86_64.files" ||
    fail 'a source without the WirePlumber camera drop-in ships none'
  ! in_list "usr/lib/${soundwire_dropin#default/}" "$scratch/legacy-x86_64.files" ||
    fail 'a source without the WirePlumber SoundWire drop-in ships none'
  echo "PASS: $recipe: an older source keeps its per-architecture package"

  # A runtime-profile source ships the same tree and metadata on both.
  package_as "$recipe" "$scratch/profile" x86_64 profile-x86_64 checkout
  package_as "$recipe" "$scratch/profile" aarch64 profile-aarch64 pinned
  # The pacman platform guard is the profile's one exception: aarch64 only.
  for path in "${platform_guard[@]}"; do
    in_list "$path" "$scratch/profile-aarch64.files" || fail "aarch64 ships the platform guard's $path"
    ! in_list "$path" "$scratch/profile-x86_64.files" || fail "x86_64 leaves out the platform guard's $path"
  done
  grep -Fxv -f <(printf '%s\n' "${platform_guard[@]}") "$scratch/profile-x86_64.files" >"$scratch/profile-x86_64.compared"
  grep -Fxv -f <(printf '%s\n' "${platform_guard[@]}") "$scratch/profile-aarch64.files" >"$scratch/profile-aarch64.compared"
  cmp -s "$scratch/profile-x86_64.compared" "$scratch/profile-aarch64.compared" ||
    fail 'runtime-profile source ships the same files on both architectures' \
      "$(diff "$scratch/profile-x86_64.compared" "$scratch/profile-aarch64.compared")"
  while IFS= read -r path; do
    if [[ -L $scratch/profile-x86_64/$path ]]; then
      [[ $(readlink "$scratch/profile-x86_64/$path") == "$(readlink "$scratch/profile-aarch64/$path")" ]]
    else
      cmp -s "$scratch/profile-x86_64/$path" "$scratch/profile-aarch64/$path"
    fi || fail "runtime-profile source ships the same $path on both architectures"
  done <"$scratch/profile-x86_64.files"
  cmp -s "$scratch/profile-x86_64.backup" "$scratch/profile-aarch64.backup" ||
    fail 'runtime-profile source backs up the same files on both architectures'
  cmp -s "$scratch/profile-x86_64.optdepends" "$scratch/profile-aarch64.optdepends" ||
    fail 'runtime-profile source has the same optdepends on both architectures'
  in_list etc/mkinitcpio.conf.d/00-omarchy-hooks.conf "$scratch/profile-x86_64.backup" ||
    fail 'the HOOKS baseline drop-in is backed up where the source has it'
  in_list usr/lib/systemd/user/omarchy-brightness-keyboard-auto.service "$scratch/profile-aarch64.files" ||
    fail 'the keyboard unit first-run enables ships when the source has it'
  for dropin in "${nvpcr_dropins[@]}"; do
    in_list "usr/lib/${dropin#default/}" "$scratch/profile-aarch64.files" ||
      fail 'the NvPCR drop-ins ship when the source has them'
  done
  camera_installed=$scratch/profile-aarch64/usr/lib/${camera_dropin#default/}
  cmp -s "$scratch/profile/$camera_dropin" "$camera_installed" && [[ $(stat -c %a "$camera_installed") == 644 ]] ||
    fail 'the WirePlumber camera drop-in ships as it is, mode 644, when the source has it'
  soundwire_installed=$scratch/profile-aarch64/usr/lib/${soundwire_dropin#default/}
  cmp -s "$scratch/profile/$soundwire_dropin" "$soundwire_installed" && [[ $(stat -c %a "$soundwire_installed") == 644 ]] ||
    fail 'the WirePlumber SoundWire drop-in ships as it is, mode 644, when the source has it'
  comm -13 "$scratch/legacy-x86_64.files" "$scratch/profile-x86_64.files" >"$scratch/added"
  for conf in 00-omarchy-hooks.conf omarchy_hooks.conf; do
    cmp -s "$fixtures/omarchy-13362/$conf" "$scratch/profile-aarch64/etc/mkinitcpio.conf.d/$conf" ||
      fail "runtime-profile source ships its $conf as it is on aarch64"
  done
  [[ $(cat "$scratch/added") == "$(printf '%s\n' usr/lib/systemd/user/omarchy-brightness-keyboard-auto.service usr/share/omarchy/default/settings-runtime-profile "usr/share/omarchy/$keyboard_unit" etc/mkinitcpio.conf.d/00-omarchy-hooks.conf "${nvpcr_dropins[@]/#default/usr/lib}" "${nvpcr_dropins[@]/#/usr/share/omarchy/}" "usr/lib/${camera_dropin#default/}" "usr/share/omarchy/$camera_dropin" "usr/lib/${soundwire_dropin#default/}" "usr/share/omarchy/$soundwire_dropin" | sort)" ]] ||
    fail 'x86_64 gains only the new source files from a runtime-profile source' "$(cat "$scratch/added")"
  echo "PASS: $recipe: a runtime-profile source ships the full set on aarch64"
done

# Check the package-owned rootless helper boundary under local-source modes.
fakeroot -- bash -euo pipefail -s -- "$BUILD_ROOT" <<'ROOTLESS_HELPER_MODES'
BUILD_ROOT=$1
TEST_ROOT=$(mktemp -d)
trap 'rm -rf "$TEST_ROOT"' EXIT

check_metadata() {
  local expected=$1 path=$2 actual
  actual=$(stat -c '%u:%g:%a' "$path")
  if [[ $actual != "$expected" ]]; then
    printf 'FAIL: %s: expected %s, got %s\n' "$path" "$expected" "$actual" >&2
    return 1
  fi
}

for variant in omarchy-settings omarchy-settings-dev; do
  for scenario in standard restrictive permissive; do
    (
      case $scenario in
        standard) file_mode=644; directory_mode=755; umask 022 ;;
        restrictive) file_mode=600; directory_mode=700; umask 077 ;;
        permissive) file_mode=664; directory_mode=775; umask 002 ;;
      esac
      OMARCHY_SRC="$TEST_ROOT/$variant-$scenario/source"
      srcdir="$TEST_ROOT/$variant-$scenario/prepared"
      pkgdir="$TEST_ROOT/$variant-$scenario/package"
      CARCH=x86_64
      mkdir -p "$OMARCHY_SRC/default/docker/rootless" "$srcdir" "$pkgdir"
      for helper in migrate.py rootful-listeners.py volume-manifest.py; do
        printf '# fixture: %s\n' "$helper" > "$OMARCHY_SRC/default/docker/rootless/$helper"
        chmod "$file_mode" "$OMARCHY_SRC/default/docker/rootless/$helper"
      done
      printf 'unrelated default\n' > "$OMARCHY_SRC/default/untouched"
      chmod "$file_mode" "$OMARCHY_SRC/default/untouched"
      chmod "$directory_mode" "$OMARCHY_SRC" "$OMARCHY_SRC/default" "$OMARCHY_SRC/default/docker" "$OMARCHY_SRC/default/docker/rootless"
      # A locally copied checkout must not retain foreign ownership either.
      chown -R 1234:1234 "$OMARCHY_SRC"

      recipe="$BUILD_ROOT/pkgbuilds/$variant/PKGBUILD"
      source "$recipe"
      prepare
      cd "$srcdir/omarchy"

      # Extract, then execute the actual copy/normalization block. This avoids
      # mocking filesystem commands or needing the full desktop source/assets.
      block=$(awk '
        /^  install -d "\$pkgdir\/usr\/share\/omarchy\/default"$/ { active=1 }
        /^  # Snapper config template/ { if (active) { complete=1; exit } }
        active { print }
        END { if (!complete) exit 1 }
      ' "$recipe")
      package_defaults() { eval "$block"; }
      package_defaults

      for directory in usr usr/share usr/share/omarchy usr/share/omarchy/default usr/share/omarchy/default/docker usr/share/omarchy/default/docker/rootless; do
        check_metadata 0:0:755 "$pkgdir/$directory"
      done
      for helper in migrate.py rootful-listeners.py volume-manifest.py; do
        check_metadata 0:0:644 "$pkgdir/usr/share/omarchy/default/docker/rootless/$helper"
        cmp "$OMARCHY_SRC/default/docker/rootless/$helper" "$pkgdir/usr/share/omarchy/default/docker/rootless/$helper"
        check_metadata "1234:1234:$file_mode" "$OMARCHY_SRC/default/docker/rootless/$helper"
      done
      check_metadata "1234:1234:$file_mode" "$pkgdir/usr/share/omarchy/default/untouched"
      check_metadata "1234:1234:$directory_mode" "$OMARCHY_SRC/default/docker/rootless"
      printf 'PASS: %s %s source modes and ownership\n' "$variant" "$scenario"
    )
  done
done
ROOTLESS_HELPER_MODES
