#!/bin/bash
# Validate the committed OSTree payload for the supported runtime branch.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
python3 "$here/validate-repository.py" --repo "${1:?repository path required}" \
  --commit "${2:?exact Mesa commit required}"
