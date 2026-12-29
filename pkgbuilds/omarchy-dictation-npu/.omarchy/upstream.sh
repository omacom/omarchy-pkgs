#!/bin/bash
# Every release attaches the network, changed or not. It is a 330 MB download, so
# only a release that changed it or the library's source is an update.
set -euo pipefail

repo=omacom/omarchy-dictation
current=$(awk -F= '/^pkgver=/ { print $2 }' PKGBUILD)
release=$(curl -fsSL "https://api.github.com/repos/$repo/releases/latest")
tag=$(jq -r .tag_name <<<"$release")
source_of() { curl -fsSL "https://raw.githubusercontent.com/$repo/$1/src/npu.c" | sha256sum; }
before=$(source_of "v$current")
after=$(source_of "$tag")
archive=$(curl -fsSL "https://github.com/$repo/archive/refs/tags/$tag.tar.gz" | sha256sum)

jq -e --rawfile recipe PKGBUILD --arg archive "${archive%% *}" --argjson same "$([[ $before == "$after" ]] && echo true || echo false)" '
  (.assets | map({(.name): .digest | ltrimstr("sha256:")}) | add) as $digest
  | [$digest["speech-npu.xml", "speech-npu.bin"] // error("the network is missing")] as $sums
  | if $same and all($sums[]; . as $sum | $recipe | contains($sum)) then {}
    else {pkgver: .tag_name | ltrimstr("v"), sha256sums: {any: [$archive, $sums[]]}, published_at} end
' <<<"$release"
