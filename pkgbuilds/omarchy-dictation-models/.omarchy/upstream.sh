#!/bin/bash
# Every release attaches the models, changed or not. They are a 480 MB download, so
# only a release that changed them is an update.
set -euo pipefail

release=$(curl -fsSL https://api.github.com/repos/omacom/omarchy-dictation/releases/latest)
jq -e --rawfile recipe PKGBUILD '
  (.assets | map({(.name): .digest | ltrimstr("sha256:")}) | add) as $digest
  | [$digest["speech.gguf", "cleanup.bin"] // error("a model is missing")] as $sums
  | if all($sums[]; . as $sum | $recipe | contains($sum)) then {}
    else {pkgver: .tag_name | ltrimstr("v"), sha256sums: {any: $sums}, published_at} end
' <<<"$release"
