#!/bin/bash
# omarchy-voice-models.sh: download the MLX voice model, separate from the
# offline runtime. The package installs nothing model-shaped; this step is
# run explicitly (or by a scheduled job) on a machine with network access.
# Pinning: the model id and revision live in voice-models.env so every
# machine in the fleet resolves the same snapshot.
set -euo pipefail

ENV_FILE=${OMARCHY_VOICE_ENV_FILE:-/usr/lib/omarchy-mlx/voice-models.env}
VENV=${OMARCHY_VOICE_VENV:-/usr/lib/omarchy-mlx/venv}
MODELS_DIR=${OMARCHY_VOICE_MODELS_DIR:-/usr/lib/omarchy-mlx/models}

# shellcheck disable=SC1090
source "$ENV_FILE"
: "${OMARCHY_VOICE_MODEL:?set OMARCHY_VOICE_MODEL in $ENV_FILE}"
: "${OMARCHY_VOICE_REVISION:?set OMARCHY_VOICE_REVISION in $ENV_FILE}"

mkdir -p "$MODELS_DIR"
"$VENV/bin/python" - "$OMARCHY_VOICE_MODEL" "$OMARCHY_VOICE_REVISION" "$MODELS_DIR" <<'PY'
import sys
model, revision, models_dir = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    from huggingface_hub import snapshot_download
except ImportError as e:
    print(f"omarchy-voice-models: huggingface_hub missing from the venv ({e}); "
          "install it into /usr/lib/omarchy-mlx/venv first", file=sys.stderr)
    raise SystemExit(1)
path = snapshot_download(
    repo_id=model,
    revision=revision,  # pinned revision: every machine gets the same bytes
    local_dir=models_dir,
)
print(f"omarchy-voice-models: {model}@{revision} -> {path}")
PY
chmod -R a+rX "$MODELS_DIR"
echo "done: models under $MODELS_DIR"
