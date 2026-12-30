#!/bin/bash
set -euo pipefail

PKG_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

bash -n "$PKG_DIR/aurora-flatpak-gl"
bash -n "$PKG_DIR/build-extension.sh"
bash -n "$PKG_DIR/validate-repo.sh"
bash -n "$PKG_DIR/aurora-flatpak-gl.install"
bash -n "$PKG_DIR/aurora-flatpak-gl.sh"
python3 -B -c 'import ast, pathlib, sys; [ast.parse(pathlib.Path(p).read_text()) for p in sys.argv[1:]]' \
  "$PKG_DIR/user-gl.py" "$PKG_DIR/validate-repository.py"

python3 -B - "$PKG_DIR" <<'PY'
import importlib.util
import json
import os
import stat
import struct
import sys
import tempfile
from pathlib import Path
from unittest import mock

pkg_dir = Path(sys.argv[1])

def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

user_gl = load_module("user_gl", pkg_dir / "user-gl.py")
validator = load_module("validate_repository", pkg_dir / "validate-repository.py")

# 1. Verify user-gl.py mirrors only the two aarch64 GL keys, preserves file mode,
#    cleans legacy VK_DRIVER_FILES, respects user overrides, and honors disabled marker.
with tempfile.TemporaryDirectory(prefix="aurora-flatpak-gl-test-") as td:
    tmp = Path(td)
    system = tmp / "system-global"
    target = tmp / "user-global"
    state = tmp / ".aurora-gl-defaults"
    disabled = tmp / "disabled"
    system.write_text(
        "[Environment]\n"
        "LD_LIBRARY_PATH=/app/lib/should-not-copy\n"
        "LIBGL_DRIVERS_PATH=/usr/lib/aarch64-linux-gnu/GL/aurora/lib/dri:/usr/lib/aarch64-linux-gnu/GL/lib/dri\n"
        "__EGL_VENDOR_LIBRARY_FILENAMES=/usr/lib/aarch64-linux-gnu/GL/glvnd/egl_vendor.d/50_mesa.json\n"
        "VK_DRIVER_FILES=/usr/lib/aarch64-linux-gnu/GL/vulkan/icd.d/aurora_icd.aarch64.json\n"
        "UNRELATED=should-not-copy\n"
    )
    target.write_text("[Environment]\nCUSTOM_KEY=keep\n")
    os.chmod(target, 0o644)

    captured = []
    def fake_run(cmd, check=False):
        captured.append(cmd)
        env_lines = [arg.removeprefix("--env=") for arg in cmd if arg.startswith("--env=")]
        with target.open("a") as fh:
            for line in env_lines:
                fh.write(line + "\n")

    with mock.patch.object(user_gl.subprocess, "run", side_effect=fake_run):
        user_gl.sync(target, state, system, disabled_marker=disabled)

    assert len(captured) == 1, f"expected one flatpak override call, got {captured}"
    args = captured[0]
    assert not any("VK_DRIVER_FILES=" in a for a in args), "mirrored VK_DRIVER_FILES"
    assert not any("LD_LIBRARY_PATH=" in a for a in args), "mirrored LD_LIBRARY_PATH"
    assert not any("UNRELATED=" in a for a in args), "copied unrelated env var"
    assert any("LIBGL_DRIVERS_PATH=/usr/lib/aarch64-linux-gnu/GL/aurora/lib/dri:/usr/lib/aarch64-linux-gnu/GL/lib/dri" in a for a in args)
    assert any("__EGL_VENDOR_LIBRARY_FILENAMES=/usr/lib/aarch64-linux-gnu/GL/glvnd/egl_vendor.d/50_mesa.json" in a for a in args)

    # Also test legacy VK_DRIVER_FILES cleanup when present in an older state file,
    # and verify target file permissions (0644) are preserved on rewrite.
    legacy_vk = "VK_DRIVER_FILES=/usr/lib/aarch64-linux-gnu/GL/vulkan/icd.d/asahi_icd.aarch64.json:/usr/lib/aarch64-linux-gnu/GL/vulkan/icd.d/lvp_icd.aarch64.json"
    with target.open("a") as fh:
        fh.write(legacy_vk + "\n")
    with state.open("a") as fh:
        fh.write(legacy_vk + "\n")

    user_gl.sync(target, state, None, disabled_marker=disabled)
    assert not state.exists(), "state file not cleaned up"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644, f"mode changed to {oct(stat.S_IMODE(target.stat().st_mode))}"
    remaining = target.read_text()
    assert "CUSTOM_KEY=keep" in remaining
    assert "LIBGL_DRIVERS_PATH=" not in remaining
    assert "__EGL_VENDOR_LIBRARY_FILENAMES=" not in remaining
    assert "VK_DRIVER_FILES=" not in remaining

    # Persisted disable marker blocks mirroring and cleans up existing owned state.
    disabled.write_text("")
    captured.clear()
    with mock.patch.object(user_gl.subprocess, "run", side_effect=fake_run):
        user_gl.sync(target, state, system, disabled_marker=disabled)
    assert not captured, f"mirrored while disabled marker existed: {captured}"
    disabled.unlink()

    # Unsetting LIBGL_DRIVERS_PATH system-wide still mirrors __EGL_VENDOR_LIBRARY_FILENAMES.
    system_custom = tmp / "system-global-custom"
    target_custom = tmp / "user-global-custom"
    state_custom = tmp / ".aurora-gl-defaults-custom"
    system_custom.write_text(
        "[Context]\n"
        "unset-environment=LIBGL_DRIVERS_PATH;\n"
        "[Environment]\n"
        "__EGL_VENDOR_LIBRARY_FILENAMES=/usr/lib/aarch64-linux-gnu/GL/glvnd/egl_vendor.d/50_mesa.json\n"
    )
    captured.clear()
    with mock.patch.object(user_gl.subprocess, "run", side_effect=lambda cmd, check=False: captured.append(cmd)):
        user_gl.sync(target_custom, state_custom, system_custom, disabled_marker=disabled)
    assert len(captured) == 1, f"expected one flatpak override call, got {captured}"
    custom_args = captured[0]
    assert not any("LIBGL_DRIVERS_PATH=" in a for a in custom_args), "mirrored unset LIBGL_DRIVERS_PATH"
    assert any("__EGL_VENDOR_LIBRARY_FILENAMES=" in a for a in custom_args), "failed to mirror EGL vendor"

    # GKeyFile whitespace around '=' and indented keys are parsed consistently.
    system_ws = tmp / "system-global-ws"
    target_ws = tmp / "user-global-ws"
    state_ws = tmp / ".aurora-gl-defaults-ws"
    system_ws.write_text(
        "[Context]\n"
        "unset-environment = __EGL_VENDOR_LIBRARY_FILENAMES ;\n"
        "[Environment]\n"
        "# LIBGL_DRIVERS_PATH = /commented/out\n"
        "  LIBGL_DRIVERS_PATH = /usr/lib/aarch64-linux-gnu/GL/aurora/lib/dri:/usr/lib/aarch64-linux-gnu/GL/lib/dri\n"
    )
    target_ws.write_text(
        "[Environment]\n"
        "  LIBGL_DRIVERS_PATH = /user/custom/dri\n"
    )
    captured.clear()
    with mock.patch.object(user_gl.subprocess, "run", side_effect=lambda cmd, check=False: captured.append(cmd)):
        user_gl.sync(target_ws, state_ws, system_ws, disabled_marker=disabled)
    assert not captured, f"overwrote spaced user override or mirrored spaced unset: {captured}"

    target_ws.unlink()
    with mock.patch.object(user_gl.subprocess, "run", side_effect=lambda cmd, check=False: captured.append(cmd)):
        user_gl.sync(target_ws, state_ws, system_ws, disabled_marker=disabled)
    assert len(captured) == 1, f"expected one flatpak override call for spaced system key, got {captured}"
    assert any("LIBGL_DRIVERS_PATH=/usr/lib/aarch64-linux-gnu/GL/aurora/lib/dri:/usr/lib/aarch64-linux-gnu/GL/lib/dri" in a for a in captured[0])
    assert not any("__EGL_VENDOR_LIBRARY_FILENAMES=" in a for a in captured[0])

# 2. Verify validate-repository.py requires aurora_icd + asahi shadow mask +
#    00-borealis-defaults.conf + LLVM/Mesa licenses, and rejects broken payloads.
with tempfile.TemporaryDirectory(prefix="aurora-flatpak-gl-val-") as td:
    tmp = Path(td)
    repo = tmp / "repo"
    repo.mkdir()
    commit = "bd50f4012328f937e44be2ec4b7ce6de94690091"
    (repo / "aurora-mesa-commit.26.08").write_text(commit + "\n")

    elf_a64 = b"\x7fELF\x02\x01" + b"\x00" * 12 + struct.pack("<H", 183)

    def make_checkout(drop_mask=False, drop_llvm_license=False):
        def fake_checkout(ref, tree):
            assert ref == "runtime/org.freedesktop.Platform.GL.aurora/aarch64/26.08"
            tree = Path(tree)
            files = tree / "files"
            (files / "lib/dri").mkdir(parents=True)
            (files / "lib/mesa").mkdir(parents=True)
            (files / "vulkan/icd.d").mkdir(parents=True)
            (files / "glvnd/egl_vendor.d").mkdir(parents=True)
            (files / "share/drirc.d").mkdir(parents=True)
            (files / "share/licenses/llvm").mkdir(parents=True)
            (files / "share/licenses/mesa").mkdir(parents=True)
            (tree / "metadata").write_text(
                "[Runtime]\nname=org.freedesktop.Platform.GL.aurora\n\n"
                "[ExtensionOf]\nref=runtime/org.freedesktop.Platform/aarch64/26.08\npriority=10\n"
            )
            (files / ".aurora-mesa-commit").write_text(commit + "\n")
            (files / "lib/libvulkan_aurora.so").write_bytes(
                elf_a64 + f"Mesa 27.0.0-devel (git-{commit[:10]}), Borealis".encode()
            )
            for rel in (
                "lib/libvulkan_lvp.so",
                "lib/libEGL_mesa.so.0",
                "lib/libGLX_mesa.so.0",
                "lib/libgbm.so.1",
                "lib/libgallium-27.0.0-devel.so",
                "lib/libLLVM.so.22.1",
                "lib/dri/aurora_dri.so",
                "lib/dri/asahi_dri.so",
                "lib/dri/zink_dri.so",
                "lib/dri/swrast_dri.so",
            ):
                (files / rel).write_bytes(elf_a64)
            for so in ("libEGL_mesa.so.0", "libGLX_mesa.so.0", "libgbm.so.1", "libgallium-27.0.0-devel.so"):
                (files / "lib/mesa" / so).symlink_to(f"../{so}")
            (files / "vulkan/icd.d/aurora_icd.aarch64.json").write_text(
                json.dumps({"ICD": {"library_path": "/usr/lib/aarch64-linux-gnu/GL/aurora/lib/libvulkan_aurora.so"}})
            )
            if not drop_mask:
                (files / "vulkan/icd.d/asahi_icd.aarch64.json").write_text(
                    json.dumps({"comment": "Masked by org.freedesktop.Platform.GL.aurora"})
                )
            (files / "vulkan/icd.d/lvp_icd.aarch64.json").write_text(
                json.dumps({"ICD": {"library_path": "/usr/lib/aarch64-linux-gnu/GL/aurora/lib/libvulkan_lvp.so"}})
            )
            (files / "glvnd/egl_vendor.d/50_mesa.json").write_text(
                json.dumps({"ICD": {"library_path": "/usr/lib/aarch64-linux-gnu/GL/aurora/lib/libEGL_mesa.so.0"}})
            )
            (files / "share/drirc.d/00-borealis-defaults.conf").write_text(
                "<option name='hk_report_honeykrisp_driver_id' value='true'/>\n"
            )
            if not drop_llvm_license:
                (files / "share/licenses/llvm/LICENSE.TXT").write_text("Apache-2.0 WITH LLVM-exception\n")
            (files / "share/licenses/mesa/license.rst").write_text("MIT\n")
        return fake_checkout

    icd = validator.validate(repo, commit, checkout=make_checkout())
    assert icd == "aurora_icd.aarch64.json", f"unexpected ICD {icd}"

    for label, fn in (
        ("wrong commit", lambda: validator.validate(repo, "0" * 40, checkout=make_checkout())),
        ("missing shadow mask", lambda: validator.validate(repo, commit, checkout=make_checkout(drop_mask=True))),
        ("missing LLVM license", lambda: validator.validate(repo, commit, checkout=make_checkout(drop_llvm_license=True))),
    ):
        try:
            fn()
        except ValueError:
            pass
        else:
            raise AssertionError(f"validator accepted {label}")

print("PASS: aurora-flatpak-gl unit tests")
PY

# 3. Verify aurora-flatpak-gl enable/disable/opt-out/symlink/retirement behavior
#    with stub flatpak and systemctl binaries.
tmp_gl=$(mktemp -d -t aurora-flatpak-gl-sh-XXXXXX)
trap 'rm -rf "$tmp_gl"' EXIT
mkdir -p "$tmp_gl/bin" "$tmp_gl/repo/objects" \
  "$tmp_gl/repo/refs/heads/runtime/org.freedesktop.Platform.GL.aurora/aarch64" \
  "$tmp_gl/systemd-run" "$tmp_gl/state/installed" "$tmp_gl/state/pinned"
touch "$tmp_gl/repo/refs/heads/runtime/org.freedesktop.Platform.GL.aurora/aarch64/26.08"

cat > "$tmp_gl/bin/flatpak" <<'STUB'
#!/bin/bash
set -euo pipefail
log=${STUB_FLATPAK_LOG:?}
state=${STUB_FLATPAK_STATE:?}
overrides=${AURORA_FLATPAK_GL_OVERRIDES:?}
printf '%s\n' "$*" >> "$log"
case "${1-}" in
  remotes)
    show_disabled=0
    for a in "$@"; do [ "$a" = "--show-disabled" ] && show_disabled=1; done
    if [ -f "$state/remote-enabled" ]; then
      echo "aurora-gl"
    elif [ -f "$state/remote-disabled" ] && [ "$show_disabled" -eq 1 ]; then
      echo "aurora-gl"
    fi
    ;;
  remote-add)
    [ ! -f "$state/remote-enabled" ] && [ ! -f "$state/remote-disabled" ] || {
      echo "remote aurora-gl already exists" >&2; exit 1
    }
    touch "$state/remote-enabled"
    ;;
  remote-modify)
    rm -f "$state/remote-disabled"
    touch "$state/remote-enabled"
    ;;
  remote-delete)
    rm -f "$state/remote-enabled" "$state/remote-disabled"
    ;;
  install)
    ref=${*: -1}
    branch=${ref##*/}
    touch "$state/installed/$branch"
    ;;
  pin)
    ref=${*: -1}
    branch=${ref##*/}
    if [[ " $* " == *" --remove "* ]]; then
      rm -f "$state/pinned/$branch"
    else
      touch "$state/pinned/$branch"
    fi
    ;;
  uninstall)
    ref=${*: -1}
    branch=${ref##*/}
    rm -f "$state/installed/$branch"
    ;;
  list)
    for f in "$state/installed"/*; do
      [ -e "$f" ] || continue
      echo "org.freedesktop.Platform.GL.aurora/aarch64/$(basename "$f")"
    done
    ;;
  override)
    for a in "$@"; do
      case $a in
        --env=*)
          kv=${a#--env=}
          k=${kv%%=*}
          mkdir -p "$(dirname "$overrides")"
          if [ ! -f "$overrides" ]; then
            printf '[Environment]\n' > "$overrides"
          elif ! grep -qxF '[Environment]' "$overrides"; then
            printf '\n[Environment]\n' >> "$overrides"
          fi
          grep -v "^$k=" "$overrides" > "$overrides.tmp" || true
          mv "$overrides.tmp" "$overrides"
          printf '%s\n' "$kv" >> "$overrides"
          ;;
      esac
    done
    ;;
  *)
    echo "unexpected stub flatpak call: $*" >&2
    exit 1
    ;;
esac
STUB
chmod +x "$tmp_gl/bin/flatpak"

cat > "$tmp_gl/bin/systemctl" <<'STUB'
#!/bin/bash
set -euo pipefail
log=${STUB_SYSTEMCTL_LOG:?}
printf '%s\n' "$*" >> "$log"
if [[ " $* " == *" list-units "* ]]; then
  printf 'user@1000.service loaded active running User Manager for UID 1000\n'
  printf 'user@1001.service loaded active running User Manager for UID 1001\n'
  printf 'user@bad.service loaded active running Ignored\n'
elif [[ " $* " == *" is-enabled "* ]]; then
  if [[ " $* " == *" 1001@.host "* ]]; then
    echo "masked"
    exit 1
  fi
  echo "static"
fi
STUB
chmod +x "$tmp_gl/bin/systemctl"

cat > "$tmp_gl/bin/systemd-detect-virt" <<'STUB'
#!/bin/bash
exit 1
STUB
chmod +x "$tmp_gl/bin/systemd-detect-virt"

run_gl() {
  PATH="$tmp_gl/bin:$PATH" \
  STUB_FLATPAK_LOG="$tmp_gl/log" \
  STUB_FLATPAK_STATE="$tmp_gl/state" \
  STUB_SYSTEMCTL_LOG="$tmp_gl/systemctl.log" \
  AURORA_FLATPAK_GL_REPO="$tmp_gl/repo" \
  AURORA_FLATPAK_GL_OVERRIDES="$tmp_gl/overrides/global" \
  AURORA_FLATPAK_GL_STATE_DIR="$tmp_gl/pkg-state" \
  AURORA_FLATPAK_GL_SYSTEMD_RUN_DIR="$tmp_gl/systemd-run" \
    "$PKG_DIR/aurora-flatpak-gl" "$@"
}

fail() { echo "FAIL: $*" >&2; exit 1; }

# 3a. Fresh enable installs, pins, sets ONLY LIBGL_DRIVERS_PATH and
#     __EGL_VENDOR_LIBRARY_FILENAMES (no VK_DRIVER_FILES, no LD_LIBRARY_PATH),
#     and cleans any legacy package-managed VK_DRIVER_FILES line on upgrade.
mkdir -p "$tmp_gl/overrides"
cat > "$tmp_gl/overrides/global" <<'EOF'
[Environment]
VK_DRIVER_FILES=/usr/lib/aarch64-linux-gnu/GL/vulkan/icd.d/asahi_icd.aarch64.json:/usr/lib/aarch64-linux-gnu/GL/vulkan/icd.d/lvp_icd.aarch64.json
EOF
: > "$tmp_gl/systemctl.log"
run_gl enable
[ -f "$tmp_gl/state/remote-enabled" ] || fail "3a: remote not enabled"
[ -f "$tmp_gl/state/installed/26.08" ] || fail "3a: ref not installed"
[ -f "$tmp_gl/state/pinned/26.08" ] || fail "3a: ref not pinned"
grep -qxF 'LIBGL_DRIVERS_PATH=/usr/lib/aarch64-linux-gnu/GL/aurora/lib/dri:/usr/lib/aarch64-linux-gnu/GL/lib/dri' "$tmp_gl/overrides/global" || fail "3a: missing LIBGL_DRIVERS_PATH"
grep -qxF '__EGL_VENDOR_LIBRARY_FILENAMES=/usr/lib/aarch64-linux-gnu/GL/glvnd/egl_vendor.d/50_mesa.json' "$tmp_gl/overrides/global" || fail "3a: missing __EGL_VENDOR_LIBRARY_FILENAMES"
grep -q -- '--user -M 1000@.host restart aurora-flatpak-gl-user.service' "$tmp_gl/systemctl.log" || fail "3a: unmasked active user unit not restarted"
if grep -q -- '--user -M 1001@.host restart aurora-flatpak-gl-user.service' "$tmp_gl/systemctl.log"; then
  fail "3a: masked user unit was restarted"
fi
if grep -q 'bad@.host' "$tmp_gl/systemctl.log"; then
  fail "3a: invalid uid unit was not ignored"
fi
if grep -q '^VK_DRIVER_FILES=' "$tmp_gl/overrides/global"; then
  fail "3a: unexpected global VK_DRIVER_FILES override"
fi
if grep -q '^LD_LIBRARY_PATH=' "$tmp_gl/overrides/global"; then
  fail "3a: unexpected global LD_LIBRARY_PATH override"
fi

# 3b. Re-enable with disabled remote re-enables via remote-modify --enable, and preserves
#     admin custom env values (including custom VK_DRIVER_FILES) and [Context] unset-environment=.
rm -f "$tmp_gl/state/remote-enabled"
touch "$tmp_gl/state/remote-disabled"
cat > "$tmp_gl/overrides/global" <<'EOF'
[Context]
unset-environment=__EGL_VENDOR_LIBRARY_FILENAMES;OTHER_VAR;

[Environment]
LIBGL_DRIVERS_PATH=/custom/dri
VK_DRIVER_FILES=/custom/icd.json
EOF
: > "$tmp_gl/log"
run_gl enable
[ -f "$tmp_gl/state/remote-enabled" ] || fail "3b: remote not re-enabled"
[ ! -f "$tmp_gl/state/remote-disabled" ] || fail "3b: remote still disabled"
grep -q 'remote-modify --system --enable' "$tmp_gl/log" || fail "3b: missing remote-modify --enable"
if grep -q '^__EGL_VENDOR_LIBRARY_FILENAMES=' "$tmp_gl/overrides/global"; then
  fail "3b: admin unset-environment=__EGL_VENDOR_LIBRARY_FILENAMES was overwritten"
fi
grep -qxF 'LIBGL_DRIVERS_PATH=/custom/dri' "$tmp_gl/overrides/global" || fail "3b: admin custom LIBGL_DRIVERS_PATH lost"
grep -qxF 'VK_DRIVER_FILES=/custom/icd.json' "$tmp_gl/overrides/global" || fail "3b: admin custom VK_DRIVER_FILES lost"

# 3b2. GKeyFile whitespace rules: spaced/indented admin keys and spaced
#      [Context] unset-environment are preserved; non-[Environment] keys,
#      comments, and spaced legacy managed values do not block enable.
cat > "$tmp_gl/overrides/global" <<'EOF'
[Environment]
LIBGL_DRIVERS_PATH = /custom/dri
  __EGL_VENDOR_LIBRARY_FILENAMES =/custom/egl.json
EOF
: > "$tmp_gl/log"
run_gl enable
if grep -q 'override --system --env=LIBGL_DRIVERS_PATH=' "$tmp_gl/log"; then
  fail "3b2: spaced admin LIBGL_DRIVERS_PATH was overwritten"
fi
if grep -q 'override --system --env=__EGL_VENDOR_LIBRARY_FILENAMES=' "$tmp_gl/log"; then
  fail "3b2: indented admin __EGL_VENDOR_LIBRARY_FILENAMES was overwritten"
fi
grep -qxF 'LIBGL_DRIVERS_PATH = /custom/dri' "$tmp_gl/overrides/global" || fail "3b2: spaced admin LIBGL_DRIVERS_PATH modified"
grep -qxF '  __EGL_VENDOR_LIBRARY_FILENAMES =/custom/egl.json' "$tmp_gl/overrides/global" || fail "3b2: indented admin __EGL_VENDOR_LIBRARY_FILENAMES modified"

cat > "$tmp_gl/overrides/global" <<'EOF'
[Context]
unset-environment = LIBGL_DRIVERS_PATH;

[Other]
__EGL_VENDOR_LIBRARY_FILENAMES = /ignored/other/section

[Environment]
# __EGL_VENDOR_LIBRARY_FILENAMES = /ignored/comment
EOF
: > "$tmp_gl/log"
run_gl enable
if grep -q 'override --system --env=LIBGL_DRIVERS_PATH=' "$tmp_gl/log"; then
  fail "3b2: spaced unset-environment LIBGL_DRIVERS_PATH was overwritten"
fi
grep -q 'override --system --env=__EGL_VENDOR_LIBRARY_FILENAMES=' "$tmp_gl/log" || fail "3b2: non-[Environment] or commented key blocked __EGL_VENDOR_LIBRARY_FILENAMES"

cat > "$tmp_gl/overrides/global" <<'EOF'
[Environment]
LIBGL_DRIVERS_PATH = /usr/lib/aarch64-linux-gnu/GL/lib/dri
EOF
: > "$tmp_gl/log"
run_gl enable
grep -q 'override --system --env=LIBGL_DRIVERS_PATH=/usr/lib/aarch64-linux-gnu/GL/aurora/lib/dri:/usr/lib/aarch64-linux-gnu/GL/lib/dri' "$tmp_gl/log" || fail "3b2: spaced legacy managed LIBGL_DRIVERS_PATH was not upgraded"

# 3c. CLI disable stops active user units, persists disabled marker, removes only managed
#     lines, preserves custom/unset-environment, and deletes even a disabled remote.
rm -f "$tmp_gl/state/remote-enabled"
touch "$tmp_gl/state/remote-disabled"
cat > "$tmp_gl/overrides/global" <<'EOF'
[Context]
unset-environment=OTHER_VAR;

[Environment]
LIBGL_DRIVERS_PATH=/custom/dri
__EGL_VENDOR_LIBRARY_FILENAMES=/usr/lib/aarch64-linux-gnu/GL/glvnd/egl_vendor.d/50_mesa.json
EOF
: > "$tmp_gl/systemctl.log"
run_gl disable
[ -f "$tmp_gl/pkg-state/disabled" ] || fail "3c: disable marker not persisted"
grep -q -- '--user -M 1000@.host stop aurora-flatpak-gl-user.service' "$tmp_gl/systemctl.log" || fail "3c: active user unit not stopped"
if grep -q 'bad@.host' "$tmp_gl/systemctl.log"; then
  fail "3c: invalid uid unit was not ignored"
fi
[ ! -f "$tmp_gl/state/remote-disabled" ] || fail "3c: disabled remote not deleted"
[ ! -f "$tmp_gl/state/installed/26.08" ] || fail "3c: ref still installed"
[ ! -f "$tmp_gl/state/pinned/26.08" ] || fail "3c: ref still pinned"
grep -qxF 'LIBGL_DRIVERS_PATH=/custom/dri' "$tmp_gl/overrides/global" || fail "3c: admin custom LIBGL_DRIVERS_PATH removed"
grep -qxF 'unset-environment=OTHER_VAR;' "$tmp_gl/overrides/global" || fail "3c: unset-environment removed"
if grep -q '^__EGL_VENDOR_LIBRARY_FILENAMES=' "$tmp_gl/overrides/global"; then
  fail "3c: managed EGL override not removed"
fi

# 3d. post_upgrade path (enable --if-enabled) honors persisted disable marker; explicit
#     enable clears it and restarts unmasked active user units (skipping masked ones);
#     disable --remove cleans up overrides, marker, and state dir.
: > "$tmp_gl/log"
: > "$tmp_gl/systemctl.log"
run_gl enable --if-enabled
[ ! -s "$tmp_gl/log" ] || fail "3d: enable --if-enabled ran while disabled"
[ ! -s "$tmp_gl/systemctl.log" ] || fail "3d: enable --if-enabled touched user units while disabled"
[ -f "$tmp_gl/pkg-state/disabled" ] || fail "3d: disable marker cleared by enable --if-enabled"

rm -f "$tmp_gl/overrides/global"
: > "$tmp_gl/systemctl.log"
run_gl enable
[ ! -e "$tmp_gl/pkg-state/disabled" ] || fail "3d: explicit enable did not clear disable marker"
[ -f "$tmp_gl/overrides/global" ] || fail "3d: overrides not created"
grep -q -- '--user -M 1000@.host restart aurora-flatpak-gl-user.service' "$tmp_gl/systemctl.log" || fail "3d: re-enable did not restart unmasked user unit"
if grep -q -- '--user -M 1001@.host restart aurora-flatpak-gl-user.service' "$tmp_gl/systemctl.log"; then
  fail "3d: re-enable restarted masked user unit"
fi
run_gl disable --remove
[ ! -e "$tmp_gl/overrides/global" ] || fail "3d: empty overrides file not removed"
[ ! -e "$tmp_gl/pkg-state/disabled" ] || fail "3d: disable --remove left disable marker"
[ ! -d "$tmp_gl/pkg-state" ] || fail "3d: disable --remove left empty state dir"

# 3d2. Offline/chroot enable and failed enable do not start user units.
: > "$tmp_gl/systemctl.log"
AURORA_FLATPAK_GL_SYSTEMD_RUN_DIR="$tmp_gl/no-systemd" \
  PATH="$tmp_gl/bin:$PATH" \
  STUB_FLATPAK_LOG="$tmp_gl/log" \
  STUB_FLATPAK_STATE="$tmp_gl/state" \
  STUB_SYSTEMCTL_LOG="$tmp_gl/systemctl.log" \
  AURORA_FLATPAK_GL_REPO="$tmp_gl/repo" \
  AURORA_FLATPAK_GL_OVERRIDES="$tmp_gl/overrides/global" \
  AURORA_FLATPAK_GL_STATE_DIR="$tmp_gl/pkg-state" \
  "$PKG_DIR/aurora-flatpak-gl" enable
[ ! -s "$tmp_gl/systemctl.log" ] || fail "3d2: offline enable invoked systemctl"
run_gl disable --remove

: > "$tmp_gl/systemctl.log"
if AURORA_FLATPAK_GL_REPO="$tmp_gl/missing-repo" \
  PATH="$tmp_gl/bin:$PATH" \
  STUB_FLATPAK_LOG="$tmp_gl/log" \
  STUB_FLATPAK_STATE="$tmp_gl/state" \
  STUB_SYSTEMCTL_LOG="$tmp_gl/systemctl.log" \
  AURORA_FLATPAK_GL_OVERRIDES="$tmp_gl/overrides/global" \
  AURORA_FLATPAK_GL_STATE_DIR="$tmp_gl/pkg-state" \
  AURORA_FLATPAK_GL_SYSTEMD_RUN_DIR="$tmp_gl/systemd-run" \
  "$PKG_DIR/aurora-flatpak-gl" enable 2>/dev/null; then
  fail "3d2: enable unexpectedly succeeded with missing repo"
fi
[ ! -s "$tmp_gl/systemctl.log" ] || fail "3d2: failed enable invoked systemctl"

# 3e. Admin symlink at overrides/global is preserved untouched by both enable and disable.
printf '[Environment]\n__EGL_VENDOR_LIBRARY_FILENAMES=/usr/lib/aarch64-linux-gnu/GL/glvnd/egl_vendor.d/50_mesa.json\n' \
  > "$tmp_gl/admin-target"
ln -s "$tmp_gl/admin-target" "$tmp_gl/overrides/global"
run_gl enable
[ -L "$tmp_gl/overrides/global" ] || fail "3e: enable replaced overrides symlink"
run_gl disable --remove
[ -L "$tmp_gl/overrides/global" ] || fail "3e: disable replaced or removed overrides symlink"
grep -qxF '__EGL_VENDOR_LIBRARY_FILENAMES=/usr/lib/aarch64-linux-gnu/GL/glvnd/egl_vendor.d/50_mesa.json' "$tmp_gl/admin-target" || fail "3e: disable modified symlink target"
rm -f "$tmp_gl/overrides/global" "$tmp_gl/admin-target"

# 3f. Branch retirement: when repo advances to a newer branch (27.08), enable unpins
#     the retired branch (26.08) without uninstalling it, and installs+pins 27.08.
touch "$tmp_gl/state/installed/26.08" "$tmp_gl/state/pinned/26.08"
rm -f "$tmp_gl/repo/refs/heads/runtime/org.freedesktop.Platform.GL.aurora/aarch64/26.08"
touch "$tmp_gl/repo/refs/heads/runtime/org.freedesktop.Platform.GL.aurora/aarch64/27.08"
run_gl enable
[ -f "$tmp_gl/state/installed/27.08" ] || fail "3f: new branch 27.08 not installed"
[ -f "$tmp_gl/state/pinned/27.08" ] || fail "3f: new branch 27.08 not pinned"
[ -f "$tmp_gl/state/installed/26.08" ] || fail "3f: retired branch 26.08 was uninstalled"
[ ! -f "$tmp_gl/state/pinned/26.08" ] || fail "3f: retired branch 26.08 was not unpinned"
run_gl disable --remove
[ ! -f "$tmp_gl/state/installed/26.08" ] || fail "3f: disable --remove left retired branch 26.08"
[ ! -f "$tmp_gl/state/installed/27.08" ] || fail "3f: disable --remove left active branch 27.08"

# 3g. Manual cleanup docs/install hints must not suggest --unset-env (which records
#     an explicit opt-out in [Context] unset-environment=), and the documented sed
#     command must drop only Aurora's lines while preserving custom overrides.
! grep -q -- '--unset-env' "$PKG_DIR/aurora-flatpak-gl.install" || fail "3g: .install suggests --unset-env"
! grep -qE '^[[:space:]]*(sudo[[:space:]]+)?flatpak[[:space:]]+override.*--unset-env' "$PKG_DIR/README.md" || fail "3g: README.md suggests flatpak override --unset-env"
cat > "$tmp_gl/manual-cleanup-fixture" <<'EOF'
[Context]
filesystems=home;
[Environment]
LIBGL_DRIVERS_PATH=/usr/lib/aarch64-linux-gnu/GL/aurora/lib/dri:/usr/lib/aarch64-linux-gnu/GL/lib/dri
__EGL_VENDOR_LIBRARY_FILENAMES=/usr/lib/aarch64-linux-gnu/GL/glvnd/egl_vendor.d/50_mesa.json
CUSTOM_KEY=keep
EOF
sed -i -E '\#^(LIBGL_DRIVERS_PATH|__EGL_VENDOR_LIBRARY_FILENAMES)=/usr/lib/aarch64-linux-gnu/GL/#d' \
  "$tmp_gl/manual-cleanup-fixture"
! grep -q '^LIBGL_DRIVERS_PATH=' "$tmp_gl/manual-cleanup-fixture" || fail "3g: sed left LIBGL_DRIVERS_PATH"
! grep -q '^__EGL_VENDOR_LIBRARY_FILENAMES=' "$tmp_gl/manual-cleanup-fixture" || fail "3g: sed left __EGL_VENDOR_LIBRARY_FILENAMES"
grep -qxF 'filesystems=home;' "$tmp_gl/manual-cleanup-fixture" || fail "3g: sed dropped unrelated [Context] line"
grep -qxF 'CUSTOM_KEY=keep' "$tmp_gl/manual-cleanup-fixture" || fail "3g: sed dropped custom env var"
cat > "$tmp_gl/manual-cleanup-custom" <<'EOF'
[Environment]
LIBGL_DRIVERS_PATH=/custom/dri
EOF
sed -i -E '\#^(LIBGL_DRIVERS_PATH|__EGL_VENDOR_LIBRARY_FILENAMES)=/usr/lib/aarch64-linux-gnu/GL/#d' \
  "$tmp_gl/manual-cleanup-custom"
grep -qxF 'LIBGL_DRIVERS_PATH=/custom/dri' "$tmp_gl/manual-cleanup-custom" || fail "3g: sed dropped custom LIBGL_DRIVERS_PATH"

echo "PASS: aurora-flatpak-gl shell lifecycle tests"
