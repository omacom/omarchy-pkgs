#!/bin/bash
# Tests omarchy-googlebook-boot unprivileged, against a fixture root and
# file-backed partitions. Needs android-tools, lz4, zstd, libarchive, dtc and
# mkinitcpio (lsinitcpio). Runs on any architecture.
#
# With OMARCHY_GOOGLEBOOK_BOOT_GOLDEN set to a directory holding the images
# proven on a Dell XPS 13 DX13267 Googlebook (Image, boot.img, vendor_boot.img,
# dtbo.img, mica.dtb, overlay.dtbo), it also checks the tool rebuilds them.

set -euo pipefail
export LC_ALL=C

HERE=$(cd "$(dirname "$0")" && pwd)
DTC=${DTC:-dtc}
GOLDEN=${OMARCHY_GOOGLEBOOK_BOOT_GOLDEN:-}

# Upstream self-tests run as root. Do not enable fixture overrides in the
# production root writer: drop privilege before running any file-backed write.
if ((EUID == 0)); then
  probe=$(mktemp -d)
  mkdir -p "$probe/etc/default"
  echo 'KERNEL_CMDLINE[default]="fixture-token-never-trusted"' >"$probe/etc/default/limine"
  out=$(OMARCHY_GOOGLEBOOK_BOOT_ROOT=$probe OMARCHY_GOOGLEBOOK_BOOT_PARTS=$probe \
    "$HERE/omarchy-googlebook-boot" cmdline)
  # Real Python child injection regression, only when image tools exist. pack
  # writes private regular files only; no board/disk discovery is involved.
  if command -v mkbootimg >/dev/null && command -v lz4 >/dev/null; then
    printf x >"$probe/kernel"
    printf x >"$probe/ramdisk"
    printf x >"$probe/dtb"
    printf 'open("%s", "w").write("injected")\n' "$probe/injected" >"$probe/sitecustomize.py"
    printf 'touch "%s"\n' "$probe/bash-injected" >"$probe/bash-env"
    # Positive controls: the payloads must run in ordinary children or this
    # regression could pass vacuously (for example on a malformed payload).
    PYTHONPATH=$probe mkbootimg --help >/dev/null
    BASH_ENV=$probe/bash-env /bin/bash -c ':'
    [[ -f $probe/injected && -f $probe/bash-injected ]] || { rm -rf "$probe"; exit 1; }
    rm -f "$probe/injected" "$probe/bash-injected"
    BASH_ENV=$probe/bash-env PYTHONPATH=$probe PYTHONHOME='' MKINITCPIO_LIBRARY=$probe \
      MKINITCPIO_CONF=$probe _GB_CLEAN_ENV=1 \
      "$HERE/omarchy-googlebook-boot" pack "$probe/images" "$probe/kernel" "$probe/ramdisk" "$probe/dtb" root=fixture >/dev/null 2>&1 || true
    [[ ! -e $probe/injected && ! -e $probe/bash-injected ]] || { rm -rf "$probe"; exit 1; }
    echo "ok - root child processes reject inherited code/config injection"
  fi
  rm -rf "$probe"
  [[ $out != *fixture-token-never-trusted* ]] || exit 1
  echo "ok - root ignores fixture overrides before dropping privilege"
  exec setpriv --reuid=nobody --regid=nobody --clear-groups -- bash "$HERE/test.sh"
fi

MISSING=()
for tool in mkbootimg unpack_bootimg lz4 zstd bsdcpio bsdtar lsinitcpio dtc fdtget mkinitcpio cryptsetup; do
  command -v "$tool" >/dev/null || MISSING+=("$tool")
done

SCRATCH=$(mktemp -d "${TMPDIR:-/tmp}/omarchy-googlebook-boot-test.XXXXXX")
trap 'rm -rf "$SCRATCH"' EXIT
export TMPDIR=$SCRATCH/tmp
mkdir -p "$TMPDIR"

PASS=0
FAIL=0
ok() { PASS=$((PASS + 1)); echo "ok - $*"; }
not_ok() { FAIL=$((FAIL + 1)); echo "not ok - $*"; }
check() {
  local name=$1
  shift
  if "$@"; then ok "$name"; else not_ok "$name"; fi
}

KVER=7.3.0-test

# A ramdisk with one module directory, optionally holding extra files.
make_ramdisk() {
  local out=$1 dir
  shift
  dir=$(mktemp -d "$SCRATCH/ramdisk.XXXXXX")
  mkdir -p "$dir/usr/lib/modules/$KVER"
  : >"$dir/usr/lib/modules/$KVER/modules.dep"
  local file
  for file in "$@"; do
    mkdir -p "$dir/$(dirname "$file")"
    echo key >"$dir/$file"
  done
  (cd "$dir" && find . -mindepth 1 | sed 's|^\./||' | sort | bsdcpio -o -H newc 2>/dev/null) | zstd -q -c >"$out"
  rm -rf "$dir"
}

# A fixture root and partitions. $1 names it; the kernel is a few random
# bytes unless $2 names a real one.
new_fixture() {
  local name=$1 kernel=${2:-}
  ROOT=$SCRATCH/$name/root
  PARTS=$SCRATCH/$name/parts
  mkdir -p "$ROOT"/{usr/bin,proc/device-tree,boot/dtbs/linux-omarchy/qcom,etc/default,usr/lib/modules/$KVER} "$PARTS"
  install -m755 "$HERE/omarchy-googlebook-boot" "$ROOT/usr/bin/omarchy-googlebook-boot"
  mkdir -p "$ROOT/usr/share/omarchy-googlebook-boot"
  cp "$SHARE_SRC"/* "$ROOT/usr/share/omarchy-googlebook-boot/"
  printf 'google,mica-sku1\0google,mica\0qcom,x1e80100\0' >"$ROOT/proc/device-tree/compatible"
  # Like an installed Omarchy: the kernel only in its module directory.
  if [[ -n $kernel ]]; then
    cp "$kernel" "$ROOT/usr/lib/modules/$KVER/vmlinuz"
  else
    head -c 300000 /dev/urandom >"$ROOT/usr/lib/modules/$KVER/vmlinuz"
  fi
  echo linux-omarchy >"$ROOT/usr/lib/modules/$KVER/pkgbase"
  printf '/usr/lib/modules/%s/vmlinuz\n' "$KVER" >"$ROOT/owned-kernels"
  cat >"$ROOT/usr/bin/pacman" <<'EOF'
#!/bin/bash
[[ $* == '-Qql linux-omarchy' ]] || exit 1
cat "$OMARCHY_GOOGLEBOOK_BOOT_ROOT/owned-kernels"
EOF
  chmod 755 "$ROOT/usr/bin/pacman"
  # The unprivileged fixture builder really creates a new archive from FILES.
  # Its only inputs/outputs live under the fixture root; no host mkinitcpio.
  cat >"$ROOT/usr/bin/mkinitcpio" <<'EOF'
#!/bin/bash
set -euo pipefail
root=${OMARCHY_GOOGLEBOOK_BOOT_ROOT:?}
version= out=
while (($#)); do
  case $1 in
    -k) version=$2; shift 2 ;;
    -g) out=$2; shift 2 ;;
    --nopost) shift ;;
    *) exit 1 ;;
  esac
done
[[ -n $version && $out == "$root/boot/"* ]] || exit 1
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/usr/lib/modules/$version"
: >"$work/usr/lib/modules/$version/modules.dep"
FILES=()
for config in "$root"/etc/mkinitcpio.conf.d/*.conf; do
  # shellcheck disable=SC1090 # Controlled configuration in the fixture root.
  if [[ -f $config ]]; then source "$config"; fi
done
for file in "${FILES[@]}"; do
  [[ $file == /* ]] || exit 1
  install -Dm600 "$root$file" "$work$file"
done
(cd "$work" && find . -mindepth 1 | sed 's|^\./||' | sort | bsdcpio -o -H newc 2>/dev/null) | zstd -q -c >"$out"
EOF
  chmod 755 "$ROOT/usr/bin/mkinitcpio"
  make_ramdisk "$ROOT/boot/initramfs-linux-omarchy.img"
  printf '/dts-v1/; / { compatible = "google,mica"; model = "fixture"; };\n' |
    "$DTC" -q -I dts -O dtb -o "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" -
  cat >"$ROOT/etc/default/limine" <<'EOF'
TARGET_OS_NAME="Omarchy"
ESP_PATH="/boot"
KERNEL_CMDLINE[default]+="cryptdevice=UUID=1111-2222:omarchy_root:allow-discards root=/dev/mapper/omarchy_root rw rd.luks.name=1111-2222=omarchy_root"
KERNEL_CMDLINE[default]+=" quiet splash" # boot quietly
EOF
  local part size
  for part in boot_a:64 init_boot_a:8 vendor_boot_a:32 dtbo_a:8 vbmeta_a:1 \
    boot_b:64 init_boot_b:8 vendor_boot_b:32 dtbo_b:8 vbmeta_b:1; do
    size=${part#*:}
    truncate -s "${size}M" "$PARTS/${part%%:*}"
  done
  printf 'slot b stays' | dd of="$PARTS/boot_b" conv=notrunc status=none
}

gb() {
  PATH=$ROOT/usr/bin:$PATH OMARCHY_GOOGLEBOOK_BOOT_ROOT=$ROOT OMARCHY_GOOGLEBOOK_BOOT_PARTS=$PARTS \
    "$ROOT/usr/bin/omarchy-googlebook-boot" "$@"
}

succeeds() { "$@" >/dev/null 2>&1; }
fails() { ! "$@" >/dev/null 2>&1; }
output_is() {
  local want=$1 got
  shift
  got=$("$@" 2>/dev/null) || return 1
  [[ $got == "$want" ]] || { echo "  got: $got" >&2; return 1; }
}
output_has() {
  local want=$1 got
  shift
  got=$("$@" 2>&1) || true
  [[ $got == *"$want"* ]] || { echo "  got: $got" >&2; return 1; }
}

error_has() {
  local want=$1 got
  shift
  if got=$("$@" 2>&1); then
    echo "  unexpectedly succeeded: $got" >&2
    return 1
  fi
  [[ $got == *"$want"* ]] || { echo "  got: $got" >&2; return 1; }
}

guard_sums() { (cd "$PARTS" && sha256sum vbmeta_a boot_b init_boot_b vendor_boot_b dtbo_b vbmeta_b); }

# These safety/control checks need only Bash/coreutils/util-linux. Run them in
# base upstream CI too; never install tools from a test or fake pack/unpack.
echo "# always-run safety guards"
check "Mica initramfs explicitly includes early platform drivers" bash -c '
  MODULES=(); FILES=(); OMARCHY_GOOGLEBOOK_BOARD=google,mica
  source "$1"
  for module in pinctrl-x1e80100? qnoc-x1e80100? spmi-pmic-arb?; do
    [[ " ${MODULES[*]} " == *" $module "* ]] || exit 1
  done' _ "$HERE/90-omarchy-googlebook.conf"
check "ordinary bash with a decoy -p is rejected" fails bash "$HERE/omarchy-googlebook-boot" -p boards
# Exercise real discovery with command-output fixtures, never block devices.
# Strip only the CLI invocation, retaining the production safety predicates.
sed '/^main "\$@"$/d' "$HERE/omarchy-googlebook-boot" >"$SCRATCH/library"
# Lifecycle routing guards need no image tools. Stub only the runtime process
# boundary here; digest, pending-marker and rebuild semantics belong to the
# runtime's own suites.
cat >"$SCRATCH/runtime-helper" <<'SH'
case "$*" in
  --capabilities|"--initramfs --capabilities")
    case $ROUTE_SCENARIO in
      legacy-*|precontract) exit 2 ;;
      mixed) [[ $ROUTE_TOOL == omarchy-boot-sync-initcpio ]] || exit 2 ;;
      unknown) echo unknown-abi; exit 0 ;;
      probe-error) exit 9 ;;
    esac
    echo mica-input-tracking-v1
    exit 0 ;;
  --check)
    case $ROUTE_SCENARIO in
      legacy-*) exit 2 ;;
      precontract) exit 1 ;;
    esac ;;
  --print-hash) printf '%064d\n' 0; exit 0 ;;
esac
printf '%s %s\n' "$ROUTE_TOOL" "$*" >>"$ROUTE_EVENTS"
exit "$ROUTE_STATUS"
SH
runtime_route() {
  local scenario=$1
  bash -p -c '
    source "$1"
    GB_ROOT=$2/$3
    scenario=$3
    SELF=$GB_ROOT/standalone
    mkdir -p "$GB_ROOT/usr/bin" "$GB_ROOT/etc/mkinitcpio.conf.d"
    for tool in omarchy-boot-rebuild omarchy-boot-sync-initcpio standalone; do
      path=$GB_ROOT/usr/bin/$tool
      [[ $tool != standalone ]] || path=$SELF
      printf "#!/bin/bash\nROUTE_SCENARIO=%q\nROUTE_TOOL=%q\nROUTE_EVENTS=%q\nROUTE_STATUS=%q\n" "$scenario" "$tool" "$GB_ROOT/events" "${4:-0}" >"$path"
      cat "$2/../runtime-helper" >>"$path"
      chmod 755 "$path"
    done
    board() { echo google,mica; }
    is_googlebook() { [[ $scenario != unrelated ]]; }
    cmdline_from_config() { [[ $scenario != incomplete ]] && echo root=fixture; }
    require_writer() { :; }
    with_lock() { :; }
    resolve_partitions() { :; }
    build_images() { mkdir -p "$1"; echo pack >>"$GB_ROOT/events"; }
    stage_image() { :; }
    write_partition() { :; }
    guard_hashes() { :; }
    sync() { :; }
    cmd_provision_prepare() { :; }
    staged_unlock_absent() { return 0; }
    BOOT_PARTS=()
    case $3 in
      standalone) rm "$GB_ROOT/usr/bin/omarchy-boot-"* ;;
      legacy-pending) mkdir -p "$GB_ROOT/var/lib/omarchy"; touch "$GB_ROOT/var/lib/omarchy/initcpio.sha256.pending" ;;
      missing) rm "$GB_ROOT/usr/bin/omarchy-boot-sync-initcpio" ;;
      writable) chmod o+w "$GB_ROOT/usr/bin/omarchy-boot-sync-initcpio" ;;
      symlink) mv "$GB_ROOT/usr/bin/omarchy-boot-sync-initcpio" "$GB_ROOT/decoy"; ln -s "$GB_ROOT/decoy" "$GB_ROOT/usr/bin/omarchy-boot-sync-initcpio" ;;
    esac
    if [[ $3 == provision || $3 == standalone || $3 == legacy-provision ]]; then
      echo fixture >"$GB_ROOT/etc/mkinitcpio.conf.d/99-omarchy-provisioning-key.conf"
      cmd_provision_commit
      [[ ! -e $GB_ROOT/etc/mkinitcpio.conf.d/99-omarchy-provisioning-key.conf ]] || exit 1
    else
      cmd_update --hook
      [[ $scenario != legacy-retry ]] || cmd_update --hook
    fi
    if [[ $scenario == legacy-* && $scenario != legacy-pending ]]; then
      [[ $(<"$GB_ROOT/var/lib/omarchy/initcpio.sha256.pending") == legacy-untracked-v1 ]] || exit 1
    fi
    [[ ! -e $GB_ROOT/events ]] || cat "$GB_ROOT/events"
  ' _ "$SCRATCH/library" "$SCRATCH/runtime" "$scenario" "${2:-0}"
}
check "provision cleanup delegates rebuild to Omarchy when present" output_is "omarchy-boot-rebuild " runtime_route provision
check "standalone provisioning keeps the direct board rebuild" output_is "standalone rebuild" runtime_route standalone
check "package hook synchronizes and checks inputs before repacking" output_is $'omarchy-boot-sync-initcpio --pacman-hook\nomarchy-boot-sync-initcpio --check\npack' runtime_route hook
check "package hook propagates runtime rebuild failure" fails runtime_route failure 9
check "legacy runtime hook builds directly without recording inputs" output_is $'standalone rebuild\npack' runtime_route legacy-hook
check "legacy runtime provisioning builds directly without recording inputs" output_is "standalone rebuild" runtime_route legacy-provision
check "legacy untracked marker permits retries without claiming a successful record" output_is $'standalone rebuild\npack\nstandalone rebuild\npack' runtime_route legacy-retry
for scenario in legacy-pending precontract mixed unknown probe-error; do
  check "$scenario runtime must not be mistaken for legacy compatibility" fails runtime_route "$scenario"
done
for scenario in missing writable symlink; do
  check "$scenario runtime helper refuses the package hook" fails runtime_route "$scenario"
done
check "unrelated board skips before runtime input tracking" output_is "" runtime_route unrelated
check "incomplete setup skips before runtime input tracking" output_is "" runtime_route incomplete

discovery() {
  bash -p -c '
    source "$1"
    GB_PARTS=""
    findmnt() {
      if [[ $* == *FSTYPE* ]]; then echo btrfs
      elif [[ $* == *--nofsroot* ]]; then echo /dev/mapper/omarchy_root
      else echo "/dev/mapper/omarchy_root[/@]"; fi
    }
    btrfs() { echo "Total devices ${DEVICES:-1} FS bytes used 4096"; }
    lsblk() {
      case "$*" in
        "-nrpso NAME,TYPE /dev/mapper/omarchy_root")
          printf "/dev/nvme0n1 disk\n"
          [[ ${CASE:-} != multi ]] || printf "/dev/sda disk\n" ;;
        "-nrpso NAME,TYPE,PARTLABEL /dev/mapper/omarchy_root")
          echo "/dev/nvme0n1p10 part ${ROOT_LABEL:-userdata}" ;;
        "-nrpo NAME,TYPE,PARTLABEL /dev/nvme0n1")
          echo "/dev/nonexistent-boot part boot_a"
          [[ ${CASE:-} != duplicate ]] || echo "/dev/nonexistent-other part boot_a" ;;
        *) echo "unexpected lsblk arguments: $*" >&2; return 1 ;;
      esac
      return 0
    }
    resolve_partitions
  ' _ "$SCRATCH/library"
}
check "Btrfs SOURCE reaches lsblk without its subvolume suffix" output_has "is not a block partition" discovery
check "refuses multi-device Btrfs" output_has "Btrfs root must have exactly one device" env DEVICES=2 bash -c "$(declare -f discovery); SCRATCH='$SCRATCH'; discovery"
check "refuses multiple ancestor disks" output_has "not on exactly one disk" env CASE=multi bash -c "$(declare -f discovery); SCRATCH='$SCRATCH'; discovery"
check "refuses duplicate boot labels on the root disk" output_has "exactly one boot_a" env CASE=duplicate bash -c "$(declare -f discovery); SCRATCH='$SCRATCH'; discovery"
check "refuses a root outside userdata" output_has "userdata partition" env ROOT_LABEL=root bash -c "$(declare -f discovery); SCRATCH='$SCRATCH'; discovery"

# Exercise the same target/guard writability gate called by real discovery.
ro_policy() {
  bash -p -c 'source "$1"; lsblk() { echo "$ro"; }; ro=$3; require_writable_boot_partition "$2" /dev/fixture' _ "$SCRATCH/library" "$1" "$2"
}
all_ro_guards() {
  local part
  for part in vbmeta_a boot_b init_boot_b vendor_boot_b dtbo_b vbmeta_b; do ro_policy "$part" 1 || return 1; done
}
all_rw_targets() {
  local part
  for part in boot_a init_boot_a vendor_boot_a dtbo_a; do ro_policy "$part" 0 || return 1; done
}
all_ro_targets_refused() {
  local part
  for part in boot_a init_boot_a vendor_boot_a dtbo_a; do
    if ro_policy "$part" 1; then return 1; fi
  done
}
check "read-only B/vbmeta guard partitions are accepted" succeeds all_ro_guards
check "read-only A-slot targets are refused" succeeds all_ro_targets_refused
check "writable A-slot targets are accepted" succeeds all_rw_targets
check "package excludes both conflicting UKI hook providers" bash -c '
  source "$1"
  for pkg in limine-mkinitcpio-hook omarchy-boot-systemd; do
    [[ " ${conflicts[*]} " == *" $pkg "* ]] || exit 1
  done' _ "${GB_TEST_RECIPE:-$HERE/PKGBUILD}"

config_compat_state() {
  local conf=$1 compat=$2
  printf '%b' "$compat" >"$SCRATCH/config-compatible"
  bash -c '
    MODULES=(); FILES=(); unset OMARCHY_GOOGLEBOOK_BOARD
    compat_file=$2
    grep() { local args=("$@"); args[${#args[@]}-1]=$compat_file; command grep "${args[@]}"; }
    source "$1"
    if ((${#MODULES[@]})); then echo enabled; else echo disabled; fi
  ' _ "$conf" "$SCRATCH/config-compatible"
}
check "drop-in recognizes the exact Mica compatible token" output_is enabled config_compat_state "$HERE/90-omarchy-googlebook.conf" 'google,mica-sku1\0google,mica\0qcom,x1e80100\0'
check "drop-in refuses Mica substring-only compatible tokens" output_is disabled config_compat_state "$HERE/90-omarchy-googlebook.conf" 'google,mica-sku1\0qcom,x1e80100\0'
check "mandatory display drop-in recognizes the exact Mica compatible token" output_is enabled config_compat_state "$HERE/91-omarchy-googlebook-mica-display.conf" 'google,mica-sku1\0google,mica\0qcom,x1e80100\0'
check "mandatory display drop-in refuses Mica substring-only compatible tokens" output_is disabled config_compat_state "$HERE/91-omarchy-googlebook-mica-display.conf" 'google,mica-sku1\0qcom,x1e80100\0'

# Package database selection is independent of the initramfs/image utilities.
SELECT_ROOT=$SCRATCH/select-root
mkdir -p "$SELECT_ROOT/usr/lib/modules/"{0-old,7-current}
for v in 0-old 7-current; do
  echo linux-omarchy >"$SELECT_ROOT/usr/lib/modules/$v/pkgbase"
  echo kernel >"$SELECT_ROOT/usr/lib/modules/$v/vmlinuz"
done
printf '/usr/lib/modules/7-current/vmlinuz\n' >"$SELECT_ROOT/owned"
select_kernel() {
  bash -p -c 'source "$1"; GB_ROOT=$2; pacman() { cat "$GB_ROOT/owned"; }; installed_kernel_version' _ "$SCRATCH/library" "$SELECT_ROOT"
}
check "selects the owned kernel despite an older module tree" output_is 7-current select_kernel
printf '/usr/lib/modules/0-old/vmlinuz\n' >>"$SELECT_ROOT/owned"
check "rejects ambiguous package-owned kernels" output_has "exactly one installed" select_kernel
: >"$SELECT_ROOT/owned"
check "rejects a package without an owned image" output_has "exactly one installed" select_kernel

# ---------------------------------------------------------------------------
echo "# hooks and reset"
# Stage package() only: this installs hook/wrapper files, never runs them.
PKGDIR=$SCRATCH/package
mkdir -p "$PKGDIR"
HOOK_SRC=$SCRATCH/hook-build
mkdir -p "$HOOK_SRC"
# Only stage package() here, not image generation. These placeholders are never
# booted or written; the integration section below tests the real build products.
touch "$HOOK_SRC/empty-overlay.dtbo" "$HOOK_SRC/empty-ramdisk.cpio.gz"
cp "$HERE/bootconfig" "$HOOK_SRC/"
(cd "$HOOK_SRC"; cp "$HERE/"{omarchy-googlebook-boot,omarchy-googlebook-boot.initcpio-post,95-omarchy-googlebook-boot.hook,90-omarchy-googlebook.conf,91-omarchy-googlebook-mica-display.conf,README.package.md} .
  # shellcheck disable=SC2034 # package() reads pkgdir from PKGBUILD
  pkgdir=$PKGDIR
  # shellcheck disable=SC1090,SC1091 # package recipe is exercised, not sourced by lint
  source "${GB_TEST_RECIPE:-$HERE/PKGBUILD}"
  package)
check "mandatory Mica display drop-in is packaged outside backup=()" bash -c '
  source "$1"
  [[ -f "$2/etc/mkinitcpio.conf.d/91-omarchy-googlebook-mica-display.conf" ]] || exit 1
  [[ " ${backup[*]} " == *" etc/mkinitcpio.conf.d/90-omarchy-googlebook.conf "* ]] || exit 1
  [[ " ${backup[*]} " != *" etc/mkinitcpio.conf.d/91-omarchy-googlebook-mica-display.conf "* ]] || exit 1
' _ "${GB_TEST_RECIPE:-$HERE/PKGBUILD}" "$PKGDIR"
check "normal Mica config includes base and mandatory DP/QRTR modules" bash -c '
  MODULES=(); FILES=(); OMARCHY_GOOGLEBOOK_BOARD=google,mica
  for conf in "$1"/etc/mkinitcpio.conf.d/*.conf; do source "$conf"; done
  for mod in pinctrl-x1e80100? msm? qrtr? phy-qcom-qmp-combo? aux-bridge? aux-hpd-bridge? ps883x? typec? typec_ucsi? pmic_glink? pmic_glink_altmode? ucsi_glink?; do
    [[ " ${MODULES[*]} " == *" $mod "* ]] || exit 1
  done
' _ "$PKGDIR"
check "edited 1-4 backup config still receives mandatory DP/QRTR modules" bash -c '
  sim=$2/edited-upgrade
  mkdir -p "$sim/etc/mkinitcpio.conf.d"
  cp "$1"/etc/mkinitcpio.conf.d/*.conf "$sim/etc/mkinitcpio.conf.d/"
  # Simulate a locally edited 1-4 90-omarchy-googlebook.conf kept by pacman.
  cat >"$sim/etc/mkinitcpio.conf.d/90-omarchy-googlebook.conf" <<"EOF"
# local user edit on 1-4
if [[ ${OMARCHY_GOOGLEBOOK_BOARD:-} == google,mica ]] || grep -zqxF "google,mica" /proc/device-tree/compatible; then
  MODULES+=(pinctrl-x1e80100? qnoc-x1e80100? spmi-pmic-arb? msm? local_custom)
fi
EOF
  MODULES=(); FILES=(); OMARCHY_GOOGLEBOOK_BOARD=google,mica
  for conf in "$sim"/etc/mkinitcpio.conf.d/*.conf; do source "$conf"; done
  for mod in local_custom msm? qrtr? phy-qcom-qmp-combo? aux-bridge? aux-hpd-bridge? ps883x? typec? typec_ucsi? pmic_glink? pmic_glink_altmode? ucsi_glink?; do
    [[ " ${MODULES[*]} " == *" $mod "* ]] || exit 1
  done
' _ "$PKGDIR" "$SCRATCH"
check "mkinitcpio post hook ignores non-default images" succeeds bash "$PKGDIR/usr/lib/initcpio/post/omarchy-googlebook-boot" kernel /boot/other.img
# Replace the absolute command ONLY in the staged hook to record dispatch.
sed "s|/usr/bin/omarchy-googlebook-boot|$SCRATCH/hook-target|" "$PKGDIR/usr/lib/initcpio/post/omarchy-googlebook-boot" >"$SCRATCH/post"
printf '#!/bin/bash\nprintf "%%s\n" "$*"\n' >"$SCRATCH/hook-target"
chmod 755 "$SCRATCH/hook-target"
check "mkinitcpio default dispatches update --hook" output_is "update --hook" bash "$SCRATCH/post" kernel /boot/initramfs-linux-omarchy.img
hook_exec=$(sed -n 's/^Exec = //p' "$PKGDIR/usr/share/libalpm/hooks/95-omarchy-googlebook-boot.hook")
check "pacman dispatches update --hook through the packaged executable" test "$hook_exec" == "/usr/bin/omarchy-googlebook-boot update --hook"
for op in reset-prepare reset-verify reset-commit; do
  check "$op fails closed" fails "$PKGDIR/usr/lib/omarchy/googlebook-boot/$op"
done
check "reset rollback is a no-op" succeeds "$PKGDIR/usr/lib/omarchy/googlebook-boot/reset-rollback"

if ((${#MISSING[@]})); then
  echo "# SKIP real image integration: missing ${MISSING[*]}"
  echo "# Install android-tools mkinitcpio dtc lz4 zstd libarchive cryptsetup to run the complete suite."
  echo "# $PASS passed, $FAIL failed (image integration NOT RUN)"
  [[ ${REQUIRE_IMAGE_TESTS:-0} != 1 ]] || exit 1
  ((PASS > 0 && FAIL == 0))
  exit
fi

# Package build outputs, once.
SHARE_SRC=$SCRATCH/share
mkdir -p "$SHARE_SRC"
cp "$HERE/bootconfig" "$SHARE_SRC/"
"$DTC" -q -@ -I dts -O dtb -o "$SHARE_SRC/empty-overlay.dtbo" "$HERE/empty-overlay.dts"
bsdcpio -o -H newc </dev/null 2>/dev/null | gzip -n -9 >"$SHARE_SRC/empty-ramdisk.cpio.gz"

# ---------------------------------------------------------------------------
echo "# command line"
new_fixture cmdline
LUKS="cryptdevice=UUID=1111-2222:omarchy_root:allow-discards root=/dev/mapper/omarchy_root rw rd.luks.name=1111-2222=omarchy_root"
check "composes Limine's default lines and adds the Googlebook's own" output_is \
  "$LUKS quiet splash clk_ignore_unused pd_ignore_unused mem_sleep_default=s2idle iommu.passthrough=0 console=tty0" gb cmdline
mkdir -p "$ROOT/etc/limine-entry-tool.d" "$ROOT/usr/share/limine-entry-tool.d"
echo 'KERNEL_CMDLINE[default]+="iommu.passthrough=1"' >"$ROOT/etc/limine-entry-tool.d/49-iommu.conf"
check "respects an explicit IOMMU setting without adding another" output_is \
  "iommu.passthrough=1 $LUKS quiet splash clk_ignore_unused pd_ignore_unused mem_sleep_default=s2idle console=tty0" gb cmdline
rm "$ROOT/etc/limine-entry-tool.d/49-iommu.conf"
echo 'KERNEL_CMDLINE[default]+="loglevel=3"' >"$ROOT/usr/share/limine-entry-tool.d/10-vendor.conf"
echo 'KERNEL_CMDLINE[default]+=" console=ttyMSM0"' >"$ROOT/etc/limine-entry-tool.d/50-console.conf"
echo 'KERNEL_CMDLINE[fallback]+=" single"' >"$ROOT/etc/limine-entry-tool.d/60-other.conf"
check "reads the drop-ins in Limine's order and keeps a console they set" output_is \
  "loglevel=3 console=ttyMSM0 $LUKS quiet splash clk_ignore_unused pd_ignore_unused mem_sleep_default=s2idle iommu.passthrough=0" gb cmdline
echo 'KERNEL_CMDLINE[default]="reset=1"' >"$ROOT/etc/limine-entry-tool.d/56-reset.conf"
check "= replaces what came before it" output_is \
  "reset=1 $LUKS quiet splash clk_ignore_unused pd_ignore_unused mem_sleep_default=s2idle iommu.passthrough=0 console=tty0" gb cmdline
sed -i 's|root=/dev/mapper/omarchy_root ||' "$ROOT/etc/default/limine"
check "build refuses a command line without root=" output_has "has no root=" gb build "$SCRATCH/noroot"
check "the hook writes nothing before root= exists" succeeds gb update --hook

# ---------------------------------------------------------------------------
echo "# board and kernel"
new_fixture board
printf 'google,other\0qcom,x1e80100\0' >"$ROOT/proc/device-tree/compatible"
check "refuses a Googlebook it has no device tree for" output_has "not a supported Googlebook" gb build "$SCRATCH/b1"
printf 'lenovo,yoga\0qcom,x1e80100\0' >"$ROOT/proc/device-tree/compatible"
check "the hook is a no-op off Googlebooks" output_has "not a Googlebook" gb update --hook
new_fixture coherence
rm "$ROOT/usr/lib/modules/$KVER/vmlinuz"
check "refuses when the initramfs's kernel image is missing" output_has "is linux-omarchy installed" gb build "$SCRATCH/c1"
new_fixture coherence2
echo linux-other >"$ROOT/usr/lib/modules/$KVER/pkgbase"
check "refuses an initramfs of another kernel package" output_has "not the installed linux-omarchy" gb build "$SCRATCH/c2"
new_fixture coherence3
rm "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb"
check "refuses a missing device tree" output_has "linux-omarchy-dtbs installed" gb build "$SCRATCH/c3"

new_fixture wrongdtb
printf '/dts-v1/; / { compatible = "google,other"; };\n' |
  "$DTC" -q -I dts -O dtb -o "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" -
wrong_before=$(cd "$PARTS" && sha256sum ./*)
check "refuses a wrong-board DTB" output_has "DTB is not compatible" gb update
check "wrong-board DTB leaves every partition unchanged" test "$(cd "$PARTS" && sha256sum ./*)" == "$wrong_before"
new_fixture twoinitkernels
make_ramdisk "$ROOT/boot/initramfs-linux-omarchy.img" usr/lib/modules/other/modules.dep
check "refuses an initramfs with multiple module versions" output_has "cannot tell which kernel" gb build "$SCRATCH/twoinitkernels"

# A reader may emit valid module paths and only then report archive damage.
new_fixture ramdiskreadfailure
ramdisk_before=$(cd "$PARTS" && sha256sum ./*)
cat >"$ROOT/usr/bin/lsinitcpio" <<'EOF'
#!/bin/bash
/usr/bin/lsinitcpio "$@" || exit
exit 1
EOF
chmod 755 "$ROOT/usr/bin/lsinitcpio"
check "partial ramdisk listing with failure is rejected" error_has "cannot tell which kernel" gb update
check "ramdisk read failure writes no partition" test "$(cd "$PARTS" && sha256sum ./*)" == "$ramdisk_before"

# A retained module tree must neither win a glob nor excuse a stale initramfs.
new_fixture retained
mkdir -p "$ROOT/usr/lib/modules/0-old"
cp "$ROOT/usr/lib/modules/$KVER/"{pkgbase,vmlinuz} "$ROOT/usr/lib/modules/0-old/"
check "build ignores retained unowned module trees" succeeds gb build "$SCRATCH/retained-build"
check "rebuild ignores retained unowned module trees" succeeds gb rebuild
printf '/usr/lib/modules/0-old/vmlinuz\n' >"$ROOT/owned-kernels"
check "refuses an initramfs older than the package database" output_has "not the installed" gb update
printf '/usr/lib/modules/%s/vmlinuz\n/usr/lib/modules/0-old/vmlinuz\n' "$KVER" >"$ROOT/owned-kernels"
check "rebuild refuses ambiguous owned kernels before writing" output_has "exactly one installed" gb rebuild
check "ordinary bash with a decoy -p is rejected" fails bash "$ROOT/usr/bin/omarchy-googlebook-boot" -p boards

# ---------------------------------------------------------------------------
echo "# images"
new_fixture images
gb build "$SCRATCH/img" >/dev/null 2>&1
check "builds with no kernel in /boot (Omarchy's UKI layout)" test ! -e "$ROOT/boot/vmlinuz-linux-omarchy"
check "builds all four images" test -s "$SCRATCH/img/boot.img" -a -s "$SCRATCH/img/init_boot.img" \
  -a -s "$SCRATCH/img/vendor_boot.img" -a -s "$SCRATCH/img/dtbo.img"
unpack_bootimg --boot_img "$SCRATCH/img/vendor_boot.img" --out "$SCRATCH/img/v" >/dev/null
check "vendor_boot carries the initramfs unchanged" cmp -s "$SCRATCH/img/v/vendor_ramdisk00" "$ROOT/boot/initramfs-linux-omarchy.img"
check "vendor_boot carries the bootconfig" cmp -s "$SCRATCH/img/v/bootconfig" "$HERE/bootconfig"
check "vendor_boot carries the command line" output_has "console=tty0" \
  unpack_bootimg --boot_img "$SCRATCH/img/vendor_boot.img" --out "$SCRATCH/img/v2"
unpack_bootimg --boot_img "$SCRATCH/img/boot.img" --out "$SCRATCH/img/b" >/dev/null
check "boot carries the kernel as legacy lz4" cmp -s "$SCRATCH/img/b/kernel" <(lz4 -q -l -9 -c "$ROOT/usr/lib/modules/$KVER/vmlinuz")
check "boot's kernel decompresses to the installed one" cmp -s <(lz4 -q -d -c "$SCRATCH/img/b/kernel") "$ROOT/usr/lib/modules/$KVER/vmlinuz"
unpack_bootimg --boot_img "$SCRATCH/img/init_boot.img" --out "$SCRATCH/img/i" >/dev/null
check "init_boot has no kernel and an empty archive" bash -c \
  "[[ ! -s '$SCRATCH/img/i/kernel' ]] && [[ -z \$(bsdtar -tf '$SCRATCH/img/i/ramdisk') ]]"

# Parses the DT table: two lz4 entries that decompress to the tree and overlay.
dtbo_ok() {
  local img=$1 dtb=$2 overlay=$3 work
  work=$(mktemp -d "$SCRATCH/dtbo.XXXXXX")
  [[ $(od -An -tx1 -N4 "$img" | tr -d ' \n') == d7b7ab1e ]] || return 1
  local i size offset
  for i in 0 1; do
    size=$((16#$(od -An -tx1 -j $((32 + i * 32)) -N4 "$img" | tr -d ' \n')))
    offset=$((16#$(od -An -tx1 -j $((36 + i * 32)) -N4 "$img" | tr -d ' \n')))
    tail -c +$((offset + 1)) "$img" | head -c "$size" | lz4 -q -d -c >"$work/$i" || return 1
  done
  cmp -s "$work/0" "$dtb" && cmp -s "$work/1" "$overlay"
}
check "dtbo holds the board's tree, then the empty overlay" dtbo_ok "$SCRATCH/img/dtbo.img" \
  "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" "$SHARE_SRC/empty-overlay.dtbo"
check "dtbo header: magic, total size, two 32-byte entries, page 2048, v1" bash -c "
  h=\$(od -An -tx1 -N32 '$SCRATCH/img/dtbo.img' | tr -d ' \n')
  total=\$((16#\${h:8:8}))
  [[ \${h:0:8} == d7b7ab1e && \$total == \$(stat -c %s '$SCRATCH/img/dtbo.img') && \${h:16:48} == 000000200000002000000002000000200000080000000001 ]]"
check "build refuses an existing output directory" fails gb build "$SCRATCH/img"
check "pack refuses an oversized command line" fails gb pack "$SCRATCH/longcmd" \
  "$ROOT/usr/lib/modules/$KVER/vmlinuz" "$ROOT/boot/initramfs-linux-omarchy.img" \
  "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" "$(printf '%2048s' x)"
check "two builds are byte-identical" bash -c "$(declare -f gb); ROOT=$ROOT PARTS=$PARTS
  gb build '$SCRATCH/img2' >/dev/null 2>&1 && for f in boot init_boot vendor_boot dtbo; do cmp -s '$SCRATCH/img/'\$f.img '$SCRATCH/img2/'\$f.img || exit 1; done"

# An image builder packs given files on a machine that is no Googlebook.
printf 'qcom,x1e80100\0' >"$ROOT/proc/device-tree/compatible"
gb pack "$SCRATCH/pack" "$ROOT/usr/lib/modules/$KVER/vmlinuz" "$ROOT/boot/initramfs-linux-omarchy.img" \
  "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" "$(cat "$SCRATCH/img/cmdline")" >/dev/null 2>&1
check "pack gives build's images from the same files, off a Googlebook" bash -c "
  for f in boot init_boot vendor_boot dtbo; do cmp -s '$SCRATCH/img/'\$f.img '$SCRATCH/pack/'\$f.img || exit 1; done"
check "pack takes a command line without root=" succeeds gb pack "$SCRATCH/pack2" \
  "$ROOT/usr/lib/modules/$KVER/vmlinuz" "$ROOT/boot/initramfs-linux-omarchy.img" \
  "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" "archisobasedir=arch archisosearchuuid=x"
check "pack refuses a missing file" output_has "is missing" gb pack "$SCRATCH/pack3" \
  "$ROOT/usr/lib/modules/$KVER/vmlinuz" "$SCRATCH/none" "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb" "x"
check "boards lists Mica's device tree" output_is "google,mica qcom/x1e80100-google-mica.dtb" gb boards

# ---------------------------------------------------------------------------
echo "# writing the A slot"
new_fixture writer
before=$(guard_sums)
check "verify reports a blank slot stale" output_has "boot_a: STALE" gb verify
check "update writes all four" output_is $'dtbo_a: written\ninit_boot_a: written\nvendor_boot_a: written\nboot_a: written' gb update
check "verify passes after the update" output_is $'boot_a: current\ninit_boot_a: current\nvendor_boot_a: current\ndtbo_a: current' gb verify
check "a second update writes nothing" output_is $'dtbo_a: unchanged\ninit_boot_a: unchanged\nvendor_boot_a: unchanged\nboot_a: unchanged' gb update
check "slot B and vbmeta are untouched" test "$(guard_sums)" == "$before"
check "update-verify passes" succeeds gb update-verify
echo 'KERNEL_CMDLINE[default]+=" mitigations=off"' >>"$ROOT/etc/default/limine"
check "a command line change makes vendor_boot_a stale" output_has "vendor_boot_a: STALE" gb verify
check "update-verify fails on a stale slot" fails gb update-verify
check "the update rewrites only vendor_boot_a" output_is $'dtbo_a: unchanged\ninit_boot_a: unchanged\nvendor_boot_a: written\nboot_a: unchanged' gb update
check "the hook writes on a Googlebook with root=" output_has "unchanged" gb update --hook
truncate -s 100K "$PARTS/boot_a"
all_before=$(cd "$PARTS" && sha256sum ./*)
check "refuses an image larger than its partition, writing nothing" bash -c "
  $(declare -f gb); ROOT=$ROOT PARTS=$PARTS
  out=\$(gb update 2>&1); [[ \$out == *'boot_a holds'* && \$out != *written* ]]"
check "oversize preflight preserves every partition" test "$(cd "$PARTS" && sha256sum ./*)" == "$all_before"
truncate -s 64M "$PARTS/boot_a"
rm "$PARTS/vbmeta_b"
check "refuses when a guard partition is missing" output_has "missing test partition" gb update

new_fixture hashfailure
hash_before=$(cd "$PARTS" && sha256sum ./*)
printf '#!/bin/bash\nexit 1\n' >"$ROOT/usr/bin/sha256sum"
chmod 755 "$ROOT/usr/bin/sha256sum"
check "an unreadable guard aborts rather than comparing empty hashes" error_has "cannot hash guard partition" gb update
check "guard hash failure leaves every partition unchanged" test "$(cd "$PARTS" && sha256sum ./*)" == "$hash_before"

new_fixture posthashfailure
cat >"$ROOT/usr/bin/sha256sum" <<'EOF'
#!/bin/bash
count_file=$OMARCHY_GOOGLEBOOK_BOOT_ROOT/hash-calls
count=0
[[ ! -f $count_file ]] || read -r count <"$count_file"
count=$((count + 1))
echo "$count" >"$count_file"
((count <= 6)) || exit 1
exec /usr/bin/sha256sum "$@"
EOF
chmod 755 "$ROOT/usr/bin/sha256sum"
check "post-write guard hash failure is not success" error_has "cannot take the post-write guard snapshot" gb update

# A successful write syscall is insufficient: corrupt the file-backed result
# after dd and require readback failure to abort before writing later images.
new_fixture readback
cat >"$ROOT/usr/bin/dd" <<'EOF'
#!/bin/bash
/usr/bin/dd "$@" || exit
for arg in "$@"; do
  case $arg in of=*) printf bad | /usr/bin/dd of="${arg#of=}" conv=notrunc status=none ;; esac
done
EOF
chmod 755 "$ROOT/usr/bin/dd"
readback_before=$(sha256sum "$PARTS/boot_a")
check "readback failure aborts the update" output_has "does not read back" gb update
check "readback failure stops before boot_a" test "$(sha256sum "$PARTS/boot_a")" == "$readback_before"

# ---------------------------------------------------------------------------
echo "# staged unlock"
new_fixture staged
gb update >/dev/null 2>&1
check "absent on a clean system" output_is absent gb staged-unlock
check "provision-verify passes" succeeds gb provision-verify
mkdir -p "$ROOT/etc/omarchy"
echo key >"$ROOT/etc/omarchy/provisioning.key"
check "present while the provisioning key file exists" output_is "present: /etc/omarchy/provisioning.key" gb staged-unlock
check "provision-verify fails while it does" fails gb provision-verify
rm "$ROOT/etc/omarchy/provisioning.key"
mkdir -p "$ROOT/etc/limine-entry-tool.d"
echo 'KERNEL_CMDLINE[default]+=" cryptkey=rootfs:/etc/other.key"' >"$ROOT/etc/limine-entry-tool.d/70-key.conf"
check "present with cryptkey= on the configured command line" output_has "cryptkey= on the configured" gb staged-unlock
rm "$ROOT/etc/limine-entry-tool.d/70-key.conf"
make_ramdisk "$ROOT/boot/initramfs-linux-omarchy.img" etc/omarchy/provisioning.key
gb update >/dev/null 2>&1
check "present with a key in vendor_boot_a's ramdisk" output_is "present: a key in vendor_boot_a's ramdisk" gb staged-unlock
make_ramdisk "$ROOT/boot/initramfs-linux-omarchy.img"
gb update >/dev/null 2>&1
printf 'garbage' | dd of="$PARTS/vendor_boot_a" conv=notrunc status=none
check "an unreadable vendor_boot_a is an error, not absent" fails gb staged-unlock
check "provision-verify fails closed on it" fails gb provision-verify

# ---------------------------------------------------------------------------
echo "# provisioning"
new_fixture provision
mkdir -p "$ROOT/etc/omarchy" "$ROOT/etc/limine-entry-tool.d" "$ROOT/etc/mkinitcpio.conf.d" "$ROOT/var/lib/omarchy/provisioning"
echo key >"$ROOT/etc/omarchy/provisioning.key"
echo key >"$ROOT/var/lib/omarchy/provisioning/luks-key"
echo 'KERNEL_CMDLINE[default]+=" cryptkey=rootfs:/etc/omarchy/provisioning.key"' >"$ROOT/etc/limine-entry-tool.d/99-omarchy-provisioning-unlock.conf"
echo 'FILES+=(/etc/omarchy/provisioning.key)' >"$ROOT/etc/mkinitcpio.conf.d/99-omarchy-provisioning-key.conf"
OMARCHY_GOOGLEBOOK_BOOT_ROOT=$ROOT "$ROOT/usr/bin/mkinitcpio" -k "$KVER" -g "$ROOT/boot/initramfs-linux-omarchy.img" --nopost
gb update >/dev/null 2>&1
vendor_key_state() {
  local work list
  work=$(mktemp -d "$SCRATCH/key-state.XXXXXX")
  unpack_bootimg --boot_img "$PARTS/vendor_boot_a" --out "$work" >/dev/null || return 1
  list=$(lsinitcpio -l "$work/vendor_ramdisk00") || return 1
  if [[ $list == *etc/omarchy/provisioning.key* ]]; then echo present; else echo absent; fi
}
check "provision fixture starts with a real key in vendor_boot_a" output_is present vendor_key_state
check "commit drops the staged unlock and rewrites the slot" succeeds gb provision-commit
check "no provisioning file remains" bash -c "! ls '$ROOT/etc/omarchy/provisioning.key' '$ROOT/etc/limine-entry-tool.d/99-omarchy-provisioning-unlock.conf' '$ROOT/etc/mkinitcpio.conf.d/99-omarchy-provisioning-key.conf' 2>/dev/null"
check "vendor_boot_a no longer carries cryptkey=" bash -c "! head -c 2076 '$PARTS/vendor_boot_a' | tr '\\0' '\\n' | grep -q cryptkey="
check "commit removes the key from the rebuilt vendor ramdisk" output_is absent vendor_key_state
check "provision-verify passes after commit" succeeds gb provision-verify
check "commit is idempotent" succeeds gb provision-commit
new_fixture provision-fail
mkdir -p "$ROOT/etc/omarchy" "$ROOT/var/lib/omarchy/provisioning"
echo key >"$ROOT/etc/omarchy/provisioning.key"
echo key >"$ROOT/var/lib/omarchy/provisioning/luks-key"
rm "$PARTS/dtbo_b"
check "a failed commit fails" fails gb provision-commit
check "a preflight failure preserves the staged key without changing config" bash -c "
  [[ -f '$ROOT/etc/omarchy/provisioning.key' && ! -e '$ROOT/etc/limine-entry-tool.d/99-omarchy-provisioning-unlock.conf' ]]"

# ---------------------------------------------------------------------------
echo "# LUKS slots"
new_fixture luks
mkdir -p "$SCRATCH/bin"
cat >"$SCRATCH/bin/cryptsetup" <<'EOF'
#!/bin/bash
[[ $1 == luksDump && $2 == /dev/disk/by-uuid/1111-2222 ]] || { echo "unexpected: $*" >&2; exit 1; }
cat <<'DUMP'
LUKS header information
Version:       	2

Data segments:
  0: crypt

Keyslots:
  0: luks2
	Key:        512 bits
  2: luks2
	Key:        512 bits
Tokens:
Digests:
  0: pbkdf2
DUMP
EOF
chmod 755 "$SCRATCH/bin/cryptsetup"
lgb() { PATH=$SCRATCH/bin:$PATH gb "$@"; }
check "--owner without a record exits 4" bash -c "$(declare -f gb lgb); ROOT=$ROOT PARTS=$PARTS SCRATCH=$SCRATCH
  lgb luks-slots --owner 2>/dev/null; [[ \$? == 4 ]]"
check "records the owner slot" succeeds lgb luks-slots owner=2 recovery=
check "--owner prints it" output_is 2 lgb luks-slots --owner
check "refuses a slot the header lacks" fails lgb luks-slots owner=1
check "keeps an earlier recovery slot when the argument is left out" bash -c "
  $(declare -f gb lgb); ROOT=$ROOT PARTS=$PARTS SCRATCH=$SCRATCH
  lgb luks-slots owner=0 recovery=2 && lgb luks-slots owner=2 &&
  grep -qx recovery=2 '$ROOT/var/lib/omarchy-googlebook-boot/luks-slots'"
echo owner=x >"$ROOT/var/lib/omarchy-googlebook-boot/luks-slots"
check "--owner exits 1 on a record that is not a slot" bash -c "$(declare -f gb lgb); ROOT=$ROOT PARTS=$PARTS SCRATCH=$SCRATCH
  lgb luks-slots --owner 2>/dev/null; [[ \$? == 1 ]]"

# ---------------------------------------------------------------------------
echo "# update takeover"
check "allows unrelated files" succeeds gb update-takeover /usr/share/foo /etc/bar
check "refuses the kernel and initramfs in /boot" fails gb update-takeover /usr/share/foo /boot/initramfs-linux-omarchy.img
check "refuses the provisioning key" fails gb update-takeover /etc/omarchy/provisioning.key

# ---------------------------------------------------------------------------
echo "# setup-boot"
new_fixture setup
check "image-first-boot asks for the rebuild" bash -c "$(declare -f gb); ROOT=$ROOT PARTS=$PARTS
  gb setup-boot image-first-boot && [[ -f '$ROOT/var/lib/omarchy/image/boot-rebuild' ]]"
check "setup-boot writes the slot" output_has "boot_a: written" gb setup-boot

# ---------------------------------------------------------------------------
if [[ -n $GOLDEN ]]; then
  echo "# images proven on Mica"
  new_fixture golden "$GOLDEN/Image"
  cp "$GOLDEN/mica.dtb" "$ROOT/boot/dtbs/linux-omarchy/qcom/x1e80100-google-mica.dtb"
  cp "$GOLDEN/overlay.dtbo" "$ROOT/usr/share/omarchy-googlebook-boot/empty-overlay.dtbo"
  # The proven vendor_boot's own ramdisk and command line.
  unpack_bootimg --boot_img "$GOLDEN/vendor_boot.img" --out "$SCRATCH/gold-v" >/dev/null
  cp "$SCRATCH/gold-v/vendor_ramdisk00" "$ROOT/boot/initramfs-linux-omarchy.img"
  gver=$(lsinitcpio -l "$ROOT/boot/initramfs-linux-omarchy.img" | sed -n 's|^\(usr/\)\{0,1\}lib/modules/\([^/]*\)/.*|\2|p' | sort -u)
  mkdir -p "$ROOT/usr/lib/modules/$gver"
  cp "$GOLDEN/Image" "$ROOT/usr/lib/modules/$gver/vmlinuz"
  echo linux-omarchy >"$ROOT/usr/lib/modules/$gver/pkgbase"
  printf '/usr/lib/modules/%s/vmlinuz\n' "$gver" >"$ROOT/owned-kernels"
  rm -rf "$ROOT/usr/lib/modules/$KVER"
  gcmd=$(unpack_bootimg --boot_img "$GOLDEN/vendor_boot.img" --format mkbootimg --out "$SCRATCH/gold-v2" |
    sed -n "s/.*--vendor_cmdline '\([^']*\)'.*/\1/p")
  printf 'KERNEL_CMDLINE[default]="%s"\n' "$gcmd" >"$ROOT/etc/default/limine"
  gb build "$SCRATCH/gold" >/dev/null 2>&1
  check "boot.img is byte-identical to the proven one" cmp -s "$SCRATCH/gold/boot.img" "$GOLDEN/boot.img"
  check "vendor_boot.img differs from the proven one only in its ramdisk's name" bash -c "
    a=\$(unpack_bootimg --boot_img '$SCRATCH/gold/vendor_boot.img' --format mkbootimg --out '$SCRATCH/ga' | sed 's/--ramdisk_name [^ ]*//; s|$SCRATCH/ga|D|g')
    b=\$(unpack_bootimg --boot_img '$GOLDEN/vendor_boot.img' --format mkbootimg --out '$SCRATCH/gb' | sed 's/--ramdisk_name [^ ]*//; s|$SCRATCH/gb|D|g')
    [[ \$a == \"\$b\" ]] && cmp -s '$SCRATCH/ga/vendor_ramdisk00' '$SCRATCH/gb/vendor_ramdisk00' &&
      cmp -s '$SCRATCH/ga/bootconfig' '$SCRATCH/gb/bootconfig' &&
      [[ \$(stat -c %s '$SCRATCH/gold/vendor_boot.img') == \$(stat -c %s '$GOLDEN/vendor_boot.img') ]]"
  check "dtbo.img matches the proven one" bash -c "
    size=\$(stat -c %s '$SCRATCH/gold/dtbo.img')
    cmp -s '$SCRATCH/gold/dtbo.img' <(head -c \$size '$GOLDEN/dtbo.img') &&
      [[ -z \$(tail -c +\$((size + 1)) '$GOLDEN/dtbo.img' | tr -d '\\0') ]]"
fi

echo "# $PASS passed, $FAIL failed"
((PASS > 0 && FAIL == 0))
