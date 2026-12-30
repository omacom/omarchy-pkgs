#!/bin/bash
# Every release attaches the models, changed or not. They are a 480 MB download, so
# only a release that changed them is an update.
set -euo pipefail

mapfile -t others < <(grep -oE '\b[0-9a-f]{64}\b' PKGBUILD | tail -n +3) # what doesn't come from the release
release=$(curl -fsSL https://api.github.com/repos/omacom/omarchy-dictation/releases/latest)
jq -e --rawfile recipe PKGBUILD '
  (.assets | map({(.name): .digest | ltrimstr("sha256:")}) | add) as $digest
  | [$digest["speech.gguf", "cleanup.bin"] // error("a model is missing")] as $sums
  | if all($sums[]; . as $sum | $recipe | contains($sum)) then {}
    else {pkgver: .tag_name | ltrimstr("v"), sha256sums: {any: ($sums + $ARGS.positional)}, published_at} end
' --args "${others[@]}" <<<"$release"
