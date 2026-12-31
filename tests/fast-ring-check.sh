#!/bin/bash
# Self-test for the parts of helpers/fast-ring-check.sh that decide, from
# `ldd -r` and NEEDED output, whether a binary runs on an older channel.
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
source "$ROOT/helpers/fast-ring-check.sh"
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; exit 1; }

LDD=$(cat <<'OUT'
	linux-vdso.so.1 (0x00007ffd)
	libavcodec.so.62 => not found
	libc.so.6 => /usr/lib/libc.so.6 (0x00007f)
/usr/bin/app: /usr/lib/libc.so.6: version `GLIBC_2.43' not found (required by /usr/bin/app)
undefined symbol: _ZN7QWidget4showEv, version Qt_6	(/usr/bin/app)
undefined symbol: nautilus_menu_item_new	(/usr/lib/ext.so)
OUT
)

out=$(ldd_problems strict <<<"$LDD")
[[ $(wc -l <<<"$out") -eq 4 ]] && pass "an executable fails on every unresolved library or symbol" || fail "executable: $out"
[[ $out == *"libavcodec.so.62 => not found"* ]] && pass "a missing soname is reported" || fail "soname: $out"
[[ $out == *"GLIBC_2.43"* ]] && pass "a missing symbol version is reported" || fail "version: $out"

out=$(ldd_problems plugin <<<"$LDD")
[[ $(wc -l <<<"$out") -eq 3 && $out != *nautilus_menu_item_new* ]] \
  && pass "a plugin's unversioned host symbols are not problems" || fail "shared: $out"

[[ -z $(ldd_problems strict <<<$'\tlibc.so.6 => /usr/lib/libc.so.6 (0x1)') ]] \
  && pass "a fully resolved binary has no problems" || fail "clean binary reported"

[[ $(elf_kind /usr/bin/app "  INTERP  0x318") == strict ]] \
  && pass "an executable is checked strictly" || fail "executable kind"
[[ $(elf_kind /usr/lib/libexample.so.1 "") == strict ]] \
  && pass "a library other programs link is checked strictly" || fail "library kind"
[[ $(elf_kind /usr/lib/nautilus/extensions-4/libext.so "") == plugin ]] \
  && pass "a shared object in a subdirectory is treated as a plugin" || fail "plugin kind"

[[ -z $(inspect_files </dev/null) ]] && pass "a package with no files has no problems" || fail "empty package"
[[ $(printf '%s\n' /usr/lib/python3.14/site-packages/x.py | inspect_files) == rule$'\t'/usr/lib/python3.14/site-packages/x.py$'\t'* ]] \
  && pass "a Python module breaks the fast ring's rule" || fail "Python module accepted"
[[ -z $(printf '%s\n' /usr/bin/bash | inspect_files) ]] && pass "a working binary has no problems" || fail "bash reported"
# A promotion only refuses a Python module whose Python the channel lacks,
# once per version, and still checks its files like any other.
out=$(printf '%s\n' /usr/lib/python3.99/site-packages/x.py /usr/lib/python3.99/site-packages/y.py | PROMOTION=1 inspect_files)
[[ $out == link$'\t'/usr/lib/python3.99$'\t'*"no Python 3.99" && $(wc -l <<<"$out") -eq 1 ]] \
  && pass "a promotion refuses a module for a Python the channel lacks, once" || fail "missing Python: $out"
for python in /usr/bin/python3.[0-9]*; do
  [[ -x $python && $python =~ python(3\.[0-9]+)$ ]] || continue
  [[ -z $(printf '%s\n' "/usr/lib/python${BASH_REMATCH[1]}/site-packages/x.py" | PROMOTION=1 inspect_files) ]] \
    && pass "a promotion keeps a module for the channel's own Python" || fail "Python ${BASH_REMATCH[1]} module refused"
  break
done
ldd() { echo "	not a dynamic executable"; return 1; }
out=$(printf '%s\n' /usr/bin/bash | inspect_files) && [[ -z $out ]] \
  && pass "an ELF glibc cannot load (a musl prebuild) does not abort the check" || fail "ldd failure aborted: $out"
unset -f ldd
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
# A synthetic ELF linked against a nonexistent Qt6 soname version so the Qt6
# rule and link check run deterministically whether or not qt6-base is installed.
gcc -shared -Wl,-soname,libQt6Core.so.999 -x c /dev/null -o "$T/libQt6Core.so.999"
gcc -shared -Wl,--no-as-needed -Wl,-rpath,'$ORIGIN' "$T/libQt6Core.so.999" -o "$T/libqt-test.so"
out=$(printf '%s\n' "$T/libqt-test.so" | COMPILED=0 inspect_files) && [[ -z $out ]] \
  && pass "a vendor's Qt-linked library is only link-checked" || fail "vendor Qt flagged: $out"
out=$(printf '%s\n' "$T/libqt-test.so" | COMPILED=1 inspect_files) && [[ $out == rule$'\t'*libQt6Core* ]] \
  && pass "a Qt-linked library compiled here breaks the rule" || fail "compiled Qt accepted: $out"
rm "$T/libQt6Core.so.999"
out=$(printf '%s\n' "$T/libqt-test.so" | COMPILED=0 inspect_files) && [[ $out == link$'\t'*libQt6Core.so.999* ]] \
  && pass "a vendor's Qt-linked library still fails link checks when Qt is missing" || fail "missing vendor Qt accepted: $out"
# split_db: the planned entries move from the channel's database to the
# promoted one, so nothing can resolve to a version the promotion replaces.
mkdir -p "$T/chan/keep-1-1" "$T/chan/moved-1-1" "$T/from/moved-1-2" "$T/from/new-1-1" "$T/from/other-1-9"
for e in chan/keep-1-1 chan/moved-1-1 from/moved-1-2 from/new-1-1 from/other-1-9; do
  n=${e#*/}
  printf '%%NAME%%\n%s\n' "${n%-*-*}" > "$T/$e/desc"
done
(cd "$T/chan" && bsdtar -czf "$T/chan.db" -- *)
(cd "$T/from" && bsdtar -czf "$T/from.db" -- *)
split_db "$T/chan.db" "$T/from.db" "$T/promoted.db" moved new
[[ $(bsdtar -tf "$T/promoted.db" | grep '/$' | sort | tr '\n' ' ') == "moved-1-2/ new-1-1/ " \
  && $(bsdtar -tf "$T/chan.db" | grep '/$' | sort | tr '\n' ' ') == "keep-1-1/ " \
  && -z $(bsdtar -tf "$T/promoted.db" | grep '^\./') ]] \
  && pass "the planned entries move to the promoted repository; the rest stay" || fail "split: $(bsdtar -tf "$T/promoted.db" | tr '\n' ' ') / $(bsdtar -tf "$T/chan.db" | tr '\n' ' ')"
cp "$T/chan.db" "$T/chan-before.db"
! split_db "$T/chan.db" "$T/from.db" "$T/missing.db" missing 2>/dev/null && cmp -s "$T/chan.db" "$T/chan-before.db" \
  && pass "a package the source does not have refuses and leaves the channel alone" || fail "split of a missing package"
rm -rf "$T/only" && mkdir -p "$T/only/keep-1-1" && printf '%%NAME%%\nkeep\n' > "$T/only/keep-1-1/desc"
(cd "$T/only" && bsdtar -czf "$T/only.db" -- *)
mkdir -p "$T/from2/keep-1-2" && printf '%%NAME%%\nkeep\n' > "$T/from2/keep-1-2/desc"
(cd "$T/from2" && bsdtar -czf "$T/from2.db" -- *)
split_db "$T/only.db" "$T/from2.db" "$T/promoted2.db" keep && [[ -z $(bsdtar -tf "$T/only.db") ]] \
  && pass "a channel left with no entries gets an empty database" || fail "emptied channel"
bsdtar -czf "$T/empty.db" -T /dev/null
split_db "$T/empty.db" "$T/from2.db" "$T/promoted3.db" keep \
  && [[ $(bsdtar -tf "$T/promoted3.db" | grep '/$') == "keep-1-2/" && -z $(bsdtar -tf "$T/empty.db") ]] \
  && pass "an existing empty channel database splits without error" || fail "empty channel db"

# prepare_view: first promotion (destination 404), normal promotion (200), and
# refusal on server error or missing source.
mkdir -p "$T/view/sync"
printf '[core]\n' > "$T/view/pacman.conf"
prepare() {
  echo "$*" > "$T/view/prepare.args"
  if [[ ${3:-} != --no-omarchy ]]; then
    sed -i '/^\[core\]$/i [omarchy]\nServer = stub\n' "$PACMAN_CONF"
  fi
}
curl() {
  local out="" write="" url=""
  while [[ $# -gt 0 ]]; do
    case $1 in
      -o) out=$2; shift 2 ;;
      -w) write=$2; shift 2 ;;
      -*) shift ;;
      *) url=$1; shift ;;
    esac
  done
  case $url in
    */rc/x86_64/omarchy.db*)
      if [[ $STUB_DEST_CODE == 200 ]]; then cp "$T/chan.db" "$out"; fi
      [[ -n $write ]] && printf '%s' "$STUB_DEST_CODE"
      return "${STUB_DEST_RC:-0}"
      ;;
    */edge/x86_64/omarchy.db*)
      if [[ $STUB_SRC_CODE == 200 ]]; then cp "$T/from.db" "$out"; fi
      if [[ -n $write ]]; then printf '%s' "$STUB_SRC_CODE"; else [[ $STUB_SRC_CODE == 200 ]]; fi
      ;;
  esac
}
PACMAN_CONF="$T/view/pacman.conf" PACMAN_SYNC="$T/view/sync" STUB_DEST_CODE=404 STUB_SRC_CODE=200 \
  prepare_view rc edge x86_64 moved new
[[ $(< "$T/view/prepare.args") == "rc x86_64 --no-omarchy" \
  && ! -e "$T/view/sync/omarchy.db" \
  && $(bsdtar -tf "$T/view/sync/promoted.db" | grep '/$' | sort | tr '\n' ' ') == "moved-1-2/ new-1-1/ " \
  && $(awk '/^\[(promoted|core)\]$/ { print }' "$T/view/pacman.conf" | tr '\n' ' ') == "[promoted] [core] " ]] \
  && ! grep -q '^\[omarchy\]$' "$T/view/pacman.conf" \
  && pass "a first promotion with no destination database prepares an empty view" || fail "first promotion view"
printf '[core]\n' > "$T/view/pacman.conf"
rm -f "$T/view/sync"/*
! PACMAN_CONF="$T/view/pacman.conf" PACMAN_SYNC="$T/view/sync" STUB_DEST_CODE=503 STUB_SRC_CODE=200 \
  prepare_view rc edge x86_64 moved 2>/dev/null \
  && pass "prepare_view refuses a destination server error" || fail "destination 503 accepted"
! PACMAN_CONF="$T/view/pacman.conf" PACMAN_SYNC="$T/view/sync" STUB_DEST_CODE=200 STUB_DEST_RC=18 STUB_SRC_CODE=200 \
  prepare_view rc edge x86_64 moved 2>/dev/null \
  && pass "prepare_view refuses a partial destination download" || fail "partial 200 accepted"
! PACMAN_CONF="$T/view/pacman.conf" PACMAN_SYNC="$T/view/sync" STUB_DEST_CODE=404 STUB_DEST_RC=18 STUB_SRC_CODE=200 \
  prepare_view rc edge x86_64 moved 2>/dev/null \
  && pass "prepare_view refuses a failed 404 probe" || fail "failed 404 accepted"
! PACMAN_CONF="$T/view/pacman.conf" PACMAN_SYNC="$T/view/sync" STUB_DEST_CODE=200 STUB_SRC_CODE=404 \
  prepare_view rc edge x86_64 moved 2>/dev/null \
  && pass "prepare_view refuses a missing source database" || fail "source 404 accepted"
printf '[core]\n' > "$T/view/pacman.conf"
rm -f "$T/view/sync"/*
PACMAN_CONF="$T/view/pacman.conf" PACMAN_SYNC="$T/view/sync" STUB_DEST_CODE=200 STUB_SRC_CODE=200 \
  prepare_view rc edge x86_64 moved new
[[ $(< "$T/view/prepare.args") == "rc x86_64" \
  && $(bsdtar -tf "$T/view/sync/omarchy.db" | grep '/$' | tr '\n' ' ') == "keep-1-1/ " \
  && $(awk '/^\[(promoted|omarchy|core)\]$/ { print }' "$T/view/pacman.conf" | tr '\n' ' ') == "[promoted] [omarchy] [core] " ]] \
  && pass "an existing destination splits [promoted] ahead of [omarchy]" || fail "existing destination view"
unset -f prepare curl
tab=$'\t'
cat > "$T/edge" <<OUT
link${tab}/usr/lib/app/libtrace.so${tab}liblttng-ust.so.0 => not found
OUT
cat > "$T/stable" <<OUT
link${tab}/usr/lib/app/libtrace.so${tab}liblttng-ust.so.0 => not found
link${tab}/usr/bin/app${tab}libavcodec.so.62 => not found
rule${tab}/usr/bin/qtapp${tab}links libQt6Core.so.6, which needs rebuilds the fast ring cannot give it
OUT
out=$(channel_failures "$T/edge" "$T/stable")
[[ $out != *liblttng* ]] && pass "a problem edge shares is not the channel's" || fail "shared problem blocked: $out"
[[ $out == *libavcodec.so.62* ]] && pass "a library only edge has blocks the channel" || fail "channel-only problem passed: $out"
[[ $out == *libQt6Core* ]] && pass "a rule problem blocks wherever it happens" || fail "rule problem passed: $out"
: > "$T/clean-edge"
[[ $(channel_failures "$T/clean-edge" "$T/stable" | wc -l) -eq 3 ]] \
  && pass "every channel problem counts when edge has none" || fail "clean edge hid problems"
[[ $(bundled_dir /opt/a/bin/app /opt/b/lib /opt/a/lib) == /opt/a/lib ]] \
  && pass "a binary gets its own bundled copy of a library" || fail "bundled copy from another app"
[[ $(bundled_dir /opt/app/bin/tool /opt/app/bin/assets/legacy/lib /opt/app/bin) == /opt/app/bin ]] \
  && pass "the copy beside the binary beats a deeper one" || fail "deeper bundled copy chosen"
[[ $(channel_failures "$T/stable" "$T/stable") == rule* ]] \
  && pass "rule problems survive comparing a file with itself" || fail "same-file comparison hid rules"
# The fallback for a dependency no channel has still installs the others,
# so their libraries are inspected rather than missing on every channel.
mkdir -p "$T/pkg"
printf '%s\n' 'pkgname = yaru-gtk-theme' 'depend = gtk-engine-murrine' 'depend = gtk3>=3.24' \
  'depend = yaru-icon-theme' 'depend = glib2' > "$T/pkg/.PKGINFO"
bsdtar -cf "$T/a.pkg.tar" -C "$T/pkg" .PKGINFO
printf '%s\n' 'pkgname = yaru-icon-theme' 'provides = yaru-icons=1' 'depend = hicolor-icon-theme' > "$T/pkg/.PKGINFO"
bsdtar -cf "$T/b.pkg.tar" -C "$T/pkg" .PKGINFO
pacman() { local a; for a in "$@"; do [[ $a == -* || $a == 4 ]] || echo "$a"; done > "$T/installed"; }
install_resolvable_dependencies 'Enter a number (default=1): warning: cannot resolve "gtk-engine-murrine", a dependency of "yaru-gtk-theme"' "$T/a.pkg.tar" "$T/b.pkg.tar"
unset -f pacman
[[ $(sort "$T/installed" | tr '\n' ' ') == "glib2 gtk3>=3.24 hicolor-icon-theme " ]] \
  && pass "the resolvable dependencies are installed, minus the missing one and the set's own" || fail "installed: $(tr '\n' ' ' < "$T/installed")"
cp "$T/stable" "$T/edge2"
[[ $(channel_failures "$T/edge2" "$T/stable") == rule* ]] && pass "rule problems block even when edge has them" || fail "rule problem excused by edge"

out=$(printf '%s\n' libQt6Core.so.6 libpython3.14.so.1.0 libQt5Gui.so.5 libgtk-4.so.1 libc.so.6 | rebuild_sonames)
[[ $out == $'libQt6Core.so.6\nlibpython3.14.so.1.0\nlibQt5Gui.so.5' ]] \
  && pass "Qt and libpython are the sonames that need rebuilds" || fail "rebuild sonames: $out"

[[ $(channel_mirror stable x86_64) == 'https://stable-mirror.omarchy.org/$repo/os/$arch' ]] \
  && pass "stable resolves to its Arch snapshot" || fail "stable mirror"
[[ $(channel_mirror rc aarch64) == 'https://arm-rc-mirror.omarchy.org/$arch/$repo' ]] \
  && pass "aarch64 rc resolves to its Arch Linux ARM snapshot" || fail "aarch64 mirror"
drifted=""
for arch in x86_64 aarch64; do
  for channel in stable rc edge; do
    grep -qF "Server = $(channel_mirror "$channel" "$arch")" "$ROOT/build/Dockerfile" || drifted+=" $arch:$channel"
  done
done
[[ -z $drifted ]] && pass "the channel mirrors match build/Dockerfile" || fail "mirrors drifted from build/Dockerfile:$drifted"
grep -qF -- '-e PROMOTION=1' "$ROOT/bin/check-promotion" \
  && pass "check-promotion checks with the promotion's rules" || fail "check-promotion does not set PROMOTION=1"
# promote.yml checks every planned file on the destination before it
# publishes, and publishes only those (linux-omarchy-headers 7.2.15-4,
# 2026-11-23). Commands only: a comment naming them proves nothing.
awk '/^ *#/ { next } /bin\/check-promotion --arch/ { check = NR } /run "\$arch" record\.jsonl --expect / { publish = NR }
  END { exit !(check && publish && check < publish) }' "$ROOT/.github/workflows/promote.yml" \
  && pass "promote.yml checks the promoted files, then publishes only those" || fail "promote.yml publishes without the link check"
! grep -q 'ARCH == aarch64' "$ROOT/bin/check-fast-ring" \
  && pass "aarch64 rc and stable are checked against their own snapshots" || fail "check-fast-ring still skips aarch64's channels"
! grep -rq 'archlinuxarm\.org' "$ROOT/build" "$ROOT/bin" "$ROOT/helpers" \
  && pass "nothing builds or checks against Arch Linux ARM's own mirrors" || fail "Arch Linux ARM's own mirror is still named: $(grep -rl 'archlinuxarm\.org' "$ROOT/build" "$ROOT/bin" "$ROOT/helpers")"

# split_db: fail closed on corrupt entries (missing desc or missing %NAME%),
# preserve the caller's REPLY, and index without spawning sed.
mkdir -p "$T/bad-nodesc/broken-1-1"
(cd "$T/bad-nodesc" && bsdtar -czf "$T/bad-nodesc.db" -- *)
cp "$T/bad-nodesc.db" "$T/bad-nodesc-before.db"
! split_db "$T/bad-nodesc.db" "$T/from.db" "$T/bad-out.db" moved 2>/dev/null \
  && cmp -s "$T/bad-nodesc.db" "$T/bad-nodesc-before.db" \
  && pass "split_db refuses a database entry without a desc file" || fail "missing desc accepted"

mkdir -p "$T/bad-noname/broken-1-1"
printf '%%VERSION%%\n1-1\n' > "$T/bad-noname/broken-1-1/desc"
(cd "$T/bad-noname" && bsdtar -czf "$T/bad-noname.db" -- *)
cp "$T/bad-noname.db" "$T/bad-noname-before.db"
! split_db "$T/bad-noname.db" "$T/from.db" "$T/bad-out2.db" moved 2>/dev/null \
  && cmp -s "$T/bad-noname.db" "$T/bad-noname-before.db" \
  && pass "split_db refuses a desc file without %NAME%" || fail "missing %NAME% accepted"

: > "$T/sed-calls"
sed() { echo x >> "$T/sed-calls"; command sed "$@"; }
cp "$T/chan-before.db" "$T/chan-nosed.db"
REPLY="keep-caller-reply"
split_db "$T/chan-nosed.db" "$T/from.db" "$T/promoted-nosed.db" moved new
unset -f sed
[[ ! -s $T/sed-calls && $REPLY == "keep-caller-reply" ]] \
  && pass "split_db indexes databases without sed forks or clobbering REPLY" || fail "sed calls=$(wc -l < "$T/sed-calls") REPLY=$REPLY"

# is_elf: matches only files whose first 4 bytes are the ELF magic, without
# tripping on NUL bytes, leading whitespace/newlines, short/empty files,
# unreadable or missing paths, and without forking head/od/tr.
printf '\x7fELF' > "$T/elf-good"
printf '\x00\x7fELF' > "$T/elf-nul-prefix"
printf '\x7f\x00ELF' > "$T/elf-nul-mid"
printf '\n\x7fELF' > "$T/elf-nl-prefix"
printf ' \x7fELF' > "$T/elf-space-prefix"
printf '\x7fEL' > "$T/elf-short"
: > "$T/elf-empty"
printf 'plain text\n' > "$T/elf-text"
is_elf "$T/elf-good" && is_elf /usr/bin/bash \
  && pass "is_elf accepts real ELF headers" || fail "is_elf rejected ELF"
for non_elf in elf-nul-prefix elf-nul-mid elf-nl-prefix elf-space-prefix elf-short elf-empty elf-text; do
  ! is_elf "$T/$non_elf" || fail "is_elf accepted $non_elf"
done
pass "is_elf rejects NUL-prefixed, whitespace-prefixed, short, empty and text files"
! is_elf "$T/does-not-exist" \
  && pass "is_elf rejects missing paths without aborting" || fail "is_elf accepted missing path"
if (( EUID != 0 )); then
  printf '\x7fELF' > "$T/elf-unreadable"
  chmod 000 "$T/elf-unreadable"
  ! is_elf "$T/elf-unreadable" \
    && pass "is_elf rejects unreadable paths without aborting" || fail "is_elf accepted unreadable path"
  chmod 600 "$T/elf-unreadable"
fi

: > "$T/sniff-calls"
head() { echo head >> "$T/sniff-calls"; command head "$@"; }
od() { echo od >> "$T/sniff-calls"; command od "$@"; }
tr() { echo tr >> "$T/sniff-calls"; command tr "$@"; }
out=$(printf '%s\n' "$T/elf-text" "$T/elf-nul-prefix" "$T/elf-empty" /usr/bin/bash | inspect_files)
unset -f head od tr
[[ -z $out && ! -s $T/sniff-calls ]] \
  && pass "inspect_files checks ELF magic without head/od/tr forks" || fail "sniff calls=$(wc -l < "$T/sniff-calls") out=$out"

# bin/check-promotion: lazy baseline preparation, shared-link filtering,
# fail-closed error handling, and output format expected by promote.yml.
mkdir -p "$T/fakebin"
cat > "$T/fakebin/docker" <<'DOCKER'
#!/bin/bash
set -euo pipefail
cmd=${1:-}; shift || true
case "$cmd" in
  info|image) exit 0 ;;
  create)
    sub="" ch=""
    while (( $# )); do
      if [[ $1 == prepare-view || $1 == prepare ]]; then
        sub=$1; ch=${2:-}; break
      fi
      shift
    done
    printf '%s %s\n' "$sub" "$ch" >> "$FAKE_LOG"
    [[ -n ${FAKE_ARGS_LOG:-} ]] && printf '%s\n' "$*" >> "$FAKE_ARGS_LOG"
    printf 'cid-%s\n' "$ch"
    ;;
  start)
    cname=${*: -1}
    if [[ ${FAKE_FAIL_PREPARE:-} == "${cname##*-}" ]]; then
      echo "simulated prepare failure on ${cname##*-}"
      exit 1
    fi
    exit 0
    ;;
  commit|rmi) exit 0 ;;
  rm)
    if [[ ${1:-} == -f ]]; then
      shift
      printf 'rm-f %s\n' "$*" >> "$FAKE_LOG"
      exit 0
    fi
    [[ -z ${FAKE_FAIL_RM:-} ]]
    ;;
  run)
    ch="" pkg=""
    rev=""
    for arg in "$@"; do
      case "$arg" in
        omarchy-promotion-check:*-*) ch=${arg##*-} ;;
        CHECK_REVERSE_PINS=*) rev=${arg#CHECK_REVERSE_PINS=} ;;
      esac
    done
    if [[ " $* " == *" warm-cache "* ]]; then
      printf 'warm-cache %s\n' "$ch" >> "$FAKE_LOG"
      exit 0
    fi
    last=${!#}
    if [[ $last == https://* ]]; then
      pkg=${*: -2:1}
      pkg=${pkg%%-*}
    else
      pkg=${last%%=*}
    fi
    printf 'inspect %s %s\n' "$ch" "$pkg" >> "$FAKE_LOG"
    printf 'rev %s %s\n' "$ch" "$rev" >> "${FAKE_REV_LOG:-/dev/null}"
    case "${FAKE_CASE:-}:$ch:$pkg" in
      clean-erc:rc:*|clean-rs:stable:*) ;;
      rule-only:rc:alpha)
        echo "error: failed to commit transaction (conflicting files)" >&2
        printf 'rule\t-\tthe packages cannot be installed on this channel\n'
        ;;
      excused-erc:rc:alpha|excused-erc:edge:alpha)
        printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'
        ;;
      baseline-err-erc:rc:alpha)
        printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'
        ;;
      baseline-err-erc:edge:alpha)
        echo "  /not/a/problem: raw container stderr must be indented" >&2
        printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'
        exit 1
        ;;
      multi-rs:stable:clean) ;;
      multi-rs:stable:excused|multi-rs:rc:excused|multi-rs:edge:excused)
        printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'
        ;;
      multi-rs:stable:unrelated)
        printf 'link\t/usr/bin/u\tlibcrypto.so.4 => not found\n'
        ;;
      multi-rs:rc:unrelated)
        printf 'link\t/usr/lib/other.so\tlibother.so => not found\n'
        ;;
      multi-rs:stable:brokenrc|multi-rs:rc:brokenrc)
        printf 'link\t/usr/bin/b\tlibbroken.so => not found\n'
        ;;
      multi-rs:edge:brokenrc) ;;
      multi-rs:stable:toerr)
        echo "simulated container crash" >&2
        exit 1
        ;;
      edge-err-rs:stable:alpha|edge-err-rs:rc:alpha)
        printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'
        ;;
      edge-err-rs:edge:alpha)
        printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'
        exit 1
        ;;
      late-prep-fail:rc:rulepkg)
        echo "error: failed to commit transaction (conflicting files)" >&2
        printf 'rule\t-\tthe packages cannot be installed on this channel\n'
        ;;
      late-prep-fail:rc:linkpkg)
        printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'
        ;;
      same-pkg-rule-link:rc:alpha)
        echo "error: alpha was replaced during install" >&2
        printf 'link\t-\talpha needs missing-dep, which this channel cannot provide\n'
        printf 'rule\t-\talpha 1-1 was not installed (other 1-1)\n'
        ;;
      same-pkg-rule-link:edge:alpha)
        exit 1
        ;;
      to-crash-partial:rc:alpha)
        printf 'rule\t-\tpartial output from crashed destination check\n'
        exit 1
        ;;
      edge-fail-unshared:stable:alpha)
        printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'
        printf 'link\t/usr/bin/u\tlibunshared.so => not found\n'
        ;;
      edge-fail-unshared:rc:alpha)
        printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'
        ;;
      edge-fail-unshared:edge:alpha)
        exit 1
        ;;
      baseline-rule-erc:rc:alpha)
        printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'
        ;;
      baseline-rule-erc:edge:alpha)
        printf "rule\t-\tthe packages cannot be downloaded from the promotion's source\n"
        ;;
    esac
    ;;
esac
DOCKER
chmod +x "$T/fakebin/docker"

printf 'alpha\talpha\talpha-1-1-aarch64.pkg.tar.zst\n' > "$T/plan-one"
printf '%s\n' \
  $'clean\tclean\tclean-1-1-aarch64.pkg.tar.zst' \
  $'excused\texcused\texcused-1-1-aarch64.pkg.tar.zst' \
  $'unrelated\tunrelated\tunrelated-1-1-aarch64.pkg.tar.zst' \
  $'brokenrc\tbrokenrc\tbrokenrc-1-1-aarch64.pkg.tar.zst' \
  $'toerr\ttoerr\ttoerr-1-1-aarch64.pkg.tar.zst' > "$T/plan-multi"
printf '%s\n' \
  $'rulepkg\trulepkg\trulepkg-1-1-aarch64.pkg.tar.zst' \
  $'linkpkg\tlinkpkg\tlinkpkg-1-1-aarch64.pkg.tar.zst' > "$T/plan-late"

run_promo_case() {
  local case_name=$1 from=$2 to=$3 plan=$4 fail_prep=${5:-}
  : > "$T/fake.log"
  local rc=0
  PATH="$T/fakebin:$PATH" CONTAINER_ENGINE=docker CHECK_PROMOTION_JOBS=2 \
    FAKE_CASE="$case_name" FAKE_LOG="$T/fake.log" FAKE_FAIL_PREPARE="$fail_prep" \
    "$ROOT/bin/check-promotion" --arch aarch64 --from "$from" --to "$to" "$plan" > "$T/promo.out" 2>&1 || rc=$?
  return "$rc"
}

run_promo_case clean-erc edge rc "$T/plan-one" \
  && [[ $(grep -v '^rm-f ' "$T/fake.log" | tr '\n' ';') == "prepare-view rc;inspect rc alpha;" ]] \
  && grep -qF "[1/1] alpha on rc (aarch64): ok (" "$T/promo.out" \
  && ! grep -qE "^  [^ ]" "$T/promo.out" \
  && pass "clean edge -> rc prepares and inspects rc only" || fail "clean-erc: $(tr '\n' ';' < "$T/fake.log")"

run_promo_case clean-rs rc stable "$T/plan-one" \
  && [[ $(grep -v '^rm-f ' "$T/fake.log" | tr '\n' ';') == "prepare-view stable;inspect stable alpha;" ]] \
  && pass "clean rc -> stable skips preparing rc and edge" || fail "clean-rs: $(tr '\n' ';' < "$T/fake.log")"

! run_promo_case rule-only edge rc "$T/plan-one" \
  && [[ $(grep -v '^rm-f ' "$T/fake.log" | tr '\n' ';') == "prepare-view rc;inspect rc alpha;" ]] \
  && grep -q '^  -: the packages cannot be installed on this channel$' "$T/promo.out" \
  && pass "rule-only failure reports problem without preparing edge" || fail "rule-only: $(cat "$T/fake.log" "$T/promo.out")"

run_promo_case excused-erc edge rc "$T/plan-one" \
  && [[ $(grep -v '^rm-f ' "$T/fake.log" | tr '\n' ';') == "prepare-view rc;inspect rc alpha;prepare-view edge;inspect edge alpha;" ]] \
  && pass "shared link problem on edge -> rc lazily prepares edge and excuses it" || fail "excused-erc: $(tr '\n' ';' < "$T/fake.log")"

! run_promo_case baseline-err-erc edge rc "$T/plan-one" \
  && grep -q 'alpha: the check itself failed on aarch64' "$T/promo.out" \
  && grep -q '^    |   /not/a/problem: raw container stderr must be indented$' "$T/promo.out" \
  && ! grep -q '^  /not/a/problem:' "$T/promo.out" \
  && pass "baseline inspection failure fails closed even if output would excuse, and indents logs" || fail "baseline-err-erc: $(cat "$T/promo.out")"

! run_promo_case multi-rs rc stable "$T/plan-multi" \
  && grep -q '^prepare-view stable$' "$T/fake.log" \
  && grep -q '^warm-cache stable$' "$T/fake.log" \
  && grep -q '^prepare-view rc$' "$T/fake.log" \
  && grep -q '^warm-cache rc$' "$T/fake.log" \
  && grep -q '^prepare edge$' "$T/fake.log" \
  && ! grep -q '^warm-cache edge$' "$T/fake.log" \
  && [[ $(grep '^inspect rc ' "$T/fake.log" | sort | tr '\n' ';') == "inspect rc brokenrc;inspect rc excused;inspect rc unrelated;" ]] \
  && [[ $(grep '^inspect edge ' "$T/fake.log" | sort | tr '\n' ';') == "inspect edge brokenrc;inspect edge excused;" ]] \
  && grep -q '^  /usr/bin/u: libcrypto.so.4 => not found$' "$T/promo.out" \
  && grep -q '^  /usr/bin/b: libbroken.so => not found$' "$T/promo.out" \
  && grep -q 'toerr: the check itself failed on aarch64' "$T/promo.out" \
  && ! grep -q 'excused does not run' "$T/promo.out" \
  && ! grep -q 'clean does not run' "$T/promo.out" \
  && pass "multi-package rc -> stable filters baseline subsets and reports exact problems" || fail "multi-rs: $(cat "$T/fake.log" "$T/promo.out")"

! run_promo_case edge-err-rs rc stable "$T/plan-one" \
  && grep -q 'alpha: the check itself failed on aarch64' "$T/promo.out" \
  && pass "edge inspection failure on rc -> stable fails closed even if output would excuse" || fail "edge-err-rs: $(cat "$T/promo.out")"

! run_promo_case late-prep-fail edge rc "$T/plan-late" edge \
  && [[ $(grep -c 'error: failed to commit transaction' "$T/promo.out") -eq 1 ]] \
  && awk '/rulepkg does not run on rc/ { seen=1 } seen && /^  -: the packages cannot be installed on this channel$/ { rule=1 } rule && /^    \| error: failed to commit transaction/ { snip=1 } END { exit !(seen && rule && snip) }' "$T/promo.out" \
  && grep -q 'linkpkg: the check itself failed on aarch64' "$T/promo.out" \
  && ! grep -q 'linkpkg does not run' "$T/promo.out" \
  && grep -q "Leave these out until rc's Arch snapshot" "$T/promo.out" \
  && pass "late baseline prepare failure preserves earlier destination diagnostics without reporting unjudged links" || fail "late-prep-fail: $(cat "$T/promo.out")"

mkdir -p "$T/bad-emptyname/broken-1-1"
printf '%%NAME%%\n\n' > "$T/bad-emptyname/broken-1-1/desc"
(cd "$T/bad-emptyname" && bsdtar -czf "$T/bad-emptyname.db" -- *)
! split_db "$T/bad-emptyname.db" "$T/from.db" "$T/bad-out3.db" moved 2>/dev/null \
  && pass "split_db refuses a desc file with an empty %NAME%" || fail "empty %NAME% accepted"

mkdir -p "$T/bad-from/moved-1-2" "$T/bad-from/broken-1-1"
printf '%%NAME%%\nmoved\n' > "$T/bad-from/moved-1-2/desc"
(cd "$T/bad-from" && bsdtar -czf "$T/bad-from.db" -- *)
cp "$T/chan-before.db" "$T/chan-badfrom.db"
! split_db "$T/chan-badfrom.db" "$T/bad-from.db" "$T/bad-out4.db" moved 2>/dev/null \
  && cmp -s "$T/chan-badfrom.db" "$T/chan-before.db" \
  && pass "split_db refuses a corrupt source database entry" || fail "corrupt source db accepted"

# prepare() must propagate pacman -Syy failures even when called under ||.
: > "$T/prep-pacman.log"
printf '[core]\n' > "$T/prep-pacman.conf"
! (
  source "$ROOT/helpers/fast-ring-check.sh"
  pacman() { echo "$1" >> "$T/prep-pacman.log"; [[ $1 == -Syy ]] && return 1; return 0; }
  PACMAN_CONF="$T/prep-pacman.conf" PACMAN_MIRRORLIST="$T/prep-mirrorlist" prepare rc x86_64 || exit 1
) && [[ $(tr '\n' ';' < "$T/prep-pacman.log") == "-Syy;" ]] \
  && pass "prepare propagates pacman -Syy failure under ||" || fail "prepare: $(cat "$T/prep-pacman.log")"

! run_promo_case clean-erc edge rc "$T/plan-one" rc \
  && [[ $(grep -v '^rm-f ' "$T/fake.log" | tr '\n' ';') == "prepare-view rc;" ]] \
  && grep -q 'Could not prepare rc' "$T/promo.out" \
  && ! grep -q 'Leave these out' "$T/promo.out" \
  && pass "destination prepare failure stops without blaming packages" || fail "dest-prep-fail: $(cat "$T/fake.log" "$T/promo.out")"

! run_promo_case same-pkg-rule-link edge rc "$T/plan-one" \
  && grep -q 'alpha: the check itself failed on aarch64' "$T/promo.out" \
  && ! grep -q '^  -: alpha needs missing-dep' "$T/promo.out" \
  && [[ $(grep -c 'error: alpha was replaced' "$T/promo.out") -eq 1 ]] \
  && awk '/alpha does not run on rc/ { seen=1 } seen && /^  -: alpha 1-1 was not installed/ { rule=1 } rule && /^    \| error: alpha was replaced/ { snip=1 } END { exit !(seen && rule && snip) }' "$T/promo.out" \
  && grep -q "Leave these out until rc's Arch snapshot" "$T/promo.out" \
  && pass "baseline failure reports confirmed destination rule violations in order without unjudged links" || fail "same-pkg-rule-link: $(cat "$T/promo.out")"

! run_promo_case to-crash-partial edge rc "$T/plan-one" \
  && grep -q 'alpha: the check itself failed on aarch64' "$T/promo.out" \
  && ! grep -q 'alpha does not run on rc' "$T/promo.out" \
  && ! grep -q 'Leave these out' "$T/promo.out" \
  && pass "crashed destination check does not report partial output as confirmed" || fail "to-crash-partial: $(cat "$T/promo.out")"

! run_promo_case baseline-rule-erc edge rc "$T/plan-one" \
  && grep -q 'alpha: the check itself failed on aarch64' "$T/promo.out" \
  && grep -q "^    | the packages cannot be downloaded from the promotion's source$" "$T/promo.out" \
  && ! grep -q 'alpha does not run on rc' "$T/promo.out" \
  && ! grep -q 'Leave these out' "$T/promo.out" \
  && pass "baseline download/install rule fails as check error with indented reason and without blaming destination snapshot" || fail "baseline-rule-erc: $(cat "$T/promo.out")"

! run_promo_case edge-fail-unshared rc stable "$T/plan-one" \
  && grep -q 'alpha: the check itself failed on aarch64' "$T/promo.out" \
  && grep -q '^  /usr/bin/u: libunshared.so => not found$' "$T/promo.out" \
  && ! grep -q '^  /usr/lib/p.so:' "$T/promo.out" \
  && pass "failed edge baseline still reports destination links not reproduced by rc" || fail "edge-fail-unshared: $(cat "$T/promo.out")"

FAKE_FAIL_RM=1 run_promo_case excused-erc edge rc "$T/plan-one" \
  && grep -q '^rm-f .*-rc .*-edge$' "$T/fake.log" \
  && pass "cleanup force-removes every prepared container after a failed rm" || fail "rm-cleanup: $(cat "$T/fake.log")"

# warm_cache resolves unique repo/name targets and invokes download-only pacman -Sddw;
# empty resolution succeeds cleanly under set -euo pipefail.
: > "$T/warm.log"
(
  source "$ROOT/helpers/fast-ring-check.sh"
  pacman() {
    if [[ " $* " == *" --print "* ]]; then
      printf 'promoted/alpha\ncore/dep\ncore/dep\n'
      return 0
    fi
    printf '%s\n' "$*" > "$T/warm.log"
  }
  warm_cache "$T/warm-dir" alpha beta
) && [[ "$(cat "$T/warm.log")" == "-Sddw --noconfirm --ask 4 --cachedir $T/warm-dir core/dep promoted/alpha" ]] \
  && pass "warm_cache deduplicates repo/name targets and runs pacman -Sddw into cachedir" || fail "warm_cache: $(cat "$T/warm.log")"

: > "$T/warm-empty.log"
(
  source "$ROOT/helpers/fast-ring-check.sh"
  pacman() {
    if [[ " $* " == *" --print "* ]]; then
      return 1
    fi
    printf 'unexpected:%s\n' "$*" > "$T/warm-empty.log"
  }
  warm_cache "$T/warm-dir" alpha
) && [[ ! -s "$T/warm-empty.log" ]] \
  && pass "warm_cache succeeds cleanly when no targets resolve" || fail "warm_cache empty: $(cat "$T/warm-empty.log")"

# check_plan checks /var/cache/pacman/pkg before PKG_CACHE_DIR, matching pacman's CacheDir order.
mkdir -p "$T/plan-cache"
printf 'cached' > "$T/plan-cache/alpha-1-1-x86_64.pkg.tar.zst"
(
  source "$ROOT/helpers/fast-ring-check.sh"
  pacman() {
    if [[ $1 == -Sddp ]]; then printf 'alpha-1-1-x86_64.pkg.tar.zst\n'; return 0; fi
    return 0
  }
  check() { printf '%s\n' "$2" > "$1"; }
  PKG_CACHE_DIR="$T/plan-cache" check_plan "$T/plan-cache.out" "alpha=alpha-1-1-x86_64.pkg.tar.zst"
) && [[ "$(cat "$T/plan-cache.out")" == "$T/plan-cache/alpha-1-1-x86_64.pkg.tar.zst" ]] \
  && pass "check_plan uses pre-warmed package from PKG_CACHE_DIR when not in writable cache" || fail "check_plan cache: $(cat "$T/plan-cache.out")"

mkdir -p "$T/plan-rw-cache"
printf 'fresh' > "$T/plan-rw-cache/alpha-1-1-x86_64.pkg.tar.zst"
(
  source "$ROOT/helpers/fast-ring-check.sh"
  pacman() {
    if [[ $1 == -Sddp ]]; then printf 'alpha-1-1-x86_64.pkg.tar.zst\n'; return 0; fi
    return 0
  }
  check() { printf '%s\n' "$2" > "$1"; }
  PACMAN_PKG_DIR="$T/plan-rw-cache" PKG_CACHE_DIR="$T/plan-cache" check_plan "$T/plan-rw.out" "alpha=alpha-1-1-x86_64.pkg.tar.zst"
) && [[ "$(cat "$T/plan-rw.out")" == "$T/plan-rw-cache/alpha-1-1-x86_64.pkg.tar.zst" ]] \
  && pass "check_plan prefers writable cache over PKG_CACHE_DIR when both exist" || fail "check_plan rw precedence: $(cat "$T/plan-rw.out")"

# If batched pacman -Sddw hits an inner conflict between two promoted packages,
# warm_cache falls back to per-package pacman -Sw so shared deps still warm.
: > "$T/warm-fallback.log"
(
  source "$ROOT/helpers/fast-ring-check.sh"
  pacman() {
    if [[ " $* " == *" --print "* ]]; then
      printf 'promoted/alpha\npromoted/beta\n'
      return 0
    fi
    printf '%s\n' "$*" >> "$T/warm-fallback.log"
    [[ $1 == -Sddw ]] && return 1
    return 0
  }
  warm_cache "$T/warm-dir" alpha beta
) && grep -q '^-Sddw ' "$T/warm-fallback.log" \
  && grep -q '^-Sw --noconfirm --ask 4 --cachedir .*/warm-dir promoted/alpha$' "$T/warm-fallback.log" \
  && grep -q '^-Sw --noconfirm --ask 4 --cachedir .*/warm-dir promoted/beta$' "$T/warm-fallback.log" \
  && pass "warm_cache falls back to per-package pacman -Sw on batched inner conflicts" || fail "warm_cache fallback: $(cat "$T/warm-fallback.log")"

# check() reports reverse version pin breaks as rule failures, skips them when
# CHECK_REVERSE_PINS=0 (baseline channels), and fails non-zero when sync DBs
# cannot be read so callers report a check failure with stderr diagnostics.
mkdir -p "$T/revcheck/pkg" "$T/revcheck/sync" "$T/revcheck/extra/nvidia-open-620.73.04-3"
printf "pkgname = nvidia-utils\npkgver = 620.85.02-2\n" > "$T/revcheck/pkg/.PKGINFO"
(cd "$T/revcheck/pkg" && bsdtar --zstd -cf "$T/revcheck/nvidia-utils-620.85.02-2-x86_64.pkg.tar.zst" .PKGINFO)
printf "%%NAME%%\nnvidia-open\n\n%%VERSION%%\n620.73.04-3\n\n%%DEPENDS%%\nlinux\nnvidia-utils=620.73.04\n\n" \
  > "$T/revcheck/extra/nvidia-open-620.73.04-3/desc"
(cd "$T/revcheck/extra" && bsdtar -czf "$T/revcheck/sync/extra.db" -- *)
printf "[extra]\nServer = stub\n" > "$T/revcheck/pacman.conf"
(
  source "$ROOT/helpers/fast-ring-check.sh"
  pacman() {
    case $1 in
      -U) return 0 ;;
      -Q) echo "nvidia-utils 620.85.02-2"; return 0 ;;
      -Qlq) return 0 ;;
    esac
  }
  PACMAN_CONF="$T/revcheck/pacman.conf" PACMAN_SYNC="$T/revcheck/sync" \
    check "$T/revcheck/res.out" "$T/revcheck/nvidia-utils-620.85.02-2-x86_64.pkg.tar.zst"
  PACMAN_CONF="$T/revcheck/pacman.conf" PACMAN_SYNC="$T/revcheck/sync" CHECK_REVERSE_PINS=0 \
    check "$T/revcheck/skip.out" "$T/revcheck/nvidia-utils-620.85.02-2-x86_64.pkg.tar.zst"
  err_rc=0
  PACMAN_CONF="$T/revcheck/pacman.conf" PACMAN_SYNC="$T/revcheck/missing-sync" \
    check "$T/revcheck/err.out" "$T/revcheck/nvidia-utils-620.85.02-2-x86_64.pkg.tar.zst" 2>"$T/revcheck/err.stderr" || err_rc=$?
  (( err_rc == 1 ))
)
grep -qxF $'rule\textra/nvidia-open\t620.73.04-3 depends on nvidia-utils=620.73.04, broken by nvidia-utils 620.85.02-2' "$T/revcheck/res.out" \
  && [[ ! -s "$T/revcheck/skip.out" ]] \
  && grep -q "no database at .*/missing-sync/extra.db" "$T/revcheck/err.stderr" \
  && pass "check reports reverse version pin breaks as rule failures and returns non-zero on sync errors" \
  || fail "check reverse pins: res=$(cat "$T/revcheck/res.out") skip=$(cat "$T/revcheck/skip.out") err=$(cat "$T/revcheck/err.stderr")"

# bin/check-promotion checks reverse pins on TO only (never on FROM/edge baselines).
: > "$T/rev.log"
FAKE_REV_LOG="$T/rev.log" run_promo_case excused-erc edge rc "$T/plan-one" \
  && [[ $(tr '\n' ';' < "$T/rev.log") == "rev rc 1;rev edge 0;" ]] \
  && { : > "$T/rev.log"; FAKE_REV_LOG="$T/rev.log" run_promo_case edge-err-rs rc stable "$T/plan-one" || true; [[ $(tr '\n' ';' < "$T/rev.log") == "rev stable 1;rev rc 0;rev edge 0;" ]]; } \
  && pass "check-promotion checks reverse pins on TO and skips them on baselines" || fail "promo rev env: $(cat "$T/rev.log")"

# split_db --retire drops retired entries from the destination channel without promoting them,
# and refuses when a package is both promoted and retired.
cp "$T/chan-before.db" "$T/chan-ret.db"
split_db "$T/chan-ret.db" "$T/from.db" "$T/promoted-ret.db" --retire keep --retire absent moved new \
  && [[ -z $(bsdtar -tf "$T/chan-ret.db") ]] \
  && [[ $(bsdtar -tf "$T/promoted-ret.db" | grep '/$' | sort | tr '\n' ' ') == "moved-1-2/ new-1-1/ " ]] \
  && pass "split_db --retire removes retired entries from destination without promoting them" || fail "split_db --retire"

cp "$T/chan-before.db" "$T/chan-ret-dup.db"
! split_db "$T/chan-ret-dup.db" "$T/from.db" "$T/promoted-ret-dup.db" --retire moved moved >"$T/ret-dup.err" 2>&1 \
  && grep -q "moved cannot be both promoted and retired" "$T/ret-dup.err" \
  && cmp -s "$T/chan-ret-dup.db" "$T/chan-before.db" \
  && pass "split_db refuses promoting and retiring the same package" || fail "split_db promote+retire overlap: $(cat "$T/ret-dup.err")"

# prepare --retire prunes retired shadows from [omarchy] right after pacman -Syy and before pacman -Suu.
(
  source "$ROOT/helpers/fast-ring-check.sh"
  mkdir -p "$T/prepret/sync" "$T/prepret/src/keep-1-1" "$T/prepret/src/stay-1-1"
  printf '%%NAME%%\nkeep\n' > "$T/prepret/src/keep-1-1/desc"
  printf '%%NAME%%\nstay\n' > "$T/prepret/src/stay-1-1/desc"
  (cd "$T/prepret/src" && bsdtar -czf "$T/prepret/omarchy.db" -- *)
  printf '[core]\n' > "$T/prepret/pacman.conf"
  : > "$T/prepret/pacman.log"
  pacman() {
    case $1 in
      -Syy)
        cp "$T/prepret/omarchy.db" "$PACMAN_SYNC/omarchy.db"
        printf 'sig' > "$PACMAN_SYNC/omarchy.db.sig"
        echo "Syy" >> "$T/prepret/pacman.log"
        ;;
      -Qmq) echo "Qmq" >> "$T/prepret/pacman.log" ;;
      -Suu)
        bsdtar -tf "$PACMAN_SYNC/omarchy.db" | grep '/$' | sort | tr '\n' ' ' > "$T/prepret/db-at-suu"
        [[ ! -e "$PACMAN_SYNC/omarchy.db.sig" ]] || return 1
        echo "Suu" >> "$T/prepret/pacman.log"
        ;;
    esac
  }
  PACMAN_CONF="$T/prepret/pacman.conf" PACMAN_MIRRORLIST="$T/prepret/mirrorlist" PACMAN_SYNC="$T/prepret/sync" \
    prepare rc x86_64 --retire keep
) && [[ $(< "$T/prepret/db-at-suu") == "stay-1-1/ " ]] \
  && [[ $(tr '\n' ';' < "$T/prepret/pacman.log") == "Syy;Qmq;Suu;" ]] \
  && pass "prepare --retire strips retired shadows before pacman -Suu in one pass" || fail "prepare --retire"

# prepare_view --retire forwards --retire to prepare and splits retired entries out of [omarchy] without a second pacman -Suu.
(
  printf '[core]\n' > "$T/view/pacman.conf"
  rm -f "$T/view/sync"/* "$T/view/pacman.log" "$T/view/prepare.args"
  prepare() {
    echo "$*" > "$T/view/prepare.args"
    if [[ ${3:-} != --no-omarchy ]]; then
      sed -i '/^\[core\]$/i [omarchy]\nServer = stub\n' "$PACMAN_CONF"
    fi
  }
  curl() {
    local out="" write="" url=""
    while [[ $# -gt 0 ]]; do
      case $1 in
        -o) out=$2; shift 2 ;;
        -w) write=$2; shift 2 ;;
        -*) shift ;;
        *) url=$1; shift ;;
      esac
    done
    case $url in
      */rc/x86_64/omarchy.db*) cp "$T/chan-before.db" "$out"; [[ -n $write ]] && printf '200'; return 0 ;;
      */edge/x86_64/omarchy.db*) cp "$T/from.db" "$out"; [[ -n $write ]] && printf '200'; return 0 ;;
    esac
  }
  pacman() { echo "$*" >> "$T/view/pacman.log"; }
  PACMAN_CONF="$T/view/pacman.conf" PACMAN_SYNC="$T/view/sync" \
    prepare_view rc edge x86_64 --retire keep moved new
) && [[ $(< "$T/view/prepare.args") == "rc x86_64 --retire keep" ]] \
  && [[ -z $(bsdtar -tf "$T/view/sync/omarchy.db") ]] \
  && [[ $(bsdtar -tf "$T/view/sync/promoted.db" | grep '/$' | sort | tr '\n' ' ') == "moved-1-2/ new-1-1/ " ]] \
  && [[ ! -s "$T/view/pacman.log" ]] \
  && pass "prepare_view --retire forwards --retire to prepare without a second pacman -Suu" || fail "prepare_view --retire"

# bin/check-promotion --retire passes --retire to prepare-view for TO only (not FROM/edge baselines),
# and refuses unreadable or malformed retire files.
# Deliberately omit trailing newline on the last entry.
printf 'glibc\nglibc-locales' > "$T/retire.list"
: > "$T/fake.log"; : > "$T/args.log"
PATH="$T/fakebin:$PATH" CONTAINER_ENGINE=docker CHECK_PROMOTION_JOBS=2 \
  FAKE_CASE=excused-erc FAKE_LOG="$T/fake.log" FAKE_ARGS_LOG="$T/args.log" \
  "$ROOT/bin/check-promotion" --arch aarch64 --from edge --to rc --retire "$T/retire.list" "$T/plan-one" > "$T/promo.out" 2>&1 \
  && grep -q -- "prepare-view rc edge aarch64 --retire glibc --retire glibc-locales alpha" "$T/args.log" \
  && grep -q -- "prepare-view edge edge aarch64 alpha" "$T/args.log" \
  && ! grep -E "prepare-view edge .*--retire" "$T/args.log" \
  && pass "check-promotion --retire applies retired packages to destination only" || fail "check-promotion --retire: $(cat "$T/args.log" "$T/promo.out")"

rc_miss=0
PATH="$T/fakebin:$PATH" CONTAINER_ENGINE=docker "$ROOT/bin/check-promotion" --arch aarch64 --from edge --to rc --retire "$T/missing.list" "$T/plan-one" >"$T/promo.out" 2>&1 || rc_miss=$?
(( rc_miss == 2 )) && grep -q "Cannot read retire file $T/missing.list" "$T/promo.out" \
  || fail "check-promotion missing retire file (rc=$rc_miss): $(cat "$T/promo.out")"
printf '%s\n' '--bad-flag' > "$T/bad-retire.list"
rc_bad=0
PATH="$T/fakebin:$PATH" CONTAINER_ENGINE=docker "$ROOT/bin/check-promotion" --arch aarch64 --from edge --to rc --retire "$T/bad-retire.list" "$T/plan-one" >"$T/promo.out" 2>&1 || rc_bad=$?
(( rc_bad == 2 )) && grep -q "Bad package name in $T/bad-retire.list: --bad-flag" "$T/promo.out" \
  && pass "check-promotion refuses missing or malformed --retire files" || fail "check-promotion bad retire file (rc=$rc_bad): $(cat "$T/promo.out")"
