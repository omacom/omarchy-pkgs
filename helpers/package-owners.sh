# Owner and permission check for built packages
#
# pacman installs every file with the numeric owner and mode its package
# records. makepkg records whatever package() left under fakeroot, so a vendor
# archive or a umask-0002 checkout copied with cp -a can ship non-root IDs or
# group/world-writable paths.
#
# Every file must be owned by root, in root's group or a fixed Arch group
# (tty 5, ftp 11, games 50), and no non-symlink path may carry group- or
# world-write bits except sticky directories (such as 1777).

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
