#!/usr/bin/env bash
set -euo pipefail

REPO_URL="https://electric-otter@git.code.sf.net/p/hexcode-app/code"
DIR="hexcode-app-code"

echo "==> Hexcode installer"

if [ -d "$DIR/.git" ]; then
  echo "==> Existing install found, updating..."
  git -C "$DIR" pull --ff-only
else
  echo "==> Cloning $REPO_URL ..."
  git clone "$REPO_URL" "$DIR"
fi

cd "$DIR"

echo "==> Installing dependencies..."
npm install

# launcher: checks for updates on startup, then runs in background
cat > ./run.sh << 'LAUNCH'
#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

check_update() {
  git fetch --quiet origin 2>/dev/null || return 0
  LOCAL=$(git rev-parse HEAD 2>/dev/null || echo "")
  REMOTE=$(git rev-parse @{u} 2>/dev/null || echo "")
  if [ -n "$LOCAL" ] && [ -n "$REMOTE" ] && [ "$LOCAL" != "$REMOTE" ]; then
    echo "==> Update available. Pulling..."
    git pull --ff-only && npm install
  fi
}

# check on startup
check_update

# check in the background (every 30 minutes)
(
  while true; do
    sleep 1800
    check_update >/dev/null 2>&1 || true
  done
) &
UPDATER_PID=$!
trap 'kill "$UPDATER_PID" 2>/dev/null || true' EXIT

# start hexcode (adjust entry point if needed)
if [ -f package.json ] && npm run | grep -q " start"; then
  npm start -- "$@"
else
  echo "Hexcode is installed in $ROOT"
  echo "Run it with the project's start command."
  wait
fi
LAUNCH
chmod +x ./run.sh

echo ""
echo "==> Installed. Run:"
echo "    cd $DIR && ./run.sh"
echo ""
echo "The launcher checks for updates on startup and in the background."
