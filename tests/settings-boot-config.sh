#!/bin/bash
# Exercise the real package functions with a minimal, synthetic runtime tree.
set -euo pipefail

BUILD_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
fixture=$scratch/src/omarchy

# Every source path the settings recipes install by name.
mapfile -t files < "$BUILD_ROOT/tests/fixtures/settings-source-files"
for path in "${files[@]}"; do
  mkdir -p "$(dirname "$fixture/$path")"
  printf 'fixture for %s\n' "$path" > "$fixture/$path"
done

fixtures=$BUILD_ROOT/tests/fixtures/settings-boot
# Omarchy's HOOKS line, as v4.0.4 ships it (omarchy_hooks-v4.0.4.conf).
omarchy_hooks='base udev plymouth keyboard autodetect microcode modconf kms keymap consolefont block encrypt filesystems fsck btrfs-overlayfs'
cp "$fixtures/omarchy_hooks-v4.0.4.conf" "$fixture/etc/mkinitcpio.conf.d/omarchy_hooks.conf"

for recipe in omarchy-settings omarchy-settings-dev; do
  for target_arch in aarch64 x86_64; do
    (
      export CARCH=$target_arch OMARCHY_SRC=$fixture
      export srcdir=$scratch/src pkgdir=$scratch/$recipe-$target_arch
      backup=()
      provides=()
      # shellcheck disable=SC1090 # Exercise each recipe's actual package function.
      source "$BUILD_ROOT/pkgbuilds/$recipe/PKGBUILD"
      package

      for path in etc/mkinitcpio.conf.d/omarchy_hooks.conf \
        etc/limine-entry-tool.d/omarchy-defaults.conf \
        etc/limine-entry-tool.d/omarchy-uki.conf; do
        printf '%s\n' "${backup[@]}" | grep -Fx "$path" >/dev/null
      done
      for path in etc/limine-entry-tool.d/omarchy-defaults.conf etc/limine-entry-tool.d/omarchy-uki.conf; do
        cmp "$fixture/$path" "$pkgdir/$path"
      done
      hooks_conf=etc/mkinitcpio.conf.d/omarchy_hooks.conf
      if [[ $CARCH == aarch64 ]]; then
        grep -Fxq 'if [[ " ${HOOKS[*]:-} " != *" asahi "* ]]; then' "$pkgdir/$hooks_conf"
        bash -n "$pkgdir/$hooks_conf"
      else
        cmp "$fixture/$hooks_conf" "$pkgdir/$hooks_conf"
      fi
      for template in default.conf limine.conf; do
        cmp "$fixture/default/limine/$template" "$pkgdir/usr/share/omarchy/default/limine/$template"
      done
      if printf '%s\n' "${backup[@]}" | grep -Fx etc/mkinitcpio.conf.d/00-omarchy-hooks.conf >/dev/null; then
        echo 'FAIL: backup names a 00-omarchy-hooks.conf the source does not ship' >&2
        exit 1
      fi
      [[ ! -e $pkgdir/etc/mkinitcpio.conf.d/00-omarchy-hooks.conf ]]
      if printf '%s\n' ${provides[@]+"${provides[@]}"} | grep -Fx omarchy-mkinitcpio-hooks-baseline >/dev/null; then
        echo "FAIL: $recipe $CARCH provides omarchy-mkinitcpio-hooks-baseline without 00-omarchy-hooks.conf" >&2
        exit 1
      fi
      for path in etc/sysctl.d/90-omarchy-arp.conf etc/wireplumber/wireplumber.conf.d/50-cix-sky1-audio.conf; do
        if printf '%s\n' "${backup[@]}" | grep -Fx "$path" >/dev/null; then
          echo "FAIL: backup names a ${path##*/} the source does not ship" >&2
          exit 1
        fi
      done
      # The installer owns the machine-specific live configuration.
      [[ ! -e $pkgdir/etc/default/limine ]]
      if printf '%s\n' "${backup[@]}" | grep -Fx 'etc/default/limine' >/dev/null; then
        echo 'FAIL: installer-owned Limine configuration is in backup metadata' >&2
        exit 1
      fi
      cmp "$fixture/config/autostart/limine-snapper-notify.desktop" \
        "$pkgdir/etc/skel/.config/autostart/limine-snapper-notify.desktop"
      cmp "$fixture/config/autostart/limine-snapper-notify.desktop" \
        "$pkgdir/usr/share/omarchy/config/autostart/limine-snapper-notify.desktop"

      thunderbolt=etc/mkinitcpio.conf.d/thunderbolt_module.conf
      if [[ $CARCH == aarch64 ]]; then
        [[ ! -e $pkgdir/$thunderbolt ]]
        if printf '%s\n' "${backup[@]}" | grep -Fx "$thunderbolt" >/dev/null; then
          echo 'FAIL: removed ARM Thunderbolt config remains in backup metadata' >&2
          exit 1
        fi
      else
        cmp "$fixture/$thunderbolt" "$pkgdir/$thunderbolt"
        printf '%s\n' "${backup[@]}" | grep -Fx "$thunderbolt" >/dev/null
      fi
      echo "PASS: $recipe $CARCH retains boot configuration and matching backup metadata"
    )
  done
done

# A source that answers ARP per interface ships its sysctl drop-in, and the
# package keeps local edits to it. The fixture above, like an older source,
# does not ship one, and the loop checked it stays out of backup.
printf 'net.ipv4.conf.all.arp_ignore=1\n' > "$fixture/etc/sysctl.d/90-omarchy-arp.conf"
for recipe in omarchy-settings omarchy-settings-dev; do
  for target_arch in aarch64 x86_64; do
    (
      export CARCH=$target_arch OMARCHY_SRC=$fixture
      export srcdir=$scratch/src pkgdir=$scratch/arp-$recipe-$target_arch
      backup=()
      # shellcheck disable=SC1090 # Exercise each recipe's actual package function.
      source "$BUILD_ROOT/pkgbuilds/$recipe/PKGBUILD"
      package
      cmp "$fixture/etc/sysctl.d/90-omarchy-arp.conf" "$pkgdir/etc/sysctl.d/90-omarchy-arp.conf"
      printf '%s\n' "${backup[@]}" | grep -Fx etc/sysctl.d/90-omarchy-arp.conf >/dev/null
      echo "PASS: $recipe $CARCH ships the ARP sysctl drop-in and backs it up"
    )
  done
done
rm "$fixture/etc/sysctl.d/90-omarchy-arp.conf"

# Likewise a source from before the CIX Sky1 audio rules moved out of /etc.
cix_audio=etc/wireplumber/wireplumber.conf.d/50-cix-sky1-audio.conf
mkdir -p "$fixture/${cix_audio%/*}"
printf 'monitor.alsa.rules = []\n' > "$fixture/$cix_audio"
for recipe in omarchy-settings omarchy-settings-dev; do
  for target_arch in aarch64 x86_64; do
    (
      export CARCH=$target_arch OMARCHY_SRC=$fixture
      export srcdir=$scratch/src pkgdir=$scratch/cix-$recipe-$target_arch
      backup=()
      # shellcheck disable=SC1090 # Exercise each recipe's actual package function.
      source "$BUILD_ROOT/pkgbuilds/$recipe/PKGBUILD"
      package
      cmp "$fixture/$cix_audio" "$pkgdir/$cix_audio"
      printf '%s\n' "${backup[@]}" | grep -Fx "$cix_audio" >/dev/null
      echo "PASS: $recipe $CARCH backs up the CIX audio rules while they ship in /etc"
    )
  done
done
rm -r "$fixture/etc/wireplumber"

# The aarch64 packages also reach Apple Silicon Macs, whose initramfs needs the
# asahi hook. Source mkinitcpio.conf and the drop-ins in mkinitcpio's order and
# compare the resulting HOOKS for each kind of aarch64 install. Aurora Macs use
# omarchy-mac-boot's real 90-94 fragments (omacom/omarchy-mac ff7ce0d4d).
package_aarch64() {
  local recipe=$1 source_tree=$2 out=$3
  (
    # package() builds from $srcdir/omarchy.
    export CARCH=aarch64 OMARCHY_SRC=$source_tree srcdir=${source_tree%/omarchy} pkgdir=$out
    backup=()
    provides=()
    # shellcheck disable=SC1090 # Exercise the recipe's actual package function.
    source "$BUILD_ROOT/pkgbuilds/$recipe/PKGBUILD"
    package || exit 1
    printf '%s\n' "${backup[@]}" > "$out.backup"
    printf '%s\n' ${provides[@]+"${provides[@]}"} > "$out.provides"
  )
}

# omacom/omarchy#13362 asks omarchy-hw-platform which machine it is on.
for platform in apple-silicon qualcomm generic-aarch64; do
  mkdir -p "$scratch/detector-$platform"
  printf '#!/bin/sh\necho %s\n' "$platform" > "$scratch/detector-$platform/omarchy-hw-platform"
  chmod +x "$scratch/detector-$platform/omarchy-hw-platform"
done

# effective_hooks ROOT [PLATFORM]
effective_hooks() {
  local root=$1 platform=${2:-}
  (
    LC_ALL=C
    [[ -z $platform ]] || PATH=$scratch/detector-$platform:$PATH
    HOOKS=() MODULES=() FILES=()
    # shellcheck disable=SC1091
    source "$root/mkinitcpio.conf"
    shopt -s nullglob
    for conf in "$root"/mkinitcpio.conf.d/*.conf; do
      # shellcheck disable=SC1090
      source "$conf"
    done
    echo "${HOOKS[*]}"
  )
}

# machine NAME MKINITCPIO_HOOKS PACKAGED_ETC [mac-boot]
machine() {
  local root=$scratch/machines/$1
  rm -rf "$root"
  mkdir -p "$root/mkinitcpio.conf.d"
  printf 'HOOKS=(%s)\n' "$2" > "$root/mkinitcpio.conf"
  [[ -z $3 ]] || cp "$3"/*.conf "$root/mkinitcpio.conf.d/"
  [[ ${4:-} != mac-boot ]] || cp "$fixtures"/omarchy-mac-boot/*.conf "$root/mkinitcpio.conf.d/"
  printf '%s\n' "$root"
}

expect() {
  local layout=$1 what=$2 got=$3 want=$4
  [[ $got == "$want" ]] || { echo "FAIL: $layout: $what gets '$got', want '$want'" >&2; exit 1; }
}

arch_default='base udev autodetect microcode modconf kms keyboard keymap consolefont block filesystems fsck'
snapdragon='base systemd autodetect microcode modconf kms keyboard sd-vconsole block filesystems fsck'
legacy_mac='base udev autodetect modconf kms keyboard keymap consolefont block asahi encrypt filesystems fsck'

# Macs must come out exactly as they would without omarchy-settings' drop-ins.
check_macs() {
  local layout=$1 packaged=$2 base
  for base in "$arch_default" "$snapdragon"; do
    expect "$layout" "an Aurora Mac" \
      "$(effective_hooks "$(machine aurora "$base" "$packaged" mac-boot)")" \
      "$(effective_hooks "$(machine aurora-bare "$base" "" mac-boot)")"
  done
  expect "$layout" "a legacy GRUB Mac" \
    "$(effective_hooks "$(machine legacy "$legacy_mac" "$packaged")")" "$legacy_mac"
  expect "$layout" "a legacy GRUB Mac with the Apple fragments" \
    "$(effective_hooks "$(machine legacy-boot "$legacy_mac" "$packaged" mac-boot)")" \
    "$(effective_hooks "$(machine legacy-boot-bare "$legacy_mac" "" mac-boot)")"
}

layout="HOOKS in omarchy_hooks.conf (v4.0.4)"
packaged=$scratch/omarchy-settings-aarch64/etc/mkinitcpio.conf.d
expect "$layout" Snapdragon "$(effective_hooks "$(machine snapdragon "$snapdragon" "$packaged")")" "$omarchy_hooks"
expect "$layout" "the DGX Spark" "$(effective_hooks "$(machine spark "$arch_default" "$packaged")")" "$omarchy_hooks"
check_macs "$layout" "$packaged"
echo "PASS: $layout: Snapdragon and the Spark get Omarchy's hooks; Macs keep theirs"

# omacom/omarchy#13362 decides per platform in 00-omarchy-hooks.conf; the
# package ships both of its files unchanged.
split=$scratch/split/omarchy
mkdir -p "$scratch/split"
cp -a "$fixture" "$split"
cp "$fixtures"/omarchy-13362/*.conf "$split/etc/mkinitcpio.conf.d/"
# Its 00-omarchy-hooks.conf asks the runtime's own detector (omarchy-hw-platform
# on PATH), so the package builds without a copy of it and ships none.
# Contract with omarchy-mac-boot: when its staged payload omits
# 93-omarchy-mac-plymouth.conf, package() adds a virtual dependency on the
# HOOKS baseline. Exercise omarchy-mac-boot's real package() with and without
# that drop-in so any rename in omarchy-mac-boot fails this test immediately.
mac_boot_depends() {
  local mode=$1 out=$scratch/mac-boot-$1
  mkdir -p "$out/src/boot" "$out/pkg"
  cat > "$out/src/boot/install" <<'EOF'
#!/bin/sh
mkdir -p "$1/etc/mkinitcpio.conf.d" "$1/usr/lib/omarchy/initcpio"
EOF
  if [[ $mode == with-plymouth ]]; then
    printf ': > "$1/etc/mkinitcpio.conf.d/93-omarchy-mac-plymouth.conf"\n' >> "$out/src/boot/install"
  fi
  chmod +x "$out/src/boot/install"
  (
    export CARCH=aarch64 srcdir=$out/src pkgdir=$out/pkg
    depends=() backup=()
    # shellcheck disable=SC1091 # Exercise omarchy-mac-boot's actual package function.
    source "$BUILD_ROOT/pkgbuilds/omarchy-mac-boot/PKGBUILD"
    package
    printf '%s\n' "${depends[@]}" | sort -u
  ) > "$out.depends"
}
mac_boot_depends with-plymouth
mac_boot_depends without-plymouth
mac_boot_baseline_dep=$(comm -13 "$scratch/mac-boot-with-plymouth.depends" "$scratch/mac-boot-without-plymouth.depends")
if [[ $mac_boot_baseline_dep != omarchy-mkinitcpio-hooks-baseline ]]; then
  echo "FAIL: omarchy-mac-boot baseline dependency drifted: '$mac_boot_baseline_dep'" >&2
  exit 1
fi

for recipe in omarchy-settings omarchy-settings-dev; do
  package_aarch64 "$recipe" "$split" "$scratch/split-$recipe" >/dev/null
  for conf in 00-omarchy-hooks.conf omarchy_hooks.conf; do
    cmp "$fixtures/omarchy-13362/$conf" "$scratch/split-$recipe/etc/mkinitcpio.conf.d/$conf"
  done
  grep -Fxq etc/mkinitcpio.conf.d/00-omarchy-hooks.conf "$scratch/split-$recipe.backup"
  grep -Fxq "$mac_boot_baseline_dep" "$scratch/split-$recipe.provides" || {
    echo "FAIL: $recipe aarch64 ships 00-omarchy-hooks.conf without providing $mac_boot_baseline_dep" >&2
    exit 1
  }
  grep -Fxq omarchy-security-functions "$scratch/split-$recipe.provides" || {
    echo "FAIL: $recipe aarch64 lost provides=omarchy-security-functions" >&2
    exit 1
  }
  if [[ $recipe == omarchy-settings-dev ]]; then
    grep -Fxq omarchy-settings "$scratch/split-$recipe.provides" || {
      echo "FAIL: $recipe aarch64 lost top-level provides=omarchy-settings" >&2
      exit 1
    }
  fi
  # x86_64 ships 00-omarchy-hooks.conf too and must carry the same drop-ins,
  # backup entry and provides entries.
  (
    export CARCH=x86_64 OMARCHY_SRC=$split srcdir=${split%/omarchy} pkgdir=$scratch/split-$recipe-x86_64
    backup=()
    provides=()
    # shellcheck disable=SC1090 # Exercise each recipe's actual package function.
    source "$BUILD_ROOT/pkgbuilds/$recipe/PKGBUILD"
    package
    for conf in 00-omarchy-hooks.conf omarchy_hooks.conf; do
      cmp "$fixtures/omarchy-13362/$conf" "$pkgdir/etc/mkinitcpio.conf.d/$conf"
    done
    printf '%s\n' "${backup[@]}" | grep -Fxq etc/mkinitcpio.conf.d/00-omarchy-hooks.conf || {
      echo "FAIL: $recipe x86_64 ships 00-omarchy-hooks.conf without backing it up" >&2
      exit 1
    }
    printf '%s\n' ${provides[@]+"${provides[@]}"} | grep -Fxq "$mac_boot_baseline_dep" || {
      echo "FAIL: $recipe x86_64 ships 00-omarchy-hooks.conf without providing $mac_boot_baseline_dep" >&2
      exit 1
    }
    printf '%s\n' ${provides[@]+"${provides[@]}"} | grep -Fxq omarchy-security-functions || {
      echo "FAIL: $recipe x86_64 lost provides=omarchy-security-functions" >&2
      exit 1
    }
    if [[ $recipe == omarchy-settings-dev ]]; then
      printf '%s\n' ${provides[@]+"${provides[@]}"} | grep -Fxq omarchy-settings || {
        echo "FAIL: $recipe x86_64 lost top-level provides=omarchy-settings" >&2
        exit 1
      }
    fi
  )
  [[ ! -e $scratch/split-$recipe/usr/share/libalpm/scripts/omarchy-hw-platform ]]
done
layout="omacom/omarchy#13362 (00-omarchy-hooks.conf)"
packaged=$scratch/split-omarchy-settings/etc/mkinitcpio.conf.d
for platform in "" qualcomm generic-aarch64; do
  expect "$layout" "Snapdragon (${platform:-no detector})" \
    "$(effective_hooks "$(machine snapdragon "$snapdragon" "$packaged")" "$platform")" "$omarchy_hooks"
  expect "$layout" "the DGX Spark (${platform:-no detector})" \
    "$(effective_hooks "$(machine spark "$arch_default" "$packaged")" "$platform")" "$omarchy_hooks"
done
expect "$layout" "a legacy GRUB Mac" \
  "$(effective_hooks "$(machine legacy "$legacy_mac" "$packaged")" apple-silicon)" "$legacy_mac"
# An Aurora Mac builds on the systemd baseline and unlocks with sd-encrypt.
hooks=" $(effective_hooks "$(machine aurora "$arch_default" "$packaged" mac-boot)" apple-silicon) "
for hook in systemd asahi omarchy-vendorfw omarchy-mac-encrypt sd-encrypt; do
  [[ $hooks == *" $hook "* ]] || { echo "FAIL: $layout: an Aurora Mac lacks $hook:$hooks" >&2; exit 1; }
done
for hook in udev encrypt; do
  [[ $hooks != *" $hook "* ]] || { echo "FAIL: $layout: an Aurora Mac keeps $hook:$hooks" >&2; exit 1; }
done
# Even when omarchy-mac-boot drops its own 93-omarchy-mac-plymouth.conf
# (omacom/omarchy-mac#544), 00-omarchy-hooks.conf keeps plymouth right after
# systemd in an Aurora Mac's initramfs.
aurora_no_plymouth=$(machine aurora-no-plymouth "$arch_default" "$packaged" mac-boot)
rm -f "$aurora_no_plymouth/mkinitcpio.conf.d/93-omarchy-mac-plymouth.conf"
hooks_no_plymouth=" $(effective_hooks "$aurora_no_plymouth" apple-silicon) "
[[ $hooks_no_plymouth == *" systemd plymouth "* ]] || {
  echo "FAIL: $layout: an Aurora Mac without 93-omarchy-mac-plymouth.conf loses plymouth after systemd:$hooks_no_plymouth" >&2
  exit 1
}
echo "PASS: $layout: shipped unchanged and backed up; Snapdragon and the Spark get Omarchy's hooks; Macs keep theirs"

# Sources the recipe cannot make safe for Macs stop the aarch64 build, each
# with its own reason.
refuse() {
  local what=$1 reason=$2 conf=$3 body=$4 bad=$scratch/bad/omarchy
  rm -rf "$scratch/bad" "$scratch/bad-package"
  mkdir -p "$scratch/bad"
  cp -a "$fixture" "$bad"
  rm -f "$bad"/etc/mkinitcpio.conf.d/{00-omarchy-hooks,omarchy_hooks}.conf
  [[ -z $conf ]] || printf '%s\n' "$body" > "$bad/etc/mkinitcpio.conf.d/$conf"
  if package_aarch64 omarchy-settings "$bad" "$scratch/bad-package" 2>"$scratch/bad.err"; then
    echo "FAIL: the aarch64 package builds with $what" >&2
    exit 1
  fi
  grep -Fq "$reason" "$scratch/bad.err" ||
    { echo "FAIL: $what stops the build for another reason: $(cat "$scratch/bad.err")" >&2; exit 1; }
  echo "PASS: the aarch64 package refuses $what"
}
unsafe="must keep a Mac's asahi line"
unguardable="cannot guard this HOOKS= line"
refuse "no hooks file" "$unsafe" "" ""
refuse "a hooks file that sets no HOOKS" "$unsafe" omarchy_hooks.conf 'FILES+=(/etc/vconsole.conf)'
refuse "a HOOKS line with a trailing comment" "$unguardable" omarchy_hooks.conf "HOOKS=($omarchy_hooks) # local"
refuse "a HOOKS line split over lines" "$unguardable" omarchy_hooks.conf "HOOKS=(base udev"$'\n'"  block encrypt filesystems)"
refuse "an indented HOOKS that ignores asahi" "$unsafe" 00-omarchy-hooks.conf "if true; then"$'\n'"  HOOKS=($omarchy_hooks)"$'\n'"fi"

# Sources shipping 91-omarchy-initcpio-rebuild.hook place Omarchy's initcpio
# hooks under /etc/initcpio/ so unchanged settings upgrades skip
# 90-mkinitcpio-install.hook; older sources keep /usr/lib/initcpio/.
initcpio_src=$scratch/initcpio/omarchy
mkdir -p "$initcpio_src/default/initcpio/hooks" "$initcpio_src/default/initcpio/install" \
  "$initcpio_src/default/libalpm/hooks"
cp -a "$fixture/." "$initcpio_src/"
for hook in omarchy-snapshot-overlay omarchy-restore; do
  printf 'hook %s\n' "$hook" > "$initcpio_src/default/initcpio/hooks/$hook"
  printf 'install %s\n' "$hook" > "$initcpio_src/default/initcpio/install/$hook"
done

for recipe in omarchy-settings omarchy-settings-dev; do
  (
    export CARCH=x86_64 OMARCHY_SRC=$initcpio_src srcdir=$scratch/initcpio pkgdir=$scratch/initcpio-legacy-$recipe
    backup=()
    # shellcheck disable=SC1090
    source "$BUILD_ROOT/pkgbuilds/$recipe/PKGBUILD"
    package
    for hook in omarchy-snapshot-overlay omarchy-restore; do
      cmp "$initcpio_src/default/initcpio/hooks/$hook" "$pkgdir/usr/lib/initcpio/hooks/$hook"
      cmp "$initcpio_src/default/initcpio/install/$hook" "$pkgdir/usr/lib/initcpio/install/$hook"
      [[ ! -e $pkgdir/etc/initcpio/hooks/$hook && ! -e $pkgdir/etc/initcpio/install/$hook ]]
    done
  )
done

printf '[Action]\nExec = /usr/bin/omarchy-boot-sync-initcpio --pacman-hook\n' \
  > "$initcpio_src/default/libalpm/hooks/91-omarchy-initcpio-rebuild.hook"

for recipe in omarchy-settings omarchy-settings-dev; do
  (
    export CARCH=x86_64 OMARCHY_SRC=$initcpio_src srcdir=$scratch/initcpio pkgdir=$scratch/initcpio-etc-$recipe
    backup=()
    # shellcheck disable=SC1090
    source "$BUILD_ROOT/pkgbuilds/$recipe/PKGBUILD"
    package
    for hook in omarchy-snapshot-overlay omarchy-restore; do
      cmp "$initcpio_src/default/initcpio/hooks/$hook" "$pkgdir/etc/initcpio/hooks/$hook"
      cmp "$initcpio_src/default/initcpio/install/$hook" "$pkgdir/etc/initcpio/install/$hook"
      [[ ! -e $pkgdir/usr/lib/initcpio/hooks/$hook && ! -e $pkgdir/usr/lib/initcpio/install/$hook ]]
    done
  )
done
echo "PASS: initcpio hooks move to /etc/initcpio/ when 91-omarchy-initcpio-rebuild.hook is present"

# Upgrades: pacman replaces an unmodified hooks file, keeps a modified one and
# leaves the guarded version as .pacnew, and installs it where it was absent.
# A file restored by hand after the stripped package (as the Spark and Surface
# owners did) is adopted: it stays in place and the guarded one is .pacnew.
if ((EUID != 0)) || ! command -v pacman >/dev/null; then
  echo "SKIP: pacman upgrade checks need root"
  exit 0
fi

unguarded=$fixture/etc/mkinitcpio.conf.d/omarchy_hooks.conf
guarded=$scratch/omarchy-settings-aarch64/etc/mkinitcpio.conf.d/omarchy_hooks.conf
printf '[options]\nArchitecture = auto\nSigLevel = Never\nLocalFileSigLevel = Never\n' > "$scratch/pacman.conf"

make_pkg() {
  local ver=$1 hooks=${2:-} dir=$scratch/pkg-$1
  mkdir -p "$dir/etc/mkinitcpio.conf.d"
  [[ -z $hooks ]] || cp "$hooks" "$dir/etc/mkinitcpio.conf.d/omarchy_hooks.conf"
  cat > "$dir/.PKGINFO" <<EOF
pkgname = omarchy-settings-upgrade-test
pkgbase = omarchy-settings-upgrade-test
pkgver = $ver
pkgdesc = omarchy-settings upgrade test
arch = any
size = 1
backup = etc/mkinitcpio.conf.d/omarchy_hooks.conf
EOF
  (cd "$dir" && bsdtar -cf "$scratch/upgrade-test-$ver-any.pkg.tar" .PKGINFO etc)
  printf '%s\n' "$scratch/upgrade-test-$ver-any.pkg.tar"
}

pacman_in() {
  local root=$1
  shift
  mkdir -p "$root/var/lib/pacman" "$root/cache"
  if ! pacman --root "$root" --dbpath "$root/var/lib/pacman" --cachedir "$root/cache" \
    --config "$scratch/pacman.conf" --logfile /dev/null --noconfirm --nodeps --noscriptlet "$@" >/dev/null 2>"$scratch/pacman.err"; then
    cat "$scratch/pacman.err" >&2
    return 1
  fi
}

stripped=$(make_pkg 1-1)
old=$(make_pkg 2-1 "$unguarded")
new=$(make_pkg 3-1 "$guarded")
installed=etc/mkinitcpio.conf.d/omarchy_hooks.conf

pacman_in "$scratch/unchanged" -U "$old"
pacman_in "$scratch/unchanged" -U "$new"
cmp "$guarded" "$scratch/unchanged/$installed"
[[ ! -e $scratch/unchanged/$installed.pacnew ]]

pacman_in "$scratch/modified" -U "$old"
echo '# local change' >> "$scratch/modified/$installed"
pacman_in "$scratch/modified" -U "$new"
grep -Fxq '# local change' "$scratch/modified/$installed"
cmp "$guarded" "$scratch/modified/$installed.pacnew"

pacman_in "$scratch/absent" -U "$stripped"
pacman_in "$scratch/absent" -U "$new"
cmp "$guarded" "$scratch/absent/$installed"

pacman_in "$scratch/restored" -U "$stripped"
mkdir -p "$scratch/restored/etc/mkinitcpio.conf.d"
cp "$unguarded" "$scratch/restored/$installed"
pacman_in "$scratch/restored" -U "$new"
cmp "$unguarded" "$scratch/restored/$installed"
cmp "$guarded" "$scratch/restored/$installed.pacnew"

# Source what the upgrades installed.
for upgrade in unchanged absent; do
  etc=$scratch/$upgrade/etc/mkinitcpio.conf.d
  expect "$upgrade upgrade" Snapdragon "$(effective_hooks "$(machine "$upgrade-snapdragon" "$snapdragon" "$etc")")" "$omarchy_hooks"
  check_macs "$upgrade upgrade" "$etc"
done
echo "PASS: pacman upgrades install the guarded hooks file and keep local changes"

# The CIX Sky1 audio rules move from /etc to WirePlumber's vendor directory. The
# scriptlet keeps local edits in /var/lib, whether or not the old package listed
# the rules in backup=(), so that steamdeck-dsp can still replace /etc/wireplumber.
cix_vendor=usr/share/wireplumber/wireplumber.conf.d/50-cix-sky1-audio.conf
cix_saved=var/lib/omarchy-settings/50-cix-sky1-audio.conf
cix_fallback=etc/50-cix-sky1-audio.conf.pacsave
make_cix_pkg() {
  local ver=$1 path=$2 backup_line=${3:-} name=${4:-cix-audio-upgrade-test} dir
  dir=$scratch/$name-pkg-$ver
  mkdir -p "$dir/${path%/*}"
  if [[ $path == etc/wireplumber ]]; then
    ln -s ../usr/share/deck "$dir/$path"
  else
    printf 'shipped rules\n' > "$dir/$path"
  fi
  printf '%s\n' "pkgname = $name" "pkgbase = $name" "pkgver = $ver" \
    'pkgdesc = CIX audio rules upgrade test' 'arch = any' 'size = 1' ${backup_line:+"backup = $backup_line"} > "$dir/.PKGINFO"
  (cd "$dir" && bsdtar -cf "$scratch/$name-$ver-any.pkg.tar" .PKGINFO "${path%%/*}")
  printf '%s\n' "$scratch/$name-$ver-any.pkg.tar"
}
cix_plain=$(make_cix_pkg 1-1 "$cix_audio")
cix_backed_up=$(make_cix_pkg 2-1 "$cix_audio" "$cix_audio")
cix_moved=$(make_cix_pkg 3-1 "$cix_vendor")
cix_deck=$(make_cix_pkg 1-1 etc/wireplumber '' cix-deck-test)

# cix_hook INSTALL_SCRIPT ROOT HOOK: a pacman callback with its paths in ROOT.
cix_hook() (
  # shellcheck disable=SC1090 # Exercise each package's actual scriptlet.
  source "$1"
  _passwordless_package_transition() { :; }
  _etc_overrides_apply() { :; }
  _package_dir_modes_repair() { :; }
  _cix_audio=$2/$cix_audio
  _cix_audio_vendor=$2/$cix_vendor
  _cix_audio_saved=$2/$cix_saved
  _cix_audio_fallback=$2/$cix_fallback
  _cix_audio_shipped=$(sha256sum < "$scratch/cix-audio-upgrade-test-pkg-1-1/$cix_audio" | cut -d' ' -f1)
  "$3" >> "$2/notices"
)

upgrade_cix() {
  cix_hook "$1" "$2" pre_upgrade
  pacman_in "$2" -U "$3"
  cix_hook "$1" "$2" post_upgrade
}

# check_cix LABEL ROOT [EDIT...]: the edits are all in /var/lib, once each, and
# steamdeck-dsp installs over whatever is left of /etc/wireplumber.
check_cix() {
  local label=$1 root=$2 saved
  shift 2
  saved=$(cat "$root/${cix_saved%/*}"/* 2>/dev/null | sort || true)
  [[ $saved == "$(printf '%s\n' "$@" | sort)" ]] ||
    { echo "FAIL: $label keeps these CIX audio edits: ${saved:-none}" >&2; exit 1; }
  [[ -f $root/$cix_vendor && ! -e $root/etc/wireplumber ]] ||
    { echo "FAIL: $label leaves files in /etc/wireplumber" >&2; exit 1; }
  pacman_in "$root" -U "$cix_deck"
  [[ -L $root/etc/wireplumber ]]
}

for recipe in omarchy-settings omarchy-settings-dev; do
  script=$BUILD_ROOT/pkgbuilds/$recipe/$recipe.install

  root=$scratch/$recipe-cix-unedited
  pacman_in "$root" -U "$cix_plain"
  upgrade_cix "$script" "$root" "$cix_moved"
  check_cix "$recipe unedited upgrade" "$root"

  root=$scratch/$recipe-cix-direct
  pacman_in "$root" -U "$cix_plain"
  echo 'local edit' > "$root/$cix_audio"
  upgrade_cix "$script" "$root" "$cix_moved"
  check_cix "$recipe direct upgrade" "$root" 'local edit'

  root=$scratch/$recipe-cix-stepped
  pacman_in "$root" -U "$cix_plain"
  echo 'local edit' > "$root/$cix_audio"
  upgrade_cix "$script" "$root" "$cix_backed_up"
  grep -Fxq 'local edit' "$root/$cix_audio"
  echo 'later edit' > "$root/$cix_audio"
  upgrade_cix "$script" "$root" "$cix_moved"
  check_cix "$recipe stepped upgrade" "$root" 'local edit' 'later edit'

  # A full disk left only a hard link and part of a copy at the first attempt. A
  # second attempt may have stopped after copying the edit to /var/lib.
  for copied in no yes; do
    root=$scratch/$recipe-cix-linked-$copied
    pacman_in "$root" -U "$cix_plain"
    echo 'local edit' > "$root/$cix_audio"
    ln "$root/$cix_audio" "$root/$cix_fallback"
    echo 'loc' > "$root/$cix_fallback.new"
    [[ $copied == no ]] || install -D "$root/$cix_audio" "$root/$cix_saved"
    upgrade_cix "$script" "$root" "$cix_backed_up"
    echo 'later edit' > "$root/$cix_audio"
    upgrade_cix "$script" "$root" "$cix_moved"
    check_cix "$recipe retry after a full disk" "$root" 'local edit' 'later edit'
    [[ -z $(ls "$root/etc" | grep -F "${cix_audio##*/}") ]] ||
      { echo "FAIL: $recipe leaves what a full disk left in /etc" >&2; exit 1; }
  done

  # The first attempt stops after pacman removes the old file or renames it.
  for from in "$cix_plain" "$cix_backed_up"; do
    root=$scratch/$recipe-cix-retry-$(basename "$from")
    pacman_in "$root" -U "$from"
    echo 'local edit' > "$root/$cix_audio"
    cix_hook "$script" "$root" pre_upgrade
    pacman_in "$root" -U "$cix_moved"
    upgrade_cix "$script" "$root" "$cix_moved"
    check_cix "$recipe retried upgrade" "$root" 'local edit'
  done

  # The first attempt stops after clearing the last .pacsave.
  root=$scratch/$recipe-cix-retry-cleared
  pacman_in "$root" -U "$cix_backed_up"
  echo 'local edit' > "$root/$cix_audio"
  cix_hook "$script" "$root" pre_upgrade
  pacman_in "$root" -U "$cix_moved"
  cmp "$root/$cix_audio.pacsave" "$root/$cix_saved"
  rm "$root/$cix_audio.pacsave"
  upgrade_cix "$script" "$root" "$cix_moved"
  check_cix "$recipe retry after clearing the .pacsave" "$root" 'local edit'

  # The first attempt stops between copying an older .pacsave and removing it.
  root=$scratch/$recipe-cix-retry-copied
  pacman_in "$root" -U "$cix_backed_up"
  echo 'local edit' > "$root/$cix_audio"
  echo 'older edit' > "$root/$cix_audio.pacsave"
  cix_hook "$script" "$root" pre_upgrade
  pacman_in "$root" -U "$cix_moved"
  cp "$root/$cix_audio.pacsave.1" "$root/${cix_saved%/*}/"
  upgrade_cix "$script" "$root" "$cix_moved"
  check_cix "$recipe retry after copying an older .pacsave" "$root" 'local edit' 'older edit'

  # Bash takes these options from pacman's environment, and they change what the
  # cleanup's pattern for pacman's copies finds.
  for option in 'shopt -s failglob' 'set -f' 'GLOBIGNORE=*'; do
    for edits in 'local edit' $'local edit\nolder edit'; do
      root=$scratch/$recipe-cix-glob
      rm -rf "$root"
      pacman_in "$root" -U "$cix_backed_up"
      echo 'local edit' > "$root/$cix_audio"
      [[ $edits == 'local edit' ]] || echo 'older edit' > "$root/$cix_audio.pacsave"
      (
        eval "$option"
        upgrade_cix "$script" "$root" "$cix_moved"
      )
      check_cix "$recipe upgrade under $option" "$root" "$edits"
    done
  done

  # Nothing can be saved in /var/lib, also after a full disk left a hard link.
  for from in "$cix_plain" "$cix_backed_up"; do
    for linked in no yes; do
      root=$scratch/$recipe-cix-unwritable-$linked-$(basename "$from")
      pacman_in "$root" -U "$from"
      : > "$root/${cix_saved%/*}"
      echo 'local edit' > "$root/$cix_audio"
      [[ $linked == no ]] || ln "$root/$cix_audio" "$root/$cix_fallback"
      upgrade_cix "$script" "$root" "$cix_moved" 2> /dev/null
      check_cix "$recipe upgrade without /var/lib" "$root"
      [[ $(cat "$root/$cix_fallback"*) == 'local edit' ]] ||
        { echo "FAIL: $recipe does not keep the CIX audio edit once when /var/lib is not writable" >&2; exit 1; }
    done
  done

  # A full disk cuts every copy short, at a retry too: each edit is still kept
  # whole, once, and no part of one is left as a backup.
  root=$scratch/$recipe-cix-full
  pacman_in "$root" -U "$cix_backed_up"
  echo 'local edit' > "$root/$cix_audio"
  echo 'older edit' > "$root/$cix_audio.pacsave"
  (
    cp() { head -c 4 -- "${@: -2:1}" > "${@: -1}"; return 1; }
    cix_hook "$script" "$root" pre_upgrade
    upgrade_cix "$script" "$root" "$cix_moved"
  )
  check_cix "$recipe upgrade on a full disk" "$root"
  files=("$root/etc/${cix_audio##*/}"*)
  [[ $(cat "${files[@]}" | sort) == $'local edit\nolder edit' ]] && (( ${#files[@]} == 2 )) ||
    { echo "FAIL: $recipe keeps part of a CIX audio edit after a full disk:" >&2; tail -n +1 "${files[@]}" >&2; exit 1; }

  # A retry without room for a link either keeps the link from the first attempt,
  # because pacman then removes the only other copy.
  root=$scratch/$recipe-cix-full-retry
  pacman_in "$root" -U "$cix_plain"
  echo 'local edit' > "$root/$cix_audio"
  (
    cp() { return 1; }
    cix_hook "$script" "$root" pre_upgrade
    ln() { return 1; }
    upgrade_cix "$script" "$root" "$cix_moved"
  )
  [[ $(cat "$root/$cix_fallback"*) == 'local edit' ]] ||
    { echo "FAIL: $recipe loses the CIX audio edit when a retry cannot save it again" >&2; exit 1; }

  # Nothing can be saved in /var/lib across two upgrades, with a second edit and
  # an older .pacsave: each edit survives, and the last upgrade names the file that
  # holds it.
  root=$scratch/$recipe-cix-unwritable-stepped
  pacman_in "$root" -U "$cix_plain"
  : > "$root/${cix_saved%/*}"
  echo 'first edit' > "$root/$cix_audio"
  upgrade_cix "$script" "$root" "$cix_backed_up" 2> /dev/null
  echo 'second edit' > "$root/$cix_audio"
  echo 'older edit' > "$root/$cix_audio.pacsave"
  : > "$root/notices"
  upgrade_cix "$script" "$root" "$cix_moved" 2> /dev/null
  check_cix "$recipe stepped upgrade without /var/lib" "$root"
  [[ $(cat "$root/etc/${cix_audio##*/}"* | sort) == $'first edit\nolder edit\nsecond edit' ]] ||
    { echo "FAIL: $recipe loses one of several CIX audio edits when /var/lib is not writable" >&2; exit 1; }
  named=$(sed -n 's/.* are saved as \(.*\)\. The packaged rules .*/\1/p' "$root/notices" | xargs cat | sort -u)
  [[ $named == $'older edit\nsecond edit' ]] ||
    { echo "FAIL: $recipe names the wrong files for the saved CIX audio edits: $named" >&2; exit 1; }

  # WirePlumber still reads the user's own .conf files next to pacman's copies.
  root=$scratch/$recipe-cix-override
  pacman_in "$root" -U "$cix_backed_up"
  echo 'local edit' > "$root/$cix_audio"
  echo 'own rules' > "$root/$cix_audio.pacsave-local.conf"
  echo 'own rules' > "$root/$cix_audio.pacsave.local.conf"
  upgrade_cix "$script" "$root" "$cix_moved"
  [[ -f $root/$cix_audio.pacsave-local.conf && -f $root/$cix_audio.pacsave.local.conf ]] ||
    { echo "FAIL: $recipe moves the user's own WirePlumber rules" >&2; exit 1; }

  # steamdeck-dsp's /etc/wireplumber is a symlink to its own configuration.
  root=$scratch/$recipe-cix-deck
  mkdir -p "$root/etc" "$root/deck/wireplumber.conf.d"
  echo 'deck rules' > "$root/deck/wireplumber.conf.d/${cix_audio##*/}"
  echo 'deck rules' > "$root/deck/wireplumber.conf.d/${cix_audio##*/}.pacsave"
  ln -s ../deck "$root/etc/wireplumber"
  upgrade_cix "$script" "$root" "$cix_moved"
  [[ -L $root/etc/wireplumber && ! -e $root/$cix_saved ]]
  [[ $(cat "$root/deck/wireplumber.conf.d"/*) == $'deck rules\ndeck rules' ]]
  echo "PASS: $recipe keeps local CIX audio edits through the move and leaves /etc/wireplumber to steamdeck-dsp"
done
