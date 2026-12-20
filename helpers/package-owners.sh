# Owner, permission, and arch=('any') ELF checks for built packages
#
# pacman installs every file with the numeric owner and mode its package
# records. makepkg records whatever package() left under fakeroot, so a vendor
# archive or a umask-0002 checkout copied with cp -a can ship non-root IDs or
# group/world-writable paths.
#
# Every file must be owned by root, in root's group or a fixed Arch group
# (tty 5, ftp 11, games 50), and no non-symlink path may carry group- or
# world-write bits except sticky directories (such as 1777).
#
# An arch=('any') package is published to every architecture, so it must not
# ship ELF binaries outside usr/lib/firmware/.

PACKAGE_OWNER_GIDS="0 5 11 50"

# check_package_owners <package file>...
# Prints the entries of each file that break the rule, and returns 1 if any
# file has one or cannot be read.
check_package_owners() {
  local file bad status=0

  for file in "$@"; do
    if ! bad=$(set -o pipefail; bsdtar -tvf "$file" --numeric-owner |
      awk -v gids="$PACKAGE_OWNER_GIDS" '
        BEGIN { n = split(gids, list, " "); for (i = 1; i <= n; i++) allowed[list[i]] = 1 }
        $3 != 0 || !($4 in allowed) ||
        (!(/^l/) && (substr($1, 6, 1) == "w" || substr($1, 9, 1) == "w") && !(/^d/ && substr($1, 10, 1) ~ /[tT]/))'); then
      echo "    Cannot list the files of ${file##*/}"
      status=1
    elif [[ -n $bad ]]; then
      echo "    ${file##*/} has $(wc -l <<<"$bad") files that pacman would install with a non-root owner or group/world write permission:"
      sed -n '1,5s/^/      /p' <<<"$bad"
      echo "    Extract vendor archives with bsdtar --no-same-owner and strip group/world write bits (chmod -R go-w)."
      status=1
    fi
  done

  return $status
}

# check_any_package_elfs <package file>...
# Refuses arch=('any') packages that ship ELF binaries outside usr/lib/firmware/.
# Returns 1 if any inspected archive cannot be read or contains a disallowed ELF.
check_any_package_elfs() {
  local LC_ALL=C
  local file base tmp f magic status=0
  local -a bad=()

  for file in "$@"; do
    base=${file##*/}
    [[ ($base == *-any.pkg.tar || $base == *-any.pkg.tar.*) && $base != *.sig ]] || continue

    tmp=$(mktemp -d) || return 1
    if ! bsdtar -xf "$file" -C "$tmp" --no-same-owner --no-same-permissions || ! chmod -R u+rwX "$tmp"; then
      echo "    Cannot extract $base"
      chmod -R u+rwX "$tmp" 2>/dev/null || true
      rm -rf "$tmp"
      status=1
      continue
    fi

    bad=()
    while IFS= read -r -d '' f; do
      magic=""
      IFS= read -r -d '' -n 4 magic < "$f" || true
      [[ $magic == $'\x7fELF' ]] && bad+=("${f#"$tmp"/}")
    done < <(find "$tmp" -type d -path "$tmp/usr/lib/firmware" -prune -o -type f -print0)
    if ! wait "$!"; then
      echo "    Cannot scan $base"
      rm -rf "$tmp"
      status=1
      continue
    fi

    rm -rf "$tmp"

    if (( ${#bad[@]} )); then
      echo "    $base is arch=('any') but contains ${#bad[@]} ELF file(s):"
      printf '      %s\n' "${bad[@]:0:5}"
      echo "    List the target architectures in arch=() instead of arch=('any')."
      status=1
    fi
  done

  return $status
}
