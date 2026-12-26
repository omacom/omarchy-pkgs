#!/bin/bash
set -euo pipefail
shopt -s inherit_errexit

# Every split package in linux-omarchy*-modules pins its paired kernel's exact
# version: literal epoch:pkgver-pkgrel on x86_64 and $hdr_ver on aarch64. Keep
# those pins in step with the paired kernel PKGBUILDs so kernel bumps cannot
# leave stale pins behind.

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
PKGBUILDS=${1:-"$REPO_ROOT/pkgbuilds"}
PAIRS=(
  linux-omarchy:linux-omarchy-modules:x86_64
  linux-omarchy-eevdf:linux-omarchy-eevdf-modules:x86_64
  linux-omarchy-muqss:linux-omarchy-muqss-modules:x86_64
  linux-omarchy-aarch64:linux-omarchy-aarch64-modules:aarch64
)

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

check_pair() {
  (
    set -euo pipefail
    local kern_dir=$1 mod_dir=$2 carch=$3
    export CARCH=$carch
    local want_pin
    if [[ $carch == aarch64 ]]; then
      want_pin='linux-omarchy=__HDR_VER__'
    else
      want_pin=$(
        pkgbase="" _kernel="" epoch="" pkgver="" pkgrel=""
        # shellcheck source=/dev/null
        source "$kern_dir/PKGBUILD"
        printf '%s=%s%s-%s' "${_kernel:-$pkgbase}" "${epoch:+$epoch:}" "$pkgver" "$pkgrel"
      )
    fi

    local pkgname=()
    # shellcheck source=/dev/null
    source "$mod_dir/PKGBUILD"
    (( ${#pkgname[@]} )) || fail "$mod_dir declares no split packages"

    local split fn_body line trimmed dep found
    unset hdr_ver
    [[ $carch == aarch64 ]] && export hdr_ver='__HDR_VER__'
    for split in "${pkgname[@]}"; do
      declare -F "package_${split}" >/dev/null || fail "$mod_dir missing package_${split}"
      local depends=()
      fn_body=$(declare -f "package_${split}")
      while IFS= read -r line; do
        trimmed=${line#"${line%%[![:space:]]*}"}
        case $trimmed in
          depends=\(*|depends+=\(*)
            eval "$trimmed"
            ;;
        esac
      done <<<"$fn_body"
      found=0
      for dep in "${depends[@]}"; do
        if [[ $dep == "$want_pin" ]]; then
          found=1
          break
        fi
      done
      (( found )) || fail "$mod_dir:$split does not pin $want_pin in depends (got: ${depends[*]:-none})"
    done
  )
}

for entry in "${PAIRS[@]}"; do
  IFS=: read -r kern mod carch <<<"$entry"
  check_pair "$PKGBUILDS/$kern" "$PKGBUILDS/$mod" "$carch"
done

echo "kernel pins in step across ${#PAIRS[@]} kernel/module recipe pairs"
