#!/bin/bash
# Real pacman transactions in a disposable Arch container; never run on a host.
set -euo pipefail
[[ -e /run/.containerenv || -e /.dockerenv ]] || { echo 'Requires a disposable container' >&2; exit 1; }
(( EUID == 0 )) || exit 1
# Minimal images do not run systemd-tmpfiles to prepare the grant lock.
install -d -m 0755 /run/lock
for package in docker docker-git podman-docker omarchy-settings omarchy-settings-dev; do
  if pacman -Q "$package" >/dev/null 2>&1; then
    echo "Fixture requires an empty package baseline: $package" >&2
    exit 1
  fi
done
# Match the settings recipe's runtime dependency, including a minimal image.
if ! pacman -Q diffutils >/dev/null 2>&1; then
  pacman -Sy --noconfirm diffutils
fi
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
paths=(etc/docker/daemon.json etc/systemd/resolved.conf.d/20-docker-dns.conf etc/systemd/system/docker.service.d/no-block-boot.conf)

package_fixture() {
  local name=$1 version=$2 podman_source=${3:-false} stage="$work/$1-$2" path
  mkdir -p "$stage"
  cat >"$stage/.PKGINFO" <<EOF
pkgname = $name
pkgver = $version-1
pkgdesc = Disposable settings retirement fixture
arch = any
EOF
  case "$name" in
    podman-docker|docker-git)
      printf 'provides = docker\nconflict = docker\n' >>"$stage/.PKGINFO" ;;
    omarchy-settings|omarchy-settings-dev)
      printf 'depend = diffutils\n' >>"$stage/.PKGINFO"
      if [[ $name == omarchy-settings-dev ]]; then
        printf 'provides = omarchy-settings\nconflict = omarchy-settings\n' >>"$stage/.PKGINFO"
      fi
      for path in "${paths[@]}"; do
        mkdir -p "$stage/$(dirname "$path")"
        printf 'stock %s\n' "$path" >"$stage/$path"
        printf 'backup = %s\n' "$path" >>"$stage/.PKGINFO"
        if [[ $podman_source == true ]]; then
          install -Dm644 "$stage/$path" "$stage/usr/share/omarchy/retired-docker/$path"
        fi
      done
      if [[ $podman_source == true ]]; then
        install -Dm755 /dev/null "$stage/usr/lib/systemd/user-environment-generators/60-omarchy-podman"
      fi
      # The current settings scriptlet certifies its temporary-grant cleanup.
      install -Dm644 /dev/null "$stage/etc/tmpfiles.d/omarchy-nopasswd-sudo.conf"
      cp "$ROOT/pkgbuilds/$name/$name.install" "$stage/.INSTALL"
      # Exercise the actual entry points and retirement function. The unrelated
      # os-release/CUPS/skel defaults have no payload in these small fixtures.
      printf '\n_etc_overrides_apply() { :; }\n' >>"$stage/.INSTALL"
      ;;
  esac
  local entries=(.PKGINFO)
  [[ ! -f $stage/.INSTALL ]] || entries+=(.INSTALL)
  for path in "$stage"/*; do
    [[ ! -e $path ]] || entries+=("${path##*/}")
  done
  bsdtar --zstd -cf "$work/$name-$version.pkg.tar.zst" -C "$stage" "${entries[@]}"
}
install_fixture() {
  pacman -U --noconfirm --ask 4 "$work/$1-$2.pkg.tar.zst"
  # pacman can exit successfully after a failed scriptlet.
  if [[ $1 == omarchy-settings* && -e /run/omarchy-sudo-passwordless-package-removing ]]; then
    echo "Temporary grant cleanup failed during $1 installation" >&2
    exit 1
  fi
}
assert_pending() {
  [[ $(cat /etc/docker/daemon.json) == 'custom Docker settings' ]]
  [[ $(stat -c %a /etc/docker/daemon.json) == 600 ]]
  for path in "${paths[@]:1}"; do
    [[ $(cat "/$path") == "stock $path" ]]
  done
}
assert_retired() {
  for path in "${paths[@]}"; do [[ ! -e /$path ]]; done
  [[ $(cat /etc/docker/daemon.json.before-podman) == 'custom Docker settings' ]]
  [[ $(stat -c %a /etc/docker/daemon.json.before-podman) == 600 ]]
  [[ ! -e /etc/docker/daemon.json.before-podman.~1~ ]]
}

package_fixture docker 1
package_fixture podman-docker 1
package_fixture docker-git 1
for variant in omarchy-settings omarchy-settings-dev; do
  (
    source "$ROOT/pkgbuilds/$variant/$variant.install"
    for failing in none grants overrides modes retirement; do
      calls=()
      _passwordless_package_transition() { calls+=(grants); [[ $failing != "grants" ]]; }
      _etc_overrides_apply() { calls+=(overrides); [[ $failing != "overrides" ]]; }
      _package_dir_modes_repair() { calls+=(modes); [[ $failing != "modes" ]]; }
      _docker_defaults_retire() { calls+=(retirement); [[ $failing != "retirement" ]]; }
      if post_install >/dev/null 2>&1; then status=0; else status=$?; fi
      [[ ${calls[*]} == "grants overrides modes retirement" ]]
      if [[ $failing == "none" ]]; then (( status == 0 )); else (( status != 0 )); fi
    done
  )
  printf 'ok - %s retains privilege cleanup, overrides and retirement failures\n' "$variant"
  package_fixture "$variant" 1 false
  package_fixture "$variant" 2 true
  package_fixture "$variant" 3 true
  package_fixture "$variant" 4 false
  install_fixture docker 1
  install_fixture "$variant" 1
  printf 'custom Docker settings\n' >/etc/docker/daemon.json
  chmod 600 /etc/docker/daemon.json
  install_fixture "$variant" 2
  assert_pending
  printf 'ok - %s upgrade preserves custom and stock Docker config while migration is pending\n' "$variant"
  (
    source "$ROOT/pkgbuilds/$variant/$variant.install"
    pacman() { printf 'podman-docker\n'; }
    mv() { return 1; }
    rm() { echo 'unexpected retirement after a failed backup' >&2; exit 91; }
    if _docker_defaults_retire; then exit 92; fi
  )
  assert_pending
  printf 'ok - %s stops retirement after a failed custom-config backup\n' "$variant"
  install_fixture podman-docker 1
  pacman -Q podman-docker
  pacman -T docker
  install_fixture "$variant" 3
  assert_retired
  install_fixture "$variant" 3
  assert_retired
  printf 'ok - %s post-migration upgrade/reinstall retires defaults without overwriting or duplicating custom backups\n' "$variant"
  pacman -R --noconfirm "$variant"
  rm -f /etc/docker/daemon.json.before-podman
  install_fixture "$variant" 3
  for path in "${paths[@]}"; do [[ ! -e /$path && ! -e /$path.before-podman ]]; done
  printf 'ok - fresh %s Podman settings leave no active Docker defaults\n' "$variant"
  install_fixture "$variant" 4
  for path in "${paths[@]}"; do [[ $(cat "/$path") == "stock $path" ]]; done
  printf 'ok - %s older source without the Podman generator retains its Docker defaults\n' "$variant"
  pacman -R --noconfirm "$variant"
  install_fixture docker-git 1
  pacman -Q docker-git
  pacman -T docker
  install_fixture "$variant" 1
  printf 'custom Docker settings\n' >/etc/docker/daemon.json
  chmod 600 /etc/docker/daemon.json
  install_fixture "$variant" 2
  assert_pending
  install_fixture "$variant" 2
  assert_pending
  printf 'ok - %s upgrade/reinstall preserves alternate Docker provider configuration\n' "$variant"
  # Exercise the actual function with an unreadable package database.
  (
    source "$ROOT/pkgbuilds/$variant/$variant.install"
    pacman() { return 2; }
    _docker_defaults_retire
  )
  assert_pending
  printf 'ok - %s retains configuration when package queries fail\n' "$variant"
  install_fixture podman-docker 1
  install_fixture "$variant" 3
  assert_retired
  pacman -R --noconfirm "$variant"
  rm -f /etc/docker/daemon.json.before-podman
  pacman -R --noconfirm podman-docker
  install_fixture "$variant" 3
  for path in "${paths[@]}"; do [[ ! -e /$path && ! -e /$path.before-podman ]]; done
  printf 'ok - fresh %s retires Docker defaults when no provider is installed\n' "$variant"
  pacman -R --noconfirm "$variant"
done
