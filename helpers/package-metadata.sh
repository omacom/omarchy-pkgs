# Package metadata helpers for Omarchy package build tooling
#
# Expects package directories in $PKGBUILDS_DIR, each with:
#   .omarchy/package.json
#
# Minimal schema (legacy source:aur remains readable for initial imports):
#   { "source": "local" }
#   { "source": "local", "sync": false }
#   { "source": "local", "release_ring": "fast" }
#   { "source": "local", "skip_build": true }
#   { "source": "local", "rebuild_on": ["qt6-base"] }
#   { "source": "local", "upstream": { "watch": { "github": "owner/repo", "pattern": "v(?P<version>[0-9.]+)" } } }
#   { "source": "local", "min_release_age": "24h" }
#   { "source": "local", "auto_merge": true, "upstream": { "watch": { "git_branch": "...", "branch": "main" } } }
#   { "source": "local", "review": true, "upstream": { "watch": { "git_tags": "https://example/repo.git", "pattern": "v(?P<version>[0-9.]+)" } } }
#   { "source": "local", "upstream": { "github": "owner/repo", "checksums": "SHASUMS256.txt", "assets": { "x86_64": ["name-{tag}-x64.tar.xz"] } } }
#   { "source": "local", "upstream": { "github": "owner/repo", "digests": true, "assets": { "x86_64": "name-{tag}-x64.tar.xz" } } }
#   { "source": "local", "upstream": { "git_tags": "https://example/repo.git", "tag_pattern": "v{pkgver}", "sources": { "any": ["https://example/archive/{tag}.tar.gz"] } } }
#   { "source": "local", "upstream": { "npm": "@scope/package", "sources": { "any": ["{npm_tarball}"] } } }
#   { "source": "local", "upstream": { "debian": "https://example/debian/dists/stable/main/binary-amd64/Packages", "package": "example", "sources": { "any": ["https://example/releases/{pkgver}.tar.gz"] } } }
#
# bin/import-aur records historical origin.aur and origin.commit;
# bin/sync-rebuilds writes rebuilt_against for packages declaring rebuild_on.

if [[ -z "${PKGBUILDS_DIR:-}" ]]; then
  if [[ -n "${BUILD_ROOT:-}" ]]; then
    PKGBUILDS_DIR="$BUILD_ROOT/pkgbuilds"
  elif [[ -d /pkgbuilds ]]; then
    PKGBUILDS_DIR="/pkgbuilds"
  else
    PKGBUILDS_DIR="pkgbuilds"
  fi
fi

metadata_file_for_dir() {
  local pkgdir="$1"
  echo "$pkgdir/.omarchy/package.json"
}

package_dir_for_name() {
  local package="$1"
  local pkgdir="$PKGBUILDS_DIR/$package"

  [[ -d "$pkgdir" && -f "$pkgdir/PKGBUILD" ]] || return 1
  echo "$pkgdir"
}

package_metadata_value() {
  local pkgdir="$1"
  local jq_filter="$2"
  local default="${3:-}"
  local metadata

  metadata=$(metadata_file_for_dir "$pkgdir")
  if [[ ! -f "$metadata" ]]; then
    echo "$default"
    return 0
  fi

  jq -r --arg default "$default" "$jq_filter // \$default" "$metadata"
}

package_sync_enabled() {
  local pkgdir="$1"
  local metadata source sync

  metadata=$(metadata_file_for_dir "$pkgdir")
  [[ -f "$metadata" ]] || return 1

  source=$(jq -r '.source // ""' "$metadata")
  [[ "$source" == "aur" ]] || return 1

  sync=$(jq -r 'if has("sync") then .sync else true end' "$metadata")
  [[ "$sync" != "false" ]]
}

package_release_ring() {
  local pkgdir="$1"
  package_metadata_value "$pkgdir" '.release_ring' ""
}

package_is_fast_ring() {
  local pkgdir="$1"
  [[ "$(package_release_ring "$pkgdir")" == "fast" ]]
}

# Quarantine window for upstream releases, in seconds. Accepts a bare number
# of seconds or a number suffixed s/m/h/d ("24h", "2d"). Unset means 0 (no
# hold); an unparseable value -- including a non-string/non-number JSON type
# like false -- returns 1 so callers fail closed instead of silently dropping
# the hold. At most 9 digits: enough for three decades in seconds, and small
# enough that no suffix multiplication can overflow 64-bit arithmetic.
package_min_release_age_seconds() {
  local pkgdir="$1" metadata raw
  metadata=$(metadata_file_for_dir "$pkgdir")
  if [[ ! -f "$metadata" ]]; then
    echo 0
    return 0
  fi
  # A present-but-empty value maps to "unparseable", not to "absent": only a
  # missing key means no hold, so '"min_release_age": ""' cannot silently
  # disable the quarantine.
  raw=$(jq -r '
    if has("min_release_age") | not then ""
    elif (.min_release_age | type) == "string" or (.min_release_age | type) == "number" then
      .min_release_age | tostring | if . == "" then "unparseable" else . end
    else "unparseable" end
  ' "$metadata")
  if [[ -z "$raw" ]]; then
    echo 0
    return 0
  fi
  [[ "$raw" =~ ^([0-9]{1,9})([smhd]?)$ ]] || return 1
  # Forced base 10: bash arithmetic would otherwise read "010" as octal.
  local n=$((10#${BASH_REMATCH[1]}))
  case "${BASH_REMATCH[2]}" in
    ""|s) echo "$n" ;;
    m) echo $((n * 60)) ;;
    h) echo $((n * 3600)) ;;
    d) echo $((n * 86400)) ;;
  esac
}

package_build_skipped() {
  local pkgdir="$1"
  local metadata skip_build

  metadata=$(metadata_file_for_dir "$pkgdir")
  [[ -f "$metadata" ]] || return 1

  skip_build=$(jq -r 'if has("skip_build") then .skip_build else false end' "$metadata")
  [[ "$skip_build" == "true" ]]
}

package_has_metadata() {
  local pkgdir="$1"
  [[ -f "$(metadata_file_for_dir "$pkgdir")" ]]
}

package_has_pkgbuild() {
  local pkgdir="$1"
  [[ -f "$pkgdir/PKGBUILD" ]]
}

# Read one variable from a PKGBUILD the way makepkg would see it.
#
# makepkg always exports CARCH, so PKGBUILDs may branch on it at file scope
# (per-architecture sources, tarball suffixes, even `return` for an
# unsupported architecture). Sourcing without CARCH takes the wrong branch or
# aborts partway, which leaves pkgver and pkgrel empty — and an empty version
# never equals the published one, so the package is queued for a rebuild that
# promotion then refuses. Every read of a PKGBUILD goes through here.
#
# Prints the value; exit status is that of `source PKGBUILD` itself, so a
# caller can tell "variable empty" from "PKGBUILD could not be read".
package_pkgbuild_var() {
  local pkgdir="$1"
  local var="$2"
  local arch="${3:-${ARCH:-x86_64}}"

  (cd "$pkgdir" && env -u OMARCHY_SRC CARCH="$arch" bash -c '
    source ./PKGBUILD >/dev/null 2>&1
    rc=$?
    printf "%s\n" "${!1:-}"
    exit "$rc"
  ' _ "$var")
}

# The pkgbase a recipe builds, as makepkg names it: pkgbase, else the first
# pkgname. Usually the directory's name, but not always
# (pkgbuilds/yaru-icon-theme builds pkgbase yaru).
package_pkgbase() {
  local pkgdir="$1" arch="${2:-${ARCH:-x86_64}}" base
  base=$(cd "$pkgdir" && env -u OMARCHY_SRC CARCH="$arch" bash -c '
    source ./PKGBUILD >/dev/null 2>&1 || true
    printf "%s\n" "${pkgbase:-${pkgname[0]:-}}"
  ' 2>/dev/null || true)
  echo "${base:-${pkgdir##*/}}"
}

# The architectures declared by a PKGBUILD. Set CARCH while reading it so a
# conditional arch=() assignment is evaluated for the architecture we are
# actually checking, even when the machine running the check is a different one.
package_arches() {
  local pkgdir="$1"
  local arch="${2:-${ARCH:-x86_64}}"
  local out rc=0

  out=$(cd "$pkgdir" && env -u OMARCHY_SRC CARCH="$arch" bash -c '
    unset arch
    source ./PKGBUILD >/dev/null 2>&1
    rc=$?
    if ! declare -p arch >/dev/null 2>&1; then
      (( rc != 0 )) && printf "__OMARCHY_ARCH_UNSET__\n"
      exit 1
    fi
    (( ${#arch[@]} )) || exit 1
    for a in "${arch[@]}"; do
      [[ -n "$a" ]] || exit 1
    done
    printf "%s\n" "${arch[*]}"
    if (( rc != 0 )); then
      case " ${arch[*]} " in
        *" any "* | *" $CARCH "*) exit 1 ;;
      esac
    fi
  ') || rc=$?
  if (( rc == 0 )) && [[ -n "$out" ]]; then
    printf '%s\n' "$out"
    return 0
  fi
  if [[ "$out" != "__OMARCHY_ARCH_UNSET__" ]]; then
    [[ -n "$out" ]] && printf '%s\n' "$out"
    return 1
  fi

  # If a recipe returned early on CARCH before assigning arch=(), check the
  # peer architecture: a valid recipe whose arch=() excludes $arch is
  # unsupported, not broken.
  local peer="x86_64"
  [[ "$arch" == "x86_64" ]] && peer="aarch64"
  out=$(cd "$pkgdir" && env -u OMARCHY_SRC CARCH="$peer" bash -c '
    unset arch
    source ./PKGBUILD >/dev/null 2>&1 || exit 1
    (( ${#arch[@]} )) || exit 1
    for a in "${arch[@]}"; do
      [[ -n "$a" ]] || exit 1
    done
    printf "%s\n" "${arch[*]}"
  ') || return 1
  [[ -n "$out" ]] || return 1
  case " $out " in
    *" any "* | *" $arch "*) return 1 ;;
    *) printf '%s\n' "$out"; return 0 ;;
  esac
}

package_supports_arch() {
  local pkgdir="$1"
  local target="${2:-${ARCH:-x86_64}}"
  local arches

  arches=$(package_arches "$pkgdir" "$target") || return 1
  case " $arches " in
    *" any "* | *" $target "*) return 0 ;;
    *) return 1 ;;
  esac
}

# The channel DB indexes only its newest version, but older published archives
# remain immutable. The build planner must skip an existing filename even when
# the checkout differs from the version currently indexed.
package_version_is_published() {
  local repo_dir="$1" package="$2" version="$3" target="$4" path
  for path in "$repo_dir/$package-$version-$target.pkg.tar."* \
              "$repo_dir/$package-$version-any.pkg.tar."*; do
    [[ -f "$path" && "$path" != *.sig ]] && return 0
  done
  return 1
}

# A pinned package's version is set per release by bin/omarchy-release on the
# rc branch, not by whatever the current checkout happens to say. Only the
# release-candidate build (release-rc.yml, which sets OMARCHY_RC_PINS=1 after
# taking the rc branch's pins) may build it for rc; otherwise master's shipped
# pins would try to overwrite an in-flight RC with an older version.
package_is_pinned() {
  local pkgdir="$1" metadata
  metadata=$(metadata_file_for_dir "$pkgdir")
  [[ -f "$metadata" ]] || return 1
  [[ "$(jq -r 'if has("pinned") then .pinned else false end' "$metadata")" == "true" ]]
}

package_builds_for_mirror() {
  local pkgdir="$1"
  local mirror="$2"

  package_has_pkgbuild "$pkgdir" || return 1
  package_has_metadata "$pkgdir" || return 1

  # Every package publishes to edge. The fast ring also publishes to rc and
  # stable at merge; everything else reaches them through bin/promote-channel.
  case "$mirror" in
    edge)
      return 0
      ;;
    rc)
      # Fast-ring packages build for rc natively rather than being copied from
      # stable: the rc channel's Arch base can be sitting anywhere between
      # stable's snapshot and edge's, so an artifact linked against stable's
      # libraries is not necessarily correct for rc.
      package_is_pinned "$pkgdir" && { [[ -n "${OMARCHY_RC_PINS:-}" ]]; return; }
      package_is_fast_ring "$pkgdir"
      ;;
    stable)
      package_is_pinned "$pkgdir" && return 1
      package_is_fast_ring "$pkgdir"
      ;;
    *)
      return 1
      ;;
  esac
}

# Whether bin/promote-channel may carry this package into the given channel:
# any package not built there natively. Native builds are authoritative —
# advancing over them could pair a published filename with different bytes,
# which the R2 cache would never recover from.
package_moves_to_channel() {
  local pkgdir="$1" channel="$2"
  # Pinned packages build natively in rc from the release pin. That the
  # advancing environment lacks OMARCHY_RC_PINS (so *it* may not build them)
  # does not make the edge copy movable over the pin's artifact — edge's
  # version can be ahead of the in-flight RC.
  [[ "$channel" == "rc" ]] && package_is_pinned "$pkgdir" && return 1
  ! package_builds_for_mirror "$pkgdir" "$channel"
}

package_dirs() {
  [[ -d "$PKGBUILDS_DIR" ]] || return 0

  find "$PKGBUILDS_DIR" -mindepth 1 -maxdepth 1 -type d -print | sort | while IFS= read -r pkgdir; do
    package_has_pkgbuild "$pkgdir" || continue
    package_has_metadata "$pkgdir" || continue
    echo "$pkgdir"
  done
}

_package_probe() { # _package_probe <pkgdir> <arch> -> "<pkgbase>TAB<arches>"
  CDPATH="" cd -- "$1" && env -u OMARCHY_SRC CARCH="$2" bash -c '
    unset pkgbase pkgname arch
    source ./PKGBUILD >/dev/null 2>&1 && _b=${pkgbase:-${pkgname[0]:-}} && [[ -n $_b ]] ||
      { IFS=" "; printf "arch:%s\n" "${arch[*]-}"; exit 3; }
    [[ $_b =~ ^[A-Za-z0-9@_+][A-Za-z0-9@._+-]*$ && ${#arch[@]} -gt 0 ]] || exit 1
    for _a in "${arch[@]}"; do [[ $_a =~ ^[A-Za-z0-9_]+$ ]] || exit 1; done
    IFS=" "; printf "%s\t%s\n" "$_b" "${arch[*]}"
  ' </dev/null
}

_package_probe_arch() { # _package_probe_arch <pkgdir> <arch> -> "<pkgbase>TAB<arches>"
  local _st=0 _info _peer _arches
  _info=$(_package_probe "$1" "$2") || _st=$?
  if (( _st == 0 )) && [[ $_info == ?*$'\t'?* ]]; then
    printf '%s\n' "$_info"
    return 0
  fi
  if (( _st == 3 )) && [[ $_info =~ ^arch:[A-Za-z0-9_]+(\ [A-Za-z0-9_]+)*$ && " ${_info#arch:} " != *" any "* && " ${_info#arch:} " != *" $2 "* ]]; then
    _peer=x86_64; [[ $2 == x86_64 ]] && _peer=aarch64
    if _info=$(_package_probe "$1" "$_peer") && [[ $_info == ?*$'\t'?* ]]; then
      _arches=${_info#*$'\t'}
      if [[ " $_arches " == *" $_peer "* && " $_arches " != *" any "* && " $_arches " != *" $2 "* ]]; then
        printf '%s\n' "$_info"
        return 0
      fi
    fi
  fi
  echo "Cannot read pkgbuilds/${1##*/}/PKGBUILD for $2" >&2
  return 1
}

# Populate associative array <map_var> keyed by "<arch>/<pkgbase>" for one or
# more architectures. Recipes that do not build an architecture are stored as
# "" so callers distinguish unsupported recipes from unknown names while
# [[ -n ${map[$k]:-} ]] matches supported ones. Resolves arch=(any) via the
# first CI arch so it matches build-matrix across all architectures; fails
# closed on unreadable PKGBUILDs or ambiguous recipes.
package_load_recipe_map() {
  local -n _map=$1
  shift
  (( $# > 0 )) || { echo "No architectures specified" >&2; return 1; }
  local _list _pkgdir _arch _ref_info _ref_ok _info _base _arches _key
  local _ref=${CI_ARCHES:-x86_64}
  _ref=${_ref%% *}
  local -a _pkgdirs=()

  [[ -d "$PKGBUILDS_DIR" ]] || { echo "Failed to scan $PKGBUILDS_DIR" >&2; return 1; }
  _list=$(package_dirs) && [[ -n $_list ]] || { echo "No recipes found under $PKGBUILDS_DIR" >&2; return 1; }
  mapfile -t _pkgdirs <<<"$_list"

  for _pkgdir in "${_pkgdirs[@]}"; do
    _ref_info="" _ref_ok=0
    if _ref_info=$(_package_probe_arch "$_pkgdir" "$_ref" 2>/dev/null); then
      _ref_ok=1
    fi
    for _arch in "$@"; do
      if (( _ref_ok )) && [[ " ${_ref_info#*$'\t'} " == *" any "* || $_arch == "$_ref" ]]; then
        _info=$_ref_info
      else
        _info=$(_package_probe_arch "$_pkgdir" "$_arch") || return 1
      fi
      _base=${_info%%$'\t'*}
      _arches=${_info#*$'\t'}
      _key="$_arch/$_base"
      case " $_arches " in
        *" any "* | *" $_arch "*)
          if [[ -n ${_map[$_key]:-} ]]; then
            echo "Ambiguous recipes for $_base on $_arch: pkgbuilds/${_map[$_key]##*/} and pkgbuilds/${_pkgdir##*/}" >&2
            return 1
          fi
          _map[$_key]=$_pkgdir
          ;;
        *)
          if [[ -z ${_map[$_key]+set} ]]; then _map[$_key]=""; fi
          ;;
      esac
    done
  done
}

package_has_upstream_hook() {
  local pkgdir="$1"
  [[ -f "$pkgdir/.omarchy/upstream.sh" ]]
}

package_has_upstream_provider() {
  local pkgdir="$1" metadata
  metadata=$(metadata_file_for_dir "$pkgdir")
  [[ -f "$metadata" ]] || return 1
  # Any upstream key counts, valid or not: a malformed declaration must reach
  # bin/sync-upstream and fail loudly there, not vanish from discovery.
  jq -e 'has("upstream")' "$metadata" >/dev/null
}

packages_for_upstream_sync() {
  package_dirs | while IFS= read -r pkgdir; do
    if package_has_upstream_hook "$pkgdir" || package_has_upstream_provider "$pkgdir"; then
      basename "$pkgdir"
    fi
  done
}

# Upstream updates travel in two disjoint package groups. "auto_merge": true
# selects the hourly group; the rest are checked every six hours. Both open
# PRs and auto-merge them when CI passes. The historical CLI lane names stay
# compatible, but "reviewed" no longer implies a manual merge.
package_auto_merge() {
  local pkgdir="$1" metadata
  metadata=$(metadata_file_for_dir "$pkgdir")
  [[ -f "$metadata" ]] || return 1
  [[ "$(jq -r 'if has("auto_merge") then .auto_merge else false end' "$metadata")" == "true" ]]
}

# "sync_cadence": "five-minute" moves an auto-merged package out of the hourly
# group into one checked every five minutes: the dev packages that follow
# omarchy's quattro branch, so a merge there reaches dev installs in minutes.
package_five_minute() {
  local pkgdir="$1" metadata
  metadata=$(metadata_file_for_dir "$pkgdir")
  [[ -f "$metadata" ]] || return 1
  [[ "$(jq -r '.sync_cadence // ""' "$metadata")" == "five-minute" ]]
}

# "review": true holds a package's update PRs for a maintainer: they open as
# drafts and nothing arms auto-merge. Marking one ready for review hands it to
# auto-merge-pr.yml, which lands it once CI passes.
package_review_bumps() {
  local pkgdir="$1" metadata
  metadata=$(metadata_file_for_dir "$pkgdir")
  [[ -f "$metadata" ]] || return 1
  [[ "$(jq -r 'if has("review") then .review else false end' "$metadata")" == "true" ]]
}

# package_in_lane <pkgdir> <reviewed|auto-merge|five-minute|all>
package_in_lane() {
  local pkgdir="$1" lane="$2"
  case "$lane" in
    all | "") return 0 ;;
    auto-merge) package_auto_merge "$pkgdir" && ! package_five_minute "$pkgdir" ;;
    five-minute) package_five_minute "$pkgdir" ;;
    reviewed) ! package_auto_merge "$pkgdir" ;;
    *) echo "invalid lane: $lane (expected reviewed, auto-merge, five-minute, or all)" >&2; return 2 ;;
  esac
}

# Packages that must be rebuilt when a dependency they link against changes,
# even though nothing in their own source moved. `rebuild_on` names those
# dependencies; `rebuilt_against` records the versions the checked-in pkgrel was
# last bumped for.
package_rebuild_triggers() {
  local pkgdir="$1"
  local metadata

  metadata=$(metadata_file_for_dir "$pkgdir")
  [[ -f "$metadata" ]] || return 0

  jq -r '(.rebuild_on // [])[]' "$metadata"
}

package_has_rebuild_triggers() {
  local pkgdir="$1"
  [[ -n "$(package_rebuild_triggers "$pkgdir")" ]]
}



packages_for_unscoped_build() {
  local mirror="$1"
  local arch="${2:-${ARCH:-x86_64}}"

  package_dirs | while IFS= read -r pkgdir; do
    if package_builds_for_mirror "$pkgdir" "$mirror" &&
      ! package_build_skipped "$pkgdir" &&
      package_supports_arch "$pkgdir" "$arch"; then
      basename "$pkgdir"
    fi
  done
}

package_extract_vcs_hash_from_version() {
  local version="$1"
  local version_no_pkgrel="${version%-*}"
  local candidate hash=""

  # Drop an epoch prefix before scanning for commit-looking components.
  if [[ "$version_no_pkgrel" == *:* ]]; then
    version_no_pkgrel="${version_no_pkgrel#*:}"
  fi

  while IFS= read -r candidate; do
    # Prefer candidates explicitly prefixed with `g`, but also accept bare hex
    # hashes that contain at least one a-f character (e.g. r21251.626ee68).
    if [[ "$candidate" == g* || "$candidate" =~ [a-f] ]]; then
      hash="${candidate#g}"
    fi
  done < <(echo "$version_no_pkgrel" | grep -oE 'g?[a-f0-9]{7,40}')

  [[ -n "$hash" ]] && echo "${hash:0:7}"
}

package_first_git_source() {
  local pkgdir="$1"
  local arch="${2:-${ARCH:-x86_64}}"

  (cd "$pkgdir" && env -u OMARCHY_SRC CARCH="$arch" bash -c '
    source ./PKGBUILD >/dev/null 2>&1
    arch_source="source_${CARCH}[@]"
    for s in "${source[@]}" "${!arch_source}"; do
      url="${s#*::}"
      [[ "$url" == git+* ]] && { echo "${url#git+}"; break; }
    done')
}

package_git_upstream_hash() {
  local full=0
  if [[ "${1:-}" == "--full" ]]; then
    full=1
    shift
  fi
  local pkgdir="$1"
  local source_spec source_url fragment ref hash

  source_spec=$(package_first_git_source "$pkgdir") || return 1
  [[ -n "$source_spec" ]] || return 1

  source_url="${source_spec%%#*}"
  fragment=""
  if [[ "$source_spec" == *"#"* ]]; then
    fragment="${source_spec#*#}"
  fi

  case "$fragment" in
    "")
      hash=$(git ls-remote "$source_url" HEAD 2>/dev/null | awk 'NR == 1 { print $1 }')
      ;;
    branch=*)
      ref="${fragment#branch=}"
      [[ -n "$ref" ]] || return 1
      hash=$(git ls-remote "$source_url" "refs/heads/$ref" 2>/dev/null | awk 'NR == 1 { print $1 }')
      ;;
    tag=*)
      ref="${fragment#tag=}"
      [[ -n "$ref" ]] || return 1
      hash=$(git ls-remote "$source_url" "refs/tags/$ref^{}" "refs/tags/$ref" 2>/dev/null | awk '
        $2 ~ /\^\{\}$/ { print $1; found=1; exit }
        NR == 1 { first=$1 }
        END { if (!found && first != "") print first }
      ')
      ;;
    commit=*)
      ref="${fragment#commit=}"
      [[ "$ref" =~ ^[a-f0-9]{7,40}$ ]] || return 1
      hash="$ref"
      ;;
    *)
      return 1
      ;;
  esac

  [[ -n "$hash" ]] || return 1
  if (( full )); then
    echo "$hash"
  else
    echo "${hash:0:7}"
  fi
}

validate_package_metadata() {
  local pkgdir="$1"
  local metadata pkg has_hook=0 res
  pkg=$(basename "$pkgdir")
  metadata=$(metadata_file_for_dir "$pkgdir")
  [[ -f "$metadata" ]] || { echo "missing metadata: $metadata"; return 1; }
  [[ -f "$pkgdir/.omarchy/upstream.sh" ]] && has_hook=1

  res=$(jq -r --arg pkg "$pkg" --argjson has_hook "$has_hook" '
    def valid_sources:
      type == "object" and length > 0 and (to_entries | all(
        (.key | test("\\A[a-z0-9_]+\\z"))
        and (.value | type == "array" and length > 0 and all(type == "string" and length > 0))
      ));
    def valid_assets:
      type == "object" and length > 0 and (to_entries | all(
        (.key | test("\\A[a-z0-9_]+\\z"))
        and (.value |
          (type == "string" and length > 0)
          or (type == "array" and length > 0 and all(type == "string" and length > 0) and (unique | length) == length)
        )
      ));
    def version_map:
      type == "object" and (to_entries | all(.value | type == "string" and length > 0));
    def min_age_ok:
      if has("min_release_age") | not then true
      elif (.min_release_age | type) == "string" or (.min_release_age | type) == "number" then
        (.min_release_age | tostring) as $s | ($s != "" and ($s | test("\\A[0-9]{1,9}[smhd]?\\z")))
      else false end;
    def upstream_ok:
      if has("upstream") | not then true
      elif (.upstream | type) != "object" then false
      else .upstream |
        ([has("github"), has("git_tags"), has("npm"), has("debian"), has("watch")] | map(select(.)) | length) == 1
        and if has("watch") then (.watch | type == "object")
        elif has("github") then
          (.github | type == "string" and test("\\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\\z"))
          and (if has("checksums") then (.checksums | type == "string" and length > 0) else true end)
          and (if has("digests") then (.digests | type == "boolean") else true end)
          and (if has("latest_only") then (.latest_only | type == "boolean") else true end)
          and (has("checksums") != (has("digests") and .digests == true))
          and (.assets | valid_assets)
          and (if has("sources") then
            (.sources | valid_sources)
            and ((.assets | keys) as $assets | (.sources | keys) as $sources | ($assets - $sources | length) == ($assets | length))
          else true end)
        elif has("git_tags") then
          (.git_tags | type == "string" and test("\\Ahttps://[^[:space:]]+\\.git\\z"))
          and (.tag_pattern | type == "string" and (split("{pkgver}") | length) == 2)
          and (.sources | valid_sources)
        elif has("npm") then
          (.npm | type == "string" and test("\\A(@[a-z0-9_.-]+/)?[a-z0-9_.-]+\\z"))
          and ((.dist_tag // "latest") | type == "string" and test("\\A[a-z0-9_.-]+\\z"))
          and (.sources | valid_sources)
        else
          (.debian | type == "string" and test("\\Ahttps://[^[:space:]]+\\z"))
          and (.package | type == "string" and test("\\A[a-z0-9][a-z0-9+.-]*\\z"))
          and (.sources | valid_sources)
        end
      end;
    def rebuilt_against_shape_ok:
      (.rebuilt_against // {}) as $record |
      ($record | version_map) or
        (($record | type) == "object"
         and ((($record | keys) - ["x86_64", "aarch64"]) | length == 0)
         and ($record | to_entries | all(.value | version_map)));
    def rebuilt_against_keys_ok:
      (.rebuild_on // []) as $triggers |
      (.rebuilt_against // {}) as $record |
      if ($record | to_entries | all(.value | type == "string")) then
        ((($record | keys) - $triggers) | length == 0)
      else
        ($record | to_entries | all((((.value | keys) - $triggers) | length) == 0))
      end;

    (.source // "") as $source |
    (.release_ring // "") as $ring |
    ((.auto_merge // false) == true) as $auto_merge |
    ((.sync_cadence // "") == "five-minute") as $five_min |
    ((.review // false) == true) as $review |
    (has("upstream") or $has_hook == 1) as $has_upstream |

    if ($source != "aur" and $source != "local") then
      "ERR:invalid source for \($pkg): \($source)"
    elif (has("sync") and (.sync | type) != "boolean") then
      "ERR:invalid sync for \($pkg): must be boolean"
    elif (has("skip_build") and (.skip_build | type) != "boolean") then
      "ERR:invalid skip_build for \($pkg): must be boolean"
    elif (has("aur") and (.aur | type) != "string") then
      "ERR:invalid aur for \($pkg): must be string"
    elif ($ring != "" and $ring != "fast") then
      "ERR:invalid release_ring for \($pkg): \($ring)"
    elif (has("pinned") and (.pinned | type) != "boolean") then
      "ERR:invalid pinned for \($pkg): must be boolean"
    elif has("channels") then
      "ERR:invalid channels for \($pkg): channels is gone; every package publishes to edge and moves on by promotion, or set \"release_ring\": \"fast\""
    elif (min_age_ok | not) then
      "ERR:invalid min_release_age for \($pkg): must be a number with optional s/m/h/d suffix"
    elif (has("auto_merge") and (.auto_merge | type) != "boolean") then
      "ERR:invalid auto_merge for \($pkg): must be boolean"
    elif ($auto_merge and ($has_upstream | not)) then
      "ERR:invalid auto_merge for \($pkg): only an upstream watch, provider, or hook can be auto-merged"
    elif (has("lockstep") and ((.lockstep | type == "string" and test("\\A[a-z0-9-]+\\z")) | not)) then
      "ERR:invalid lockstep for \($pkg): must name a group in lowercase letters, digits and dashes"
    elif (has("sync_cadence") and .sync_cadence != "five-minute") then
      "ERR:invalid sync_cadence for \($pkg): the only cadence is \"five-minute\""
    elif ($five_min and ($auto_merge | not)) then
      "ERR:invalid sync_cadence for \($pkg): only an auto-merged package syncs every five minutes"
    elif (has("review") and (.review | type) != "boolean") then
      "ERR:invalid review for \($pkg): must be boolean"
    elif ($review and $auto_merge) then
      "ERR:invalid review for \($pkg): a reviewed package cannot also set auto_merge"
    elif ($review and ($has_upstream | not)) then
      "ERR:invalid review for \($pkg): only an upstream watch, provider, or hook opens update PRs"
    elif (upstream_ok | not) then
      "ERR:invalid upstream for \($pkg): configure exactly one valid github, git_tags, npm, debian, or watch provider"
    elif (has("pkgrel") and (.pkgrel | type) != "object") then
      "ERR:invalid pkgrel for \($pkg): must be an object with optional suffix/offset"
    elif (((.pkgrel // {}) | type == "object" and ((.suffix // 1) | type == "number" and floor == . and . >= 1) and ((.offset // 0) | type == "number" and floor == . and . >= 0)) | not) then
      "ERR:invalid pkgrel for \($pkg): must be an object with optional integer suffix >= 1 and offset >= 0"
    elif (((.upstream_commit // "") | type == "string") | not) then
      "ERR:invalid upstream_commit for \($pkg): must be a string"
    elif (((.rebuild_on // []) | type == "array" and all(type == "string" and length > 0)) | not) then
      "ERR:invalid rebuild_on for \($pkg): must be an array of package names"
    elif ($ring == "fast" and ((.rebuild_on // []) | length > 0)) then
      "ERR:invalid release_ring for \($pkg): a package with rebuild_on cannot be on the fast ring"
    elif (rebuilt_against_shape_ok | not) then
      "ERR:invalid rebuilt_against for \($pkg): must map architectures to package-version maps"
    elif (rebuilt_against_keys_ok | not) then
      "ERR:invalid rebuilt_against for \($pkg): records a package that rebuild_on does not name"
    elif ((.upstream // null) | type == "object" and has("watch")) then
      "WATCH"
    else
      "OK"
    end
  ' "$metadata") || return 1

  case "$res" in
    OK) return 0 ;;
    WATCH)
      python3 -S "${BASH_SOURCE[0]%/*}/upstream-watch.py" validate "$pkgdir" || return 1
      return 0
      ;;
    ERR:*)
      echo "${res#ERR:}"
      return 1
      ;;
    *)
      echo "invalid metadata for $pkg: empty or non-object JSON"
      return 1
      ;;
  esac
}

# The runner an entry builds on, as the JSON list runs-on takes. x86_64 builds
# on the droplet pool. aarch64 builds natively on GitHub's arm64 runner (4
# vCPU), except a kernel: there the compile is 95 of 105 minutes, so it goes
# to Namespace's Apple-backed runner (Linux on Apple Silicon, 12 vCPU), where
# the whole job takes 24. Its cores are the fast ones: the 32-core AmpereOne
# runner took 66. A kernel is a package named linux-*; the firmware and pkgbase
# shim packages share the prefix and build in seconds, so they stay put.
# On x86_64, chromium* goes to the large pool (64 vCPU, 128 GB): on a 64 GB
# builder its build was killed for memory at step 23,398 of 58,051
# (omarchy-pkgs #3426). An x86_64 kernel goes there for time: linux-omarchy
# builds in 626 s on it and 932 s on 32 vCPU. linux-omarchy-bore compiles
# nothing, so it stays put.
# The architecture a package's build runs on for a target architecture.
# Usually the target itself, natively or under QEMU. Chromium's DEPS pins its
# clang, Rust and Node for x64 hosts only, so its aarch64 build cross-compiles
# on x86_64, as Google builds Chrome for Linux arm64. bin/build then runs the
# builder image of this architecture and build/build.sh cross-builds.
package_build_host() {
  local name="$1" arch="$2"

  case "$name:$arch" in
  chromium:aarch64 | mesa-aurora-fex-guest:aarch64) echo x86_64 ;;
  *) echo "$arch" ;;
  esac
}

package_runner() {
  local name="$1" arch="$2"

  if [[ $(package_build_host "$name" "$arch") != aarch64 ]]; then
    case "$name" in
    linux-firmware-* | linux-*-shim | linux-omarchy-bore) echo '["self-hosted","omarchy-builder"]' ;;
    chromium* | linux-*) echo '["self-hosted","omarchy-builder-large"]' ;;
    *) echo '["self-hosted","omarchy-builder"]' ;;
    esac
    return
  fi
  case "$name" in
  linux-firmware-* | linux-*-shim) echo '["ubuntu-24.04-arm"]' ;;
  linux-*) echo '["namespace-profile-arm64-linux-apple-12x32"]' ;;
  *) echo '["ubuntu-24.04-arm"]' ;;
  esac
}
