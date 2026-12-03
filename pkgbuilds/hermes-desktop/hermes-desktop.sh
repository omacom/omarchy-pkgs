#!/bin/bash
set -euo pipefail

unset ELECTRON_RUN_AS_NODE PYTHONPATH PYTHONHOME

hermes_home=$(realpath -ms -- "${HERMES_HOME:-$HOME/.hermes}")
parent=${hermes_home%/*}
if [[ ${parent##*/} == [Pp][Rr][Oo][Ff][Ii][Ll][Ee][Ss] ]]; then
  hermes_home=${parent%/*}
  hermes_home=${hermes_home:-/}
fi
export HERMES_HOME="$hermes_home"
runtime="$hermes_home/hermes-agent"
# electron-builder names the app linux-unpacked on x86_64 and
# linux-arm64-unpacked on aarch64, and an ARM runtime can hold both: one seeded
# under the x86_64 name, then the one `hermes update` rebuilt beside it. Like
# Hermes itself, open the newest.
native=""
for candidate in "$runtime"/apps/desktop/release/{linux-unpacked,linux-arm64-unpacked}/Hermes; do
  if [[ -x $candidate && ( -z $native || $candidate -nt $native ) ]]; then
    native=$candidate
  fi
done
# Current runtimes publish their CLI as .hermes/bin/hermes and keep their
# environments under installs/; older ones had a venv inside the checkout.
cli="$runtime/.hermes/bin/hermes"
[[ -x $cli ]] || cli="$runtime/venv/bin/hermes"
if [[ -z $native || ! -x $cli ]]; then
  # The packaged app pins its first-launch install to its release only into an
  # empty directory. A checkout with no command and no bootstrap marker is a
  # bootstrap that stopped early; given to the packaged app, it is updated to
  # today's upstream main and set up with this release's installer, which
  # stops working as upstream moves on, and that is retried without end. It
  # is reported instead: Omarchy's installer sets it up from the release.
  if [[ -e $runtime/.git && ! -x $cli && ! -f $runtime/.hermes-bootstrap-complete ]]; then
    message="Hermes Desktop found an unfinished Hermes at $runtime, which the packaged app cannot finish. Run 'omarchy install hermes cli --now' to set it up, then open Hermes again."
    echo "$message" >&2
    if command -v notify-send >/dev/null 2>&1; then
      notify-send --app-name='Hermes Desktop' 'Hermes Desktop' "$message" 2>/dev/null || true
    fi
    exit 1
  fi
  native=/opt/hermes-desktop/Hermes
  # Only the packaged app, built from the release commit rather than the runtime's
  # checkout, is told to skip an existing Hermes.
  export HERMES_DESKTOP_IGNORE_EXISTING=${HERMES_DESKTOP_IGNORE_EXISTING:-1}
fi

# Both app locations use namespaces, never a user-writable setuid helper.
if ! timeout 5 unshare --user --map-root-user true 2>/dev/null; then
  echo "Hermes Desktop requires working unprivileged user namespaces for its sandbox." >&2
  exit 1
fi

# Current launchers expose their store interpreter through a read-only machine
# boundary. Use that interpreter to ask PM for the committed dependency venv;
# a venv/ still in the checkout predates it and is only the fallback.
runtime_python=""
if [[ -x $runtime/.hermes/bin/hermes ]]; then
  runtime_command=$("$runtime/.hermes/bin/hermes" --print-runtime-command 2>/dev/null || true)
  store_python=$(/usr/bin/python - "$runtime_command" <<'PY' 2>/dev/null || true
import json
import sys

command = json.loads(sys.argv[1])
if isinstance(command, list) and command and isinstance(command[0], str):
    print(command[0])
PY
  )
  if [[ -x $store_python ]]; then
    runtime_python=$("$store_python" -I - "$runtime" <<'PY' 2>/dev/null || true
from pathlib import Path
import sys

runtime = Path(sys.argv[1])
sys.path.insert(0, str(runtime))
from pm.environments import committed_venv

environment = committed_venv(runtime)
if environment is not None:
    print(environment / "bin/python")
PY
    )
  fi
fi
[[ -x $runtime_python ]] || runtime_python="$runtime/venv/bin/python"

python=/usr/bin/python
if [[ -n $runtime_python && -x $runtime_python && -f $runtime/hermes_cli/main.py ]]; then
  python="$runtime_python"
else
  runtime=""
fi
exec "$python" - "$native" "$runtime" "$@" <<'PY'
import os
from pathlib import Path
import sys

native, runtime, *args = sys.argv[1:]
env = os.environ.copy()
flags, gpu, store, ozone, a11y = [], "auto", "auto", "auto", True
if runtime:
    sys.path.insert(0, runtime)
    try:
        # Upstream moved the helper out of main after the packaged release.
        if Path(runtime, "hermes_cli/main_desktop.py").is_file():
            from hermes_cli.main_desktop import _desktop_launch_options
        else:
            from hermes_cli.main import _desktop_launch_options
        from hermes_constants import with_hermes_node_path

        # Newer runtimes append renderer_accessibility; the packaged release returns four.
        flags, gpu, store, ozone, *extra = _desktop_launch_options()
        if extra:
            a11y = extra[0]
        env = with_hermes_node_path(env)
    except ImportError:
        print("Could not load Hermes desktop settings; using launch defaults.", file=sys.stderr)

env["HERMES_DESKTOP_CWD"] = os.getcwd()
if gpu != "auto":
    env.setdefault("HERMES_DESKTOP_DISABLE_GPU", gpu)
if ozone != "auto":
    env.setdefault("ELECTRON_OZONE_PLATFORM_HINT", ozone)
env.setdefault("HERMES_DESKTOP_PASSWORD_STORE", store if store != "auto" else "gnome-libsecret")
# The app keeps its accessibility tree on unless told otherwise, so bridge only the opt-out.
if not a11y:
    env.setdefault("HERMES_DESKTOP_RENDERER_ACCESSIBILITY", "0")

# Explicit config, environment and command-line choices override the Wayland default.
if (env.get("WAYLAND_DISPLAY") or env.get("XDG_SESSION_TYPE") == "wayland") and (
    "ELECTRON_OZONE_PLATFORM_HINT" not in env
    and not any(arg.startswith(("--ozone-platform=", "--ozone-platform-hint=")) for arg in flags + args)
):
    flags.insert(0, "--ozone-platform=wayland")
os.execve(native, [native, "--disable-setuid-sandbox", *flags, *args], env)
PY
