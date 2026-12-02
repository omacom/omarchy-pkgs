"""Check launch settings and sandbox gates without running Hermes or sudo."""
import ast
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        rparen = raw.rfind(")")
        if rparen != -1:
            fields = raw[rparen + 2:].split()
            if fields and fields[0] in ("Z", "X", "x"):
                return False
    except OSError:
        return False
    return True

source, patch_file, launcher = map(Path, sys.argv[1:4])
probe_home_patch = Path(sys.argv[4]) if len(sys.argv) > 4 else patch_file.with_name("desktop-probe-home.patch")
with tempfile.TemporaryDirectory(prefix="hermes-runtime-check-") as temporary:
    root = Path(temporary)
    destination = root / "scripts/desktop-update/posix.sh"
    destination.parent.mkdir(parents=True)
    shutil.copyfile(source / "scripts/desktop-update/posix.sh", destination)
    marker = source / "scripts/desktop-update/marker.sh"
    if marker.is_file():
        shutil.copyfile(marker, destination.with_name("marker.sh"))
    # Omarchy's installer requires the patch and accepts an upstreamed fix
    # through its reverse check. Verify that path without changing the release.
    subprocess.run(["git", "apply", "--reverse", "--check", str(patch_file.resolve())], cwd=root, check=True)

    home = root / "home with spaces"
    runtime = home / ".hermes/hermes-agent"
    native = runtime / "apps/desktop/release/linux-unpacked"
    native.mkdir(parents=True)
    executable = native / "Hermes"
    executable.write_text(f"#!{sys.executable}\n" + '''import json, os, sys
from pathlib import Path
Path(os.environ["TEST_OUTPUT"]).write_text(json.dumps({
    "args": sys.argv[1:], "home": os.environ.get("HERMES_HOME"),
    "store": os.environ["HERMES_DESKTOP_PASSWORD_STORE"],
    "gpu": os.environ.get("HERMES_DESKTOP_DISABLE_GPU"),
    "ozone": os.environ.get("ELECTRON_OZONE_PLATFORM_HINT"),
    "cwd": os.environ.get("HERMES_DESKTOP_CWD"),
    "a11y": os.environ.get("HERMES_DESKTOP_RENDERER_ACCESSIBILITY"),
    "ignore": os.environ.get("HERMES_DESKTOP_IGNORE_EXISTING"),
    "deferred_wrapper": os.environ.get("HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER"),
    "deferred_args": os.environ.get("HERMES_DESKTOP_DEFERRED_CALLER_ARGS_JSON"),
    "deferred_chunks": (
        "".join(os.environ.get(f"HERMES_DESKTOP_DEFERRED_CALLER_ARGS_JSON_{i}", "")
                for i in range(int(os.environ["HERMES_DESKTOP_DEFERRED_CALLER_ARGS_CHUNKS"])))
        if os.environ.get("HERMES_DESKTOP_DEFERRED_CALLER_ARGS_CHUNKS", "").isdigit()
        else None
    ),
    "deferred_drop": os.environ.get("HERMES_DESKTOP_DEFERRED_DROP_ENV"),
    "deferred_handoff_run_id": os.environ.get("HERMES_DESKTOP_DEFERRED_HANDOFF_RUN_ID"),
    "deferred_handoff_started_at": os.environ.get("HERMES_DESKTOP_DEFERRED_HANDOFF_STARTED_AT"),
    "open_updates": os.environ.get("HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH"),
    "root": os.environ.get("HERMES_DESKTOP_HERMES_ROOT"),
    "tmpdir": os.environ.get("TMPDIR"),
    "desktop_tmpdir": os.environ.get("HERMES_DESKTOP_TMPDIR"),
    "inherited": [name for name in ("ELECTRON_RUN_AS_NODE", "PYTHONPATH", "PYTHONHOME") if name in os.environ],
    "app": Path(sys.argv[0]).parent.name,
}))
''')
    executable.chmod(0o755)
    sandbox = native / "chrome-sandbox"
    sandbox.write_text("fixture")
    sandbox.chmod(0o755)

    # Execute the release's real option parser, isolating config I/O and avoiding
    # unrelated CLI imports, startup hooks and third-party dependencies.
    module = runtime / "hermes_cli"
    module.mkdir()
    (module / "__init__.py").touch()
    upstream = ast.parse((source / "hermes_cli/main_desktop.py").read_text())
    option_parser = next(node for node in upstream.body
                        if isinstance(node, ast.FunctionDef) and node.name == "_desktop_launch_options")
    constants = [node for node in upstream.body if isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name)
                         and target.id in ("_LINUX_PASSWORD_STORES", "_GPU_FLAG_WORDS", "_A11Y_OFF_WORDS")
                         for target in node.targets)]
    helper = "import os, shlex\n" + "\n".join(map(ast.unparse, constants)) + "\n" + ast.unparse(option_parser) + "\n"
    (module / "main.py").write_text(helper)
    (module / "config.py").write_text('''import json, os
from pathlib import Path
def load_config():
    path = Path(os.environ["HERMES_HOME"], "config.yaml")
    return json.loads(path.read_text()) if path.exists() else {}
''')
    (runtime / "hermes_constants.py").write_text('''import os
def with_hermes_node_path(env=None):
    return (os.environ if env is None else env).copy()
''')

    mock_bin = root / "bin"
    mock_bin.mkdir()
    unshare = mock_bin / "unshare"
    unshare.write_text('#!/bin/bash\nexit "${TEST_NAMESPACE_RESULT:-0}"\n')
    unshare.chmod(0o755)
    forbidden = '#!/bin/bash\ntouch "$TEST_FORBIDDEN"\nexit 99\n'
    cli = runtime / "venv/bin/hermes"
    cli.parent.mkdir(parents=True)
    cli.write_text('#!/bin/bash\n[[ ${1:-} == "--version" ]] && { echo "Hermes Agent 2026.9.7"; exit 0; }\ntouch "$TEST_FORBIDDEN"\nexit 99\n')
    cli.chmod(0o755)
    (cli.parent / "python").symlink_to(sys.executable)
    subcommands = module / "subcommands"
    subcommands.mkdir()
    (subcommands / "__init__.py").touch()
    legacy_gateway_py = (
        "def build_gateway_parser(subparsers):\n"
        "    g = subparsers.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    gs.add_parser('start')\n"
    )
    ensure_no_json_gateway_py = (
        "def build_gateway_parser(subparsers):\n"
        "    g = subparsers.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    gs.add_parser('ensure')\n"
        "    gm = gs.add_parser('migrate')\n"
        "    gm.add_argument('--json')\n"
    )
    real_gateway_py = (source / "hermes_cli/subcommands/gateway.py").read_text(encoding="utf-8")
    (subcommands / "gateway.py").write_text(legacy_gateway_py, encoding="utf-8")
    # The launcher used to call Omarchy's installer on every start; a launcher
    # that reaches for it, or for sudo, fails here.
    for command in ("sudo", "omarchy-install-hermes-cli"):
        target = mock_bin / command
        target.write_text(forbidden)
        target.chmod(0o755)

    # Isolate every launcher test from the build host's /proc/driver/nvidia/version
    # and redirect /opt/hermes-desktop/Hermes only when testing the fallback binary.
    nv_version = root / "nvidia-version"
    fallback = root / "packaged-Hermes"
    shutil.copyfile(executable, fallback)
    fallback.chmod(0o755)
    test_launcher = root / "test-launcher"
    test_launcher.write_text(
        launcher.read_text()
        .replace("/proc/driver/nvidia/version", str(nv_version))
        .replace("/opt/hermes-desktop/Hermes", str(fallback))
    )
    test_launcher.chmod(0o755)

    output = root / "launch.json"
    forbidden_output = root / "forbidden"
    env = {"HOME": str(home), "PATH": f"{mock_bin}:/usr/bin:/bin",
           "TEST_OUTPUT": str(output), "TEST_FORBIDDEN": str(forbidden_output)}
    launch = ["bash", str(test_launcher)]

    def check_launch(args=(), overrides=None, expected_args=(), store="gnome-libsecret", gpu=None, ozone=None,
                     a11y=None, ignore=None, expected_home=..., expected_root=None, expected_tmpdir=None, expected_desktop_tmpdir=None,
                     expected_deferred_wrapper=..., expected_deferred_args=..., expected_deferred_chunks=...,
                     expected_deferred_drop=..., cwd=None):
        run_cwd = home if cwd is None else cwd
        subprocess.run(launch + list(args), env={**env, **(overrides or {})}, cwd=run_cwd, check=True)
        result = json.loads(output.read_text())
        app = result.pop("app")
        got_deferred = result.pop("deferred_wrapper")
        got_deferred_args = result.pop("deferred_args")
        got_deferred_chunks = result.pop("deferred_chunks")
        got_deferred_drop = result.pop("deferred_drop")
        result.pop("deferred_handoff_run_id", None)
        result.pop("deferred_handoff_started_at", None)
        result.pop("open_updates", None)
        want_home = str(home / ".hermes") if expected_home is ... else expected_home
        assert result == {"args": ["--disable-setuid-sandbox", *expected_args],
                          "home": want_home, "store": store, "gpu": gpu,
                          "ozone": ozone, "cwd": str(run_cwd), "a11y": a11y, "ignore": ignore, "root": expected_root,
                          "tmpdir": expected_tmpdir, "desktop_tmpdir": expected_desktop_tmpdir,
                          "inherited": []}, result
        if expected_deferred_wrapper is not ...:
            assert got_deferred == expected_deferred_wrapper, (got_deferred, expected_deferred_wrapper)
        if expected_deferred_args is not ...:
            assert got_deferred_args == expected_deferred_args, (got_deferred_args, expected_deferred_args)
        if expected_deferred_chunks is not ...:
            assert got_deferred_chunks == expected_deferred_chunks, (got_deferred_chunks, expected_deferred_chunks)
        if expected_deferred_drop is not ...:
            assert got_deferred_drop == expected_deferred_drop, (got_deferred_drop, expected_deferred_drop)
        assert not forbidden_output.exists(), "launcher invoked the Omarchy installer or sudo"
        output.unlink()
        return app

    wayland = {"WAYLAND_DISPLAY": "wayland-1"}
    # Legacy native runtime (no apps/desktop/electron/wslg-launch.ts) gets the Wayland default.
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    # Forwarded/remote displays skip the legacy Wayland default just like upstream wslg-launch.ts.
    check_launch(overrides={**wayland, "SSH_CONNECTION": "forwarded", "DISPLAY": "localhost:10.0"}, expected_args=[])
    check_launch(overrides={**wayland, "DISPLAY": "localhost:10.0"}, expected_args=[])
    # Explicit HERMES_DESKTOP_IGNORE_EXISTING=1 forces the patched packaged binary
    # and skips all installed-runtime probing.
    app = check_launch(overrides={**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "1"},
                       expected_args=[], ignore="1")
    assert app == root.name, f"IGNORE_EXISTING=1 must use patched packaged app, got {app}"
    url = "hermes://open?text=a%20b"
    check_launch(["--ozone-platform=x11", url], {**wayland, "HERMES_DESKTOP_PASSWORD_STORE": "kwallet6"},
                 ["--ozone-platform=x11", url], store="kwallet6")
    # Profile-specific HERMES_HOME is preserved in Electron's environment for
    # upstream credential filtering while still resolving the shared runtime root.
    profile_home = str(home / ".hermes/profiles/work")
    check_launch(overrides={"HERMES_HOME": profile_home, "HERMES_DESKTOP_DISABLE_GPU": "1"},
                 gpu="1", expected_home=profile_home)
    # Quoted ~ and $VAR in explicit HERMES_HOME expand like upstream normalize_hermes_home_env()
    # and never resolve relative to an unrelated working directory containing a decoy checkout.
    decoy_cwd = root / "decoy-cwd"
    decoy_cli = decoy_cwd / "~/.hermes/hermes-agent/venv/bin/hermes"
    decoy_cli.parent.mkdir(parents=True)
    decoy_cli.write_text(forbidden)
    decoy_cli.chmod(0o755)
    (decoy_cwd / "~/.hermes/hermes-agent/hermes_cli").mkdir(parents=True)
    (decoy_cwd / "~/.hermes/hermes-agent/hermes_cli/main.py").write_text("# decoy\n")
    check_launch(overrides={"HERMES_HOME": "~/.hermes/profiles/work", "HERMES_DESKTOP_DISABLE_GPU": "1"},
                 gpu="1", expected_home=profile_home, cwd=decoy_cwd)
    check_launch(overrides={"HERMES_HOME": "$HOME/.hermes/profiles/work", "HERMES_DESKTOP_DISABLE_GPU": "1"},
                 gpu="1", expected_home=profile_home, cwd=decoy_cwd)
    check_launch(overrides={"HERMES_HOME": "  $CUSTOM_ROOT/.hermes/profiles/work  ", "CUSTOM_ROOT": str(home), "HERMES_DESKTOP_DISABLE_GPU": "1"},
                 gpu="1", expected_home=profile_home, cwd=decoy_cwd)
    check_launch(overrides={"ELECTRON_RUN_AS_NODE": "1", "PYTHONPATH": "/invalid", "PYTHONHOME": "/invalid"})

    # Long TMPDIR (>74 bytes) is preserved in HERMES_DESKTOP_TMPDIR and shortened to /tmp for Chromium.
    long_tmp = "/" + "t" * 80
    check_launch(overrides={**wayland, "TMPDIR": long_tmp}, expected_args=["--ozone-platform=wayland"],
                 expected_tmpdir="/tmp", expected_desktop_tmpdir=long_tmp)
    check_launch(overrides={**wayland, "TMPDIR": "/var/tmp"}, expected_args=["--ozone-platform=wayland"],
                 expected_tmpdir="/var/tmp", expected_desktop_tmpdir=None)

    config = home / ".hermes/config.yaml"
    config.write_text(json.dumps({"desktop": {"disable_gpu": True, "password_store": "kwallet5",
                                              "ozone_platform_hint": "x11",
                                              "electron_flags": '--force-device-scale-factor=1.5 "--test=a b"'}}))
    config_flags = ["--force-device-scale-factor=1.5", "--test=a b"]
    for args in ([], [url]):
        check_launch(args, wayland, config_flags + args, store="kwallet5", gpu="1", ozone="x11")
    check_launch(overrides={**wayland, "HERMES_DESKTOP_DISABLE_GPU": "0",
                            "HERMES_DESKTOP_PASSWORD_STORE": "basic", "ELECTRON_OZONE_PLATFORM_HINT": "wayland"},
                 expected_args=config_flags, store="basic", gpu="0", ozone="wayland")
    # Malformed shell quoting or non-mapping desktop sections warn and fall back to launch defaults.
    config.write_text(json.dumps({"desktop": {"electron_flags": '--window-title="broken'}}))
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    config.write_text(json.dumps({"desktop": True}))
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    config.write_text(json.dumps({"desktop": ["bad"]}))
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    # Embedded NUL in desktop.electron_flags falls back cleanly instead of crashing execve.
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--title=\u0000"]}}))
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    # P3-8 / P3-9: Dangling configured Ozone switches are dropped so Electron
    # never pairs them with a positional deep link; oversized flags (>MAX_ARG_STRLEN)
    # fall back cleanly to defaults instead of failing execve with E2BIG.
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--ozone-platform-hint"]}}))
    check_launch([url], wayland, ["--ozone-platform=wayland", url])
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--ozone-platform"]}}))
    check_launch([url], wayland, ["--ozone-platform=wayland", url])
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--" + "a" * 131072]}}))
    check_launch([url], wayland, ["--ozone-platform=wayland", url])
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--"]}}))
    check_launch(["--ozone-platform", "x11"], wayland, ["--ozone-platform=wayland", "--", "--ozone-platform", "x11"])
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--ozone-platform=x11"], "disable_gpu": False}}))
    check_launch(overrides=wayland, expected_args=["--ozone-platform=x11"], gpu="0")
    # Split --ozone-platform and --ozone-platform-hint pairs normalize before --,
    # URI tokens are never consumed as split Ozone values, and positional arguments
    # after -- never suppress legacy Wayland selection.
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--ozone-platform-hint", "x11"]}}))
    check_launch(overrides=wayland, expected_args=["--ozone-platform-hint=x11"])
    config.unlink()
    check_launch(["--ozone-platform", "x11", url], wayland, ["--ozone-platform=x11", url])
    check_launch(["--ozone-platform-hint", "x11", url], wayland, ["--ozone-platform-hint=x11", url])
    check_launch(["--ozone-platform", url], wayland, ["--ozone-platform", url])
    check_launch(["--ozone-platform-hint", url], wayland, ["--ozone-platform=wayland", "--ozone-platform-hint", url])
    check_launch(["--", "--ozone-platform-hint", "x11"], wayland, ["--ozone-platform=wayland", "--", "--ozone-platform-hint", "x11"])
    check_launch(["--", "--ozone-platform-hint=x11"], wayland, ["--ozone-platform=wayland", "--", "--ozone-platform-hint=x11"])
    # Verify normalized switches against upstream's real wslgLaunchArgs() and linuxOzoneBackend().
    node_bin = shutil.which("node")
    if node_bin and probe_home_patch.is_file():
        el_check_tree = root / "electron-ozone-check"
        shutil.copytree(source / "apps/desktop/electron", el_check_tree / "apps/desktop/electron")
        for _src_rel in (
            "apps/desktop/src/store/updates.ts",
            "apps/desktop/src/store/machine-versions.ts",
            "apps/desktop/src/store/updates-everything-fanout.ts",
            "apps/desktop/src/app/settings/machine-version.tsx",
            "apps/desktop/src/app/settings/update-channel-row.tsx",
            "apps/desktop/src/global.d.ts",
        ):
            if (source / _src_rel).is_file():
                (el_check_tree / _src_rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / _src_rel, el_check_tree / _src_rel)
        if (source / "scripts/desktop-update/posix.sh").is_file():
            (el_check_tree / "scripts/desktop-update").mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / "scripts/desktop-update/posix.sh", el_check_tree / "scripts/desktop-update/posix.sh")
            (el_check_tree / "scripts/desktop-update/posix.sh").chmod(0o755)
        if (source / "apps/shared").is_dir():
            shutil.copytree(source / "apps/shared", el_check_tree / "apps/shared")
        rev = subprocess.run(["git", "apply", "--reverse", "--check", str(probe_home_patch.resolve())],
                             cwd=el_check_tree, capture_output=True)
        if rev.returncode != 0:
            subprocess.run(["git", "apply", str(probe_home_patch.resolve())], cwd=el_check_tree, check=True)
        wslg_js = (el_check_tree / "apps/desktop/electron/wslg-launch.ts").resolve()
        hud_js = (el_check_tree / "apps/desktop/electron/hud-windowing.ts").resolve()
        lp_js = (el_check_tree / "apps/desktop/electron/launch-profile.ts").resolve()
        rh_js = (el_check_tree / "apps/desktop/electron/renderer-heap-flags.ts").resolve()
        subprocess.run([node_bin, "-e", f"""
            import assert from 'node:assert/strict';
            import fs from 'node:fs';
            import module from 'node:module';
            import path from 'node:path';
            import {{ fileURLToPath, pathToFileURL }} from 'node:url';
            module.registerHooks({{
              resolve(specifier, context, nextResolve) {{
                if (specifier.startsWith('.') && !path.extname(specifier) && context.parentURL) {{
                  const base = path.resolve(path.dirname(fileURLToPath(context.parentURL)), specifier);
                  for (const ext of ['.ts', '.mjs', '.js']) {{
                    if (fs.existsSync(base + ext)) return {{ shortCircuit: true, url: pathToFileURL(base + ext).href }};
                  }}
                }}
                return nextResolve(specifier, context);
              }},
            }});
            const {{ wslgLaunchArgs }} = await import({str(wslg_js)!r});
            const {{ linuxOzoneBackend }} = await import({str(hud_js)!r});
            const {{ parseLaunchProfile }} = await import({str(lp_js)!r});
            const {{ readDesktopLaunchConfig, planLaunchSwitches }} = await import({str(rh_js)!r});
            const env = {{ WAYLAND_DISPLAY: 'wayland-1', DISPLAY: ':0' }};
            assert.deepEqual(wslgLaunchArgs(['--ozone-platform-hint=x11'], env, 'linux', [], false),
                             ['--ozone-platform-hint=x11', '--ozone-platform=x11']);
            assert.deepEqual(wslgLaunchArgs(['--ozone-platform-hint=wayland'], env, 'linux', [], true),
                             ['--ozone-platform-hint=wayland', '--ozone-platform=wayland']);
            assert.deepEqual(wslgLaunchArgs([], env, 'linux', ['--ozone-platform-hint', 'x11'], false),
                             ['--ozone-platform=x11']);
            assert.deepEqual(wslgLaunchArgs(['--', '--ozone-platform-hint=x11'], env, 'linux', [], false),
                             ['--ozone-platform=wayland', '--', '--ozone-platform-hint=x11']);
            assert.deepEqual(wslgLaunchArgs(['--', '--ozone-platform=x11'], env, 'linux', [], false),
                             ['--ozone-platform=wayland', '--', '--ozone-platform=x11']);
            assert.deepEqual(wslgLaunchArgs(['--ozone-platform-hint=x11', '--', '--ozone-platform-hint=wayland'], env, 'linux', [], false),
                             ['--ozone-platform-hint=x11', '--ozone-platform=x11', '--', '--ozone-platform-hint=wayland']);
            assert.equal(linuxOzoneBackend(env, ['--ozone-platform=x11']), 'x11');
            assert.equal(linuxOzoneBackend(env, ['--ozone-platform', 'x11']), 'x11');
            assert.equal(linuxOzoneBackend(env, ['--ozone-platform=wayland']), 'wayland');
            assert.equal(linuxOzoneBackend(env, ['--ozone-platform=wayland', '--', '--ozone-platform=x11']), 'wayland');
            assert.equal(linuxOzoneBackend({{ ...env, XDG_SESSION_TYPE: 'wayland' }}, ['--', '--ozone-platform=x11']), 'wayland');
            assert.equal(linuxOzoneBackend({{ ...env, XDG_SESSION_TYPE: 'wayland' }}, ['--', '--ozone-platform-hint=x11']), 'wayland');
            // P3-6 / P3-7: -- delimiter & NUL rejection across Electron launch parsers.
            assert.equal(parseLaunchProfile(['--', '--profile=work']), null);
            assert.equal(parseLaunchProfile(['--profile=work', '--', '--profile=other']), 'work');
            const cfgNul = readDesktopLaunchConfig('desktop:\\n  electron_flags: ["--ozone-platform=wayland\\0foo", "--foo=bar"]\\n  renderer_max_old_space_mb: 4096\\n');
            assert.deepEqual(cfgNul.electronFlags, ['--foo=bar']);
            const planned = planLaunchSwitches(cfgNul, ['--', '--js-flags=--max-old-space-size=64']);
            assert.deepEqual(planned.find(s => s.name === 'js-flags'), {{ name: 'js-flags', value: '--max-old-space-size=4096' }});
            // Round 7 P3-6: --js-flags lookahead must NOT consume -- or NUL-bearing next token.
            const plannedDelim = planLaunchSwitches(cfgNul, ['--js-flags', '--', '--js-flags=--max-old-space-size=8192']);
            assert.deepEqual(plannedDelim.find(s => s.name === 'js-flags'), {{ name: 'js-flags', value: '--max-old-space-size=4096' }});
            const plannedNulNext = planLaunchSwitches(cfgNul, ['--js-flags', '--max-old-space-size=8192\\0bad']);
            assert.deepEqual(plannedNulNext.find(s => s.name === 'js-flags'), {{ name: 'js-flags', value: '--max-old-space-size=4096' }});
            // Round 7 P3-8: URI tokens must never be consumed as split Ozone values.
            assert.deepEqual(wslgLaunchArgs(['--ozone-platform-hint', 'hermes://launch'], {{ ...env, ELECTRON_OZONE_PLATFORM_HINT: 'x11' }}, 'linux', [], false),
                             ['--ozone-platform-hint', 'hermes://launch', '--ozone-platform=x11']);
            assert.deepEqual(wslgLaunchArgs([], {{ ...env, ELECTRON_OZONE_PLATFORM_HINT: 'x11' }}, 'linux', ['--ozone-platform-hint', 'hermes://launch'], false),
                             ['--ozone-platform=x11']);
            assert.equal(linuxOzoneBackend({{ ...env, XDG_SESSION_TYPE: 'wayland', ELECTRON_OZONE_PLATFORM_HINT: 'x11' }}, ['--ozone-platform-hint', 'hermes://launch']), 'x11');
            assert.equal(linuxOzoneBackend({{ ...env, XDG_SESSION_TYPE: 'wayland' }}, ['--ozone-platform', 'hermes://launch']), 'wayland');
            // Round 7 P3-7: feature-flags, preview-guest-escape, GPU/sandbox fallbacks respect --.
            const ff_js = path.resolve(path.dirname({str(wslg_js)!r}), 'feature-flags.ts');
            const pge_js = path.resolve(path.dirname({str(wslg_js)!r}), 'preview-guest-escape.ts');
            const gpu_js = path.resolve(path.dirname({str(wslg_js)!r}), 'windows-stack-cookie-fallback.ts');
            const sb_js = path.resolve(path.dirname({str(wslg_js)!r}), 'windows-sandbox-fallback.ts');
            const bs_js = path.resolve(path.dirname({str(wslg_js)!r}), 'bundle-swap.ts');
            const ar_js = path.resolve(path.dirname({str(wslg_js)!r}), 'app-relaunch.ts');
            const nv_js = path.resolve(path.dirname({str(wslg_js)!r}), 'linux-nvidia-egl-recovery.ts');
            const {{ sshGatewayAttachEnabled }} = await import(ff_js);
            const {{ hasClosePreviewFlag }} = await import(pge_js);
            const {{ alreadyHasDisableGpu, buildDisableGpuRelaunchArgs }} = await import(gpu_js);
            const {{ alreadyHasNoSandbox, buildNoSandboxRelaunchArgs }} = await import(sb_js);
            const {{ buildDeferredWrapperRelaunchArgs, insertArgsBeforeDelimiter, relaunchDeferredNativeWrapper, BUNDLE_SWAP_RELAUNCH_FLAG }} = await import(bs_js);
            const {{ createAppRelauncher }} = await import(ar_js);
            const {{ createNvidiaEglRecovery }} = await import(nv_js);
            assert.equal(sshGatewayAttachEnabled(['--', '--no-ssh-gateway-attach']), true);
            assert.equal(sshGatewayAttachEnabled(['--no-ssh-gateway-attach']), false);
            assert.equal(hasClosePreviewFlag(['--', '--close-preview']), false);
            assert.equal(hasClosePreviewFlag(['--close-preview']), true);
            assert.equal(alreadyHasDisableGpu(['--', '--disable-gpu'], {{}}), false);
            assert.deepEqual(buildDisableGpuRelaunchArgs(['--foo', '--', '--disable-gpu']),
                             ['--foo', '--disable-gpu', '--disable-gpu-compositing', '--', '--disable-gpu']);
            assert.equal(alreadyHasNoSandbox(['--', '--no-sandbox'], {{}}), false);
            assert.deepEqual(buildNoSandboxRelaunchArgs(['--foo', '--', '--no-sandbox']),
                             ['--foo', '--no-sandbox', '--', '--no-sandbox']);
            // Round 8 P3-5 & P3-6: readDesktopLaunchConfig drops >131071-byte flags and dangling
            // Ozone switches centrally before both entry.ts and main.ts; wslgLaunchArgs guards oversized platform values.
            const cfgSan = readDesktopLaunchConfig(
              'desktop:\\n  electron_flags:\\n' +
              '    - "--ozone-platform"\\n' +
              '    - "--ozone-platform-hint"\\n' +
              '    - "hermes://launch"\\n' +
              '    - "--ozone-platform=' + 'x'.repeat(131080) + '"\\n' +
              '    - "--ozone-platform-hint"\\n' +
              '    - "x11"\\n' +
              '    - "--"\\n' +
              '    - "--ozone-platform"\\n'
            );
            assert.deepEqual(cfgSan.electronFlags, ['hermes://launch', '--ozone-platform-hint=x11', '--', '--ozone-platform']);
            const cfgDangling = readDesktopLaunchConfig('desktop:\\n  electron_flags:\\n    - "--ozone-platform"\\n');
            assert.deepEqual(cfgDangling.electronFlags, []);
            assert.deepEqual(wslgLaunchArgs(['hermes://launch'], env, 'linux', cfgDangling.electronFlags, false),
                             ['hermes://launch', '--ozone-platform=wayland']);
            assert.equal(wslgLaunchArgs([], env, 'linux', ['--ozone-platform=' + 'x'.repeat(131080)], false), null);
            // Round 9 P3-6: Oversized Ozone value is consumed alongside its switch and never re-pairs the next token.
            const cfgOversizedPair = readDesktopLaunchConfig(
              'desktop:\\n  electron_flags:\\n' +
              '    - "--ozone-platform"\\n' +
              '    - "' + 'x'.repeat(131080) + '"\\n' +
              '    - "doc.txt"\\n'
            );
            assert.deepEqual(cfgOversizedPair.electronFlags, ['doc.txt']);
            const cfgNulPair = readDesktopLaunchConfig(
              'desktop:\\n  electron_flags:\\n' +
              '    - "--ozone-platform"\\n' +
              '    - "x11\\0bad"\\n' +
              '    - "doc.txt"\\n'
            );
            assert.deepEqual(cfgNulPair.electronFlags, ['doc.txt']);
            // Round 8 P3-7: NVIDIA EGL recovery ignores post--- swiftshader and inserts switches before --.
            assert.deepEqual(insertArgsBeforeDelimiter(['--foo', '--', '--bar'], ['--use-angle=swiftshader']),
                             ['--foo', '--use-angle=swiftshader', '--', '--bar']);
            let nvRelaunchArgs = null;
            const nvOpts = {{
              platform: 'linux',
              userData: '/proc/nonexistent-unwritable-hermes-dir',
              primary: true,
              driverMajor: 580,
              driverVersion: '580.0',
              appVersion: '1.0.8',
              env: {{ WAYLAND_DISPLAY: 'wayland-1' }},
              bootWindow: {{ afterBootWindow: () => false, markFirstReveal: () => {{}} }},
              relaunch: ea => {{ nvRelaunchArgs = ea; }},
              log: () => {{}},
            }};
            const nvRecPostDelim = createNvidiaEglRecovery({{ ...nvOpts, argv: ['Hermes', '--', '--use-angle=swiftshader'] }});
            assert.equal(nvRecPostDelim.gpuDied({{ type: 'GPU', reason: 'crashed', exitCode: 1 }}, false), true);
            assert.deepEqual(nvRelaunchArgs, ['--use-angle=swiftshader']);
            const nvRecPreDelim = createNvidiaEglRecovery({{ ...nvOpts, argv: ['Hermes', '--use-angle=swiftshader'] }});
            assert.equal(nvRecPreDelim.gpuDied({{ type: 'GPU', reason: 'crashed', exitCode: 1 }}, false), false);
            // Round 7 P2-2 & Round 8 P2-4: deferred wrapper relaunch restores caller argv from snapshot
            // and drops temporary synthesized env defaults (e.g. HERMES_DESKTOP_PASSWORD_STORE) on execPath relaunch.
            assert.deepEqual(buildDeferredWrapperRelaunchArgs(['--disable-setuid-sandbox', '--foo', '--', '--bar'], [BUNDLE_SWAP_RELAUNCH_FLAG]),
                             ['--foo', BUNDLE_SWAP_RELAUNCH_FLAG, '--', '--bar']);
            assert.deepEqual(
              buildDeferredWrapperRelaunchArgs(
                ['--disable-setuid-sandbox', '--ozone-platform=wayland'],
                [BUNDLE_SWAP_RELAUNCH_FLAG],
                JSON.stringify(['--foo', '--', '--bar'])
              ),
              ['--foo', BUNDLE_SWAP_RELAUNCH_FLAG, '--', '--bar']
            );
            assert.deepEqual(
              buildDeferredWrapperRelaunchArgs(
                ['--disable-setuid-sandbox', '--ozone-platform=wayland'],
                [BUNDLE_SWAP_RELAUNCH_FLAG],
                JSON.stringify([])
              ),
              [BUNDLE_SWAP_RELAUNCH_FLAG]
            );
            // Round 9 P3-4: chunked deferred caller args env snapshot reassembles intact.
            assert.deepEqual(
              buildDeferredWrapperRelaunchArgs(
                ['--disable-setuid-sandbox', '--ozone-platform=wayland'],
                [BUNDLE_SWAP_RELAUNCH_FLAG],
                {{
                  HERMES_DESKTOP_DEFERRED_CALLER_ARGS_CHUNKS: '2',
                  HERMES_DESKTOP_DEFERRED_CALLER_ARGS_JSON_0: '["--alpha",',
                  HERMES_DESKTOP_DEFERRED_CALLER_ARGS_JSON_1: '"--","doc.txt"]',
                }}
              ),
              ['--alpha', BUNDLE_SWAP_RELAUNCH_FLAG, '--', 'doc.txt']
            );
            // End-to-end createAppRelauncher env cleanup via real trampoline spawnRelaunch:
            // with options.execPath it strips HERMES_DESKTOP_DEFERRED_DROP_ENV keys and deferred vars;
            // without options.execPath it preserves HERMES_DESKTOP_PASSWORD_STORE.
            const relTmp = fs.mkdtempSync(path.join(path.dirname({str(wslg_js)!r}), 'ar-test-'));
            try {{
              const dumpScript = (outFile) => [
                '#!/usr/bin/python',
                'import json, os, sys',
                'data = dict(',
                '    args=sys.argv[1:],',
                '    store=os.environ.get("HERMES_DESKTOP_PASSWORD_STORE"),',
                '    keep=os.environ.get("USER_KEEP"),',
                '    dw=os.environ.get("HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER"),',
                '    da=os.environ.get("HERMES_DESKTOP_DEFERRED_CALLER_ARGS_JSON"),',
                '    dc=os.environ.get("HERMES_DESKTOP_DEFERRED_CALLER_ARGS_CHUNKS"),',
                '    d0=os.environ.get("HERMES_DESKTOP_DEFERRED_CALLER_ARGS_JSON_0"),',
                '    dd=os.environ.get("HERMES_DESKTOP_DEFERRED_DROP_ENV"),',
                '    hr=os.environ.get("HERMES_DESKTOP_DEFERRED_HANDOFF_RUN_ID"),',
                '    hs=os.environ.get("HERMES_DESKTOP_DEFERRED_HANDOFF_STARTED_AT"),',
                '    ou=os.environ.get("HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH"),',
                '    rc=os.environ.get("HERMES_DESKTOP_DEFERRED_RELAUNCH_COUNT"),',
                ')',
                'open(' + JSON.stringify(outFile) + ', "w").write(json.dumps(data))',
              ].join('\\n') + '\\n';
              const out1 = path.join(relTmp, 'out1.json');
              const out2 = path.join(relTmp, 'out2.json');
              const fakeWrap = path.join(relTmp, 'wrap.sh');
              const fakeSelf = path.join(relTmp, 'self.sh');
              fs.writeFileSync(fakeWrap, dumpScript(out1));
              fs.chmodSync(fakeWrap, 0o755);
              fs.writeFileSync(fakeSelf, dumpScript(out2));
              fs.chmodSync(fakeSelf, 0o755);
              const baseRelEnv = {{
                PATH: process.env.PATH,
                HERMES_DESKTOP_PASSWORD_STORE: 'gnome-libsecret',
                USER_KEEP: '1',
                HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER: fakeWrap,
                HERMES_DESKTOP_DEFERRED_CALLER_ARGS_JSON: '[]',
                HERMES_DESKTOP_DEFERRED_CALLER_ARGS_CHUNKS: '1',
                HERMES_DESKTOP_DEFERRED_CALLER_ARGS_JSON_0: '[]',
                HERMES_DESKTOP_DEFERRED_DROP_ENV: JSON.stringify(['HERMES_DESKTOP_PASSWORD_STORE']),
                HERMES_DESKTOP_DEFERRED_HANDOFF_RUN_ID: 'r13-early-run',
                HERMES_DESKTOP_DEFERRED_HANDOFF_STARTED_AT: '1700000123',
                HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH: '1',
                HERMES_DESKTOP_DEFERRED_RELAUNCH_COUNT: '1',
              }};
              const {{ spawnSync }} = await import('node:child_process');
              const runRel = (useExecPath) => {{
                const script = `
                  import fs from 'node:fs';
                  import module from 'node:module';
                  import path from 'node:path';
                  import {{ fileURLToPath, pathToFileURL }} from 'node:url';
                  module.registerHooks({{
                    resolve(specifier, context, nextResolve) {{
                      if (specifier.startsWith('.') && !path.extname(specifier) && context.parentURL) {{
                        const base = path.resolve(path.dirname(fileURLToPath(context.parentURL)), specifier);
                        for (const ext of ['.ts', '.mjs', '.js']) {{
                          if (fs.existsSync(base + ext)) return {{ shortCircuit: true, url: pathToFileURL(base + ext).href }};
                        }}
                      }}
                      return nextResolve(specifier, context);
                    }},
                  }});
                  const {{ createAppRelauncher }} = await import(${{JSON.stringify(ar_js)}});
                  const fakeApp = {{ commandLine: {{ hasSwitch: () => false }}, relaunch: () => {{}}, releaseSingleInstanceLock: () => {{}}, exit: () => process.exit(0) }};
                  const rel = createAppRelauncher(fakeApp, 'linux', ${{JSON.stringify(fakeSelf)}}, ${{JSON.stringify(baseRelEnv)}});
                  rel.relaunch(${{useExecPath ? JSON.stringify({{ execPath: fakeWrap, args: [BUNDLE_SWAP_RELAUNCH_FLAG] }}) : JSON.stringify({{ args: ['--use-angle=swiftshader'] }})}});
                  rel.exit(0);
                `;
                const r = spawnSync(process.execPath, ['-e', script], {{ encoding: 'utf8' }});
                assert.equal(r.status, 0, r.stderr);
              }};
              const waitJson = (p) => {{
                const end = Date.now() + 5000;
                while (Date.now() < end) {{
                  if (fs.existsSync(p) && fs.statSync(p).size > 0) return JSON.parse(fs.readFileSync(p, 'utf8'));
                  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 20);
                }}
                throw new Error('timed out waiting for ' + p);
              }};
              runRel(true);
              const got1 = waitJson(out1);
              assert.deepEqual(got1.args, [BUNDLE_SWAP_RELAUNCH_FLAG]);
              assert.equal(got1.store, null);
              assert.equal(got1.dw, null);
              assert.equal(got1.da, null);
              assert.equal(got1.dc, null);
              assert.equal(got1.d0, null);
              assert.equal(got1.dd, null);
              assert.equal(got1.hr, null);
              assert.equal(got1.hs, null);
              assert.equal(got1.ou, null);
              assert.equal(got1.rc, '1');
              assert.equal(got1.keep, '1');
              runRel(false);
              const got2 = waitJson(out2);
              assert.deepEqual(got2.args, ['--use-angle=swiftshader']);
              assert.equal(got2.store, 'gnome-libsecret');
              assert.equal(got2.hr, 'r13-early-run', 'R13 P3-4: early self-relaunch must preserve unconsumed handoff run id');
              assert.equal(got2.hs, '1700000123', 'R13 P3-4: early self-relaunch must preserve unconsumed handoff started_at');
              assert.equal(got2.ou, '1', 'R13 P3-4: early self-relaunch must preserve unconsumed open-updates request');
            }} finally {{
              fs.rmSync(relTmp, {{ recursive: true, force: true }});
            }}
            const bsTmp = fs.mkdtempSync(path.join(path.dirname({str(wslg_js)!r}), 'bs-test-'));
            try {{
              const relDir = path.join(bsTmp, 'apps/desktop/release/linux-unpacked');
              fs.mkdirSync(path.join(relDir, 'resources'), {{ recursive: true }});
              const fakeNative = path.join(relDir, 'Hermes');
              fs.writeFileSync(fakeNative, '#!/bin/sh\\nexit 0\\n');
              fs.chmodSync(fakeNative, 0o755);
              const fakeWrapper = path.join(bsTmp, 'hermes-desktop');
              fs.writeFileSync(fakeWrapper, '#!/bin/sh\\nexit 0\\n');
              fs.chmodSync(fakeWrapper, 0o755);
              const oldStamp = {{ commit: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', builtAt: '2026-01-01T00:00:00Z' }};
              const newStamp = {{ commit: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', builtAt: '2026-01-02T00:00:00Z' }};
              fs.writeFileSync(path.join(relDir, 'resources/install-stamp.json'), JSON.stringify(newStamp));
              let relaunched = null;
              let exited = false;
              const didRelaunch = relaunchDeferredNativeWrapper({{
                isPackaged: true, argv: ['Hermes'], running: oldStamp, updateRoot: bsTmp,
                wrapperPath: fakeWrapper,
                relaunch: (ep, ea) => {{ relaunched = [ep, ea]; }},
                exit: () => {{ exited = true; }},
                log: () => {{}},
              }});
              assert.equal(didRelaunch, true);
              assert.deepEqual(relaunched, [fakeWrapper, [BUNDLE_SWAP_RELAUNCH_FLAG]]);
              assert.equal(exited, true);
              // One-shot guard blocks second relaunch.
              assert.equal(relaunchDeferredNativeWrapper({{
                isPackaged: true, argv: ['Hermes', BUNDLE_SWAP_RELAUNCH_FLAG], running: oldStamp, updateRoot: bsTmp,
                wrapperPath: fakeWrapper, relaunch: () => {{ throw new Error('must not relaunch twice'); }},
                exit: () => {{}}, log: () => {{}},
              }}), false);
              // Round 9 P2-1: Matching stamp OR absent native binary still relaunches ONCE through
              // deferred wrapper so compatibility, IGNORE_EXISTING, and desktop settings re-evaluate.
              let relaunchedSame = null;
              assert.equal(relaunchDeferredNativeWrapper({{
                isPackaged: true, argv: ['Hermes'], running: newStamp, updateRoot: bsTmp,
                wrapperPath: fakeWrapper, relaunch: (ep, ea) => {{ relaunchedSame = [ep, ea]; }},
                exit: () => {{}}, log: () => {{}},
              }}), true);
              assert.deepEqual(relaunchedSame, [fakeWrapper, [BUNDLE_SWAP_RELAUNCH_FLAG]]);
              fs.unlinkSync(fakeNative);
              let relaunchedMissing = null;
              assert.equal(relaunchDeferredNativeWrapper({{
                isPackaged: true, argv: ['Hermes'], running: newStamp, updateRoot: bsTmp,
                wrapperPath: fakeWrapper, relaunch: (ep, ea) => {{ relaunchedMissing = [ep, ea]; }},
                exit: () => {{}}, log: () => {{}},
              }}), true);
              assert.deepEqual(relaunchedMissing, [fakeWrapper, [BUNDLE_SWAP_RELAUNCH_FLAG]]);
            }} finally {{
              fs.rmSync(bsTmp, {{ recursive: true, force: true }});
            }}
            // Round 9 P2-3 & P3-2: liveMarkerProbe ignoreOverrides keeps foreign-owner check closed
            // after Start anyway, and shared probe opens after 3 consecutive helper errors.
            const umg_js = path.resolve(path.dirname({str(wslg_js)!r}), 'update-marker-gate.ts');
            const {{ liveMarkerProbe, allowStartOverHold, markerHoldId }} = await import(umg_js);
            const mgTmp = fs.mkdtempSync(path.join(path.dirname({str(wslg_js)!r}), 'mg-test-'));
            try {{
              const deadMarkerPath = path.join(mgTmp, '.hermes-update-in-progress');
              const bodyBuf = Buffer.from('999999\\n1000\\n');
              fs.writeFileSync(deadMarkerPath, bodyBuf);
              const st = fs.statSync(deadMarkerPath);
              const holdId = markerHoldId(bodyBuf, {{ ino: st.ino, mtimeMs: st.mtimeMs }});
              let overSaw = false;
              const normalProbe = liveMarkerProbe({{
                hermesHome: mgTmp,
                reclaim: async () => ({{ kind: 'held' }}),
                onOverride: () => {{ overSaw = true; }},
                reprobeMs: 0,
              }});
              const strictProbe = liveMarkerProbe({{
                hermesHome: mgTmp,
                reclaim: async () => ({{ kind: 'held' }}),
                ignoreOverrides: true,
                reprobeMs: 0,
              }});
              assert.equal(await normalProbe(), true);
              allowStartOverHold(holdId);
              assert.equal(await normalProbe(), false);
              assert.equal(overSaw, true);
              assert.equal(await strictProbe(), true, 'P2-3: ignoreOverrides probe must stay closed after Start anyway');
              // P3-2: shared probe opens after 3 consecutive helper errors on a new dead marker.
              const errBody = Buffer.from('999998\\n1001\\n');
              fs.writeFileSync(deadMarkerPath, errBody);
              const errProbe = liveMarkerProbe({{
                hermesHome: mgTmp,
                reclaim: async () => ({{ kind: 'error', detail: 'unreadable' }}),
                ignoreOverrides: true,
                reprobeMs: 0,
              }});
              assert.equal(await errProbe(), true);
              assert.equal(await errProbe(), true);
              assert.equal(await errProbe(), false, 'P3-2: shared probe must open after 3 consecutive helper errors');
            }} finally {{
              fs.rmSync(mgTmp, {{ recursive: true, force: true }});
            }}
        """], check=True)

    # New upstream revisions expose the same helper from main_desktop instead,
    # returning a fifth option (renderer accessibility) where older ones returned four.
    (module / "main_desktop.py").write_text(helper)
    (module / "main.py").write_text('raise AssertionError("old helper import after update")\n')
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--ozone-platform=x11"], "disable_gpu": False}}))
    check_launch([url], wayland, ["--ozone-platform=x11", url], gpu="0")
    config.write_text(json.dumps({"desktop": {"renderer_accessibility": False}}))
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"], a11y="0")
    config.write_text(json.dumps({"desktop": {"renderer_accessibility": "off"}}))
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"], a11y="0")
    check_launch(overrides={**wayland, "HERMES_DESKTOP_RENDERER_ACCESSIBILITY": "1"},
                 expected_args=["--ozone-platform=wayland"], a11y="1")
    (module / "main_desktop.py").write_text(helper + '''
_current = _desktop_launch_options
def _desktop_launch_options():
    return _current()[:4]
''')
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    (module / "main_desktop.py").write_text(helper)
    config.unlink()
    (module / "main_desktop.py").write_text(helper + '\nimport os\nos.environ.update(' + repr({
        "ELECTRON_RUN_AS_NODE": "1", "PYTHONPATH": "/invalid", "PYTHONHOME": "/invalid",
        "HERMES_HOME": "/invalid", "HERMES_DESKTOP_DISABLE_GPU": "1",
        "HERMES_DESKTOP_PASSWORD_STORE": "basic", "ELECTRON_OZONE_PLATFORM_HINT": "x11",
    }) + ')\n')
    check_launch(overrides={**wayland, "HERMES_DESKTOP_DISABLE_GPU": "0"},
                 expected_args=["--ozone-platform=wayland"], gpu="0")
    (module / "main_desktop.py").write_text(helper)
    # P2-8: A failing settings helper (RuntimeError or failing settings interpreter)
    # must still launch Electron with clean defaults.
    (module / "main_desktop.py").write_text('def _desktop_launch_options(): raise RuntimeError("broken settings")\n')
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    (module / "main_desktop.py").write_text(helper)
    # Also test a broken settings interpreter (exits 1) falling back cleanly to launch defaults.
    (runtime / "venv/bin/python").unlink()
    (runtime / "venv/bin/python").write_text("#!/bin/sh\nexit 1\n")
    (runtime / "venv/bin/python").chmod(0o755)
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    # Round 7 P2-5: Timed-out settings interpreter whose leader exits while a SIGTERM-ignoring
    # descendant holds stdout open must fall back cleanly AND terminate the descendant.
    settings_desc_file = root / "settings-desc.pid"
    (runtime / "venv/bin/python").write_text(
        "#!/bin/sh\n"
        f"/usr/bin/python -I -c 'import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open(sys.argv[1], \"w\").write(str(os.getpid())); time.sleep(10)' {shlex.quote(str(settings_desc_file))} &\n"
        "exit 0\n"
    )
    (runtime / "venv/bin/python").chmod(0o755)
    check_launch(overrides={**wayland, "HERMES_PROBE_TIMEOUT_MS": "150"}, expected_args=["--ozone-platform=wayland"])
    s_dpid = int(settings_desc_file.read_text().strip())
    s_dead = False
    for _ in range(35):
        if not pid_alive(s_dpid):
            s_dead = True
            break
        time.sleep(0.02)
    assert s_dead, f"Round 7 P2-5 settings helper leaked descendant pid {s_dpid}"
    (runtime / "venv/bin/python").unlink()
    (runtime / "venv/bin/python").symlink_to(sys.executable)
    # P2-1: A timed-out health probe with a native binary present must force the patched packaged app.
    (runtime / "venv/bin/hermes").write_text("#!/bin/sh\nsleep 0.35\nexit 0\n")
    (runtime / "venv/bin/hermes").chmod(0o755)
    (subcommands / "gateway.py").write_text(real_gateway_py, encoding="utf-8")
    app = check_launch(overrides={**wayland, "HERMES_PROBE_TIMEOUT_MS": "100"}, expected_args=[], ignore=None)
    assert app == root.name, f"timed-out health probe must select patched packaged app, got {app}"
    (runtime / "venv/bin/hermes").write_text('#!/bin/bash\n[[ ${1:-} == "--version" ]] && { echo "Hermes Agent 2026.9.7"; exit 0; }\ntouch "$TEST_FORBIDDEN"\nexit 99\n')
    (runtime / "venv/bin/hermes").chmod(0o755)
    (subcommands / "gateway.py").write_text(legacy_gateway_py, encoding="utf-8")

    # Current runtimes have no venv in the checkout. Their multi-line CLI shim
    # exposes the store interpreter through --print-runtime-command, while the
    # committed environment carries the dependencies needed to read settings.
    shutil.move(runtime / "venv", root / "legacy-venv")
    store_python = home / ".hermes/tools/python/abc/bin/python3"
    store_python.parent.mkdir(parents=True)
    store_python.symlink_to(sys.executable)
    environment = home / ".hermes/installs/abc/environments/def/venv"
    interpreter = environment / "bin/python"
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(sys.executable)
    (environment / "pyvenv.cfg").write_text(f"home = {Path(sys.executable).parent}\n")
    site_packages = environment / f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
    site_packages.mkdir(parents=True)
    (site_packages / "runtime_dependency.py").write_text("available = True\n")
    (module / "config.py").write_text("""import json, os
from pathlib import Path
from runtime_dependency import available
def load_config():
    assert available
    path = Path(os.environ["HERMES_HOME"], "config.yaml")
    return json.loads(path.read_text()) if path.exists() else {}
""")
    pm = runtime / "pm"
    pm.mkdir()
    (pm / "__init__.py").touch()
    (pm / "environments.py").write_text(
        "from pathlib import Path\n"
        "import os\n"
        f"def committed_venv(project_root):\n"
        f"    assert os.environ.get('HERMES_HOME') == {str(home / '.hermes')!r}\n"
        f"    return Path({str(environment)!r})\n")
    command = [str(store_python), "-I", "-c", "import sys"]
    bootstrap = ("import json, sys\n"
                 "if sys.argv[1:] == ['--print-runtime-command']:\n"
                 f"    print(json.dumps({command!r}))\n"
                 "elif sys.argv[1:] == ['--version']:\n"
                 f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(runtime)!r})\n"
                 "else:\n"
                 "    raise SystemExit('unexpected CLI invocation')")
    (subcommands / "gateway.py").write_text(real_gateway_py, encoding="utf-8")
    shim = runtime / ".hermes/bin/hermes"
    shim.parent.mkdir(parents=True)
    shim.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", bootstrap])} "$@"\n')
    shim.chmod(0o755)
    config.write_text(json.dumps({"desktop": {"disable_gpu": True}}))
    # Modern v1.0.8 native runtime (has wslg-launch.ts) delegates automatic Ozone selection to Electron.
    wslg_marker = runtime / "apps/desktop/electron/wslg-launch.ts"
    wslg_marker.parent.mkdir(parents=True, exist_ok=True)
    wslg_marker.write_text("// marker\n")
    check_launch(overrides=wayland, expected_args=[], gpu="1")
    # Explicit profile HERMES_HOME is preserved during CLI --version probes while
    # shared root HERMES_HOME is used for PM discovery (pm/environments.py).
    profile_probe_bootstrap = (
        "import json, os, sys\n"
        "if sys.argv[1:] == ['--print-runtime-command']:\n"
        f"    assert os.environ.get('HERMES_HOME') == {str(home / '.hermes')!r}, os.environ.get('HERMES_HOME')\n"
        f"    print(json.dumps({command!r}))\n"
        "elif sys.argv[1:] == ['--version']:\n"
        f"    assert os.environ.get('HERMES_HOME') == {profile_home!r}, os.environ.get('HERMES_HOME')\n"
        f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(runtime)!r})\n"
        "else:\n"
        "    raise SystemExit('unexpected CLI invocation')\n"
    )
    shim.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", profile_probe_bootstrap])} "$@"\n')
    shim.chmod(0o755)
    # Round 7 P2-4: On a v1.0.8 compatible checkout with a native rebuild, explicit profile
    # HERMES_HOME and -- delimiter arguments select the patched packaged binary.
    app = check_launch(overrides={**wayland, "HERMES_HOME": profile_home}, expected_args=[], gpu="1", expected_home=profile_home)
    assert app == root.name, f"Round 7 P2-4 profile home must select patched packaged binary, got {app}"
    shim.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", bootstrap])} "$@"\n')
    shim.chmod(0o755)
    app = check_launch(["--", "--profile=work"], wayland, ["--", "--profile=work"], gpu="1")
    assert app == root.name, f"Round 7 P2-4 -- delimiter must select patched packaged binary, got {app}"
    app = check_launch(["--", "--hermes-sandbox-probe"], wayland, ["--", "--hermes-sandbox-probe"], gpu="1")
    assert app == root.name, f"Round 7 P2-4 -- --hermes-sandbox-probe must select patched packaged binary, got {app}"
    # Round 7 P2-3 & P2-2: An update starting DURING --version probe stops subsequent
    # --print-runtime-command/settings probing, forces the patched packaged app, and records
    # HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER for guarded one-shot relaunch after update clearance.
    mid_updater = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    mid_marker = home / ".hermes/.hermes-update-in-progress"
    try:
        mid_probe_bootstrap = (
            "import os, pathlib, sys, time\n"
            "if sys.argv[1:] == ['--version']:\n"
            f"    pathlib.Path({str(mid_marker)!r}).write_text(f'{mid_updater.pid}\\n{{int(time.time())}}\\n')\n"
            f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(runtime)!r})\n"
            "else:\n"
            "    open(os.environ['TEST_FORBIDDEN'], 'w').write('ran after live update')\n"
            "    raise SystemExit(99)\n"
        )
        shim.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", mid_probe_bootstrap])} "$@"\n')
        shim.chmod(0o755)
        app = check_launch(overrides=wayland, expected_args=[], gpu=None, ignore=None,
                           expected_deferred_wrapper=str(test_launcher.resolve()))
        assert app == root.name, f"Round 7 P2-3 mid-probe update must force packaged app, got {app}"
        # R13 P2-8: A second live update encountered on a deferred relaunch re-arms
        # deferred wrapper selection (stripping --hermes-bundle-swap-relaunched) up to
        # the bounded cap (3), then stops re-arming once the cap is reached.
        app = check_launch(["--hermes-bundle-swap-relaunched"], wayland, [],
                           gpu=None, ignore=None, expected_deferred_wrapper=str(test_launcher.resolve()))
        assert app == root.name
        app = check_launch(["--hermes-bundle-swap-relaunched"],
                           {**wayland, "HERMES_DESKTOP_DEFERRED_RELAUNCH_COUNT": "3"},
                           ["--hermes-bundle-swap-relaunched"],
                           gpu=None, ignore=None, expected_deferred_wrapper=None)
        assert app == root.name
    finally:
        mid_updater.terminate()
        mid_updater.wait(timeout=5)
        mid_marker.unlink(missing_ok=True)
    # Round 7 P3-4: Deeply nested JSON from --print-runtime-command must not crash discovery.
    deep_json_bootstrap = (
        "import sys\n"
        "if sys.argv[1:] == ['--print-runtime-command']:\n"
        "    print('[' * 2000 + ']' * 2000)\n"
        "elif sys.argv[1:] == ['--version']:\n"
        f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(runtime)!r})\n"
        "else:\n"
        "    raise SystemExit(2)\n"
    )
    shim.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", deep_json_bootstrap])} "$@"\n')
    shim.chmod(0o755)
    check_launch(overrides=wayland, expected_args=[], gpu=None)
    shim.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", bootstrap])} "$@"\n')
    shim.chmod(0o755)
    # Even when a native executable is present, a damaged CLI whose --version fails
    # must fall back to the packaged app with HERMES_DESKTOP_IGNORE_EXISTING=1.
    damaged_native_bootstrap = (
        "import json, sys\n"
        "if sys.argv[1:] == ['--print-runtime-command']:\n"
        f"    print(json.dumps({command!r}))\n"
        "elif sys.argv[1:] == ['--version']:\n"
        "    raise SystemExit(1)\n"
        "else:\n"
        "    raise SystemExit('unexpected CLI invocation')"
    )
    shim.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", damaged_native_bootstrap])} "$@"\n')
    shim.chmod(0o755)
    app = check_launch(overrides=wayland, expected_args=[], ignore="1")
    assert app == root.name, app
    # Restore healthy shim and test ambient Python modules in cwd cannot hijack -I helpers.
    shim.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", bootstrap])} "$@"\n')
    shim.chmod(0o755)
    ambient_dir = root / "ambient-cwd"
    ambient_dir.mkdir()
    (ambient_dir / "json.py").write_text("raise RuntimeError('ambient json imported')\n")
    check_launch(overrides=wayland, expected_args=[], gpu="1", cwd=ambient_dir)
    wslg_marker.unlink()
    # Without wslg-launch.ts (legacy native runtime), the wrapper injects --ozone-platform=wayland.
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"], gpu="1")
    # A venv/ left in the checkout, like the one omacom/omarchy#13975's workaround links
    # to an older generation, lacks the dependency and must not win over the committed one.
    leftover = runtime / "venv/bin/python"
    leftover.parent.mkdir(parents=True)
    leftover.symlink_to(sys.executable)
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"], gpu="1")
    shutil.rmtree(runtime / "venv")
    shutil.rmtree(runtime / ".hermes")
    shutil.rmtree(pm)
    config.unlink()
    (module / "config.py").write_text("""import json, os
from pathlib import Path
def load_config():
    path = Path(os.environ["HERMES_HOME"], "config.yaml")
    return json.loads(path.read_text()) if path.exists() else {}
""")
    shutil.move(root / "legacy-venv", runtime / "venv")

    # Populated isolated installation (HERMES_DESKTOP_USER_DATA_DIR with HERMES_HOME unset):
    # wrapper passes HERMES_HOME=<isolated>/hermes-home to probes & PM discovery, loads
    # isolated settings, and still withholds HERMES_HOME from Electron's environment.
    iso_ud = root / "populated-isolated"
    iso_home = iso_ud / "hermes-home"
    iso_rt = iso_home / "hermes-agent"
    iso_mod = iso_rt / "hermes_cli"
    (iso_mod / "subcommands").mkdir(parents=True)
    (iso_mod / "__init__.py").touch()
    (iso_mod / "subcommands/__init__.py").touch()
    (iso_mod / "subcommands/gateway.py").write_text(real_gateway_py, encoding="utf-8")
    (iso_mod / "main.py").write_text(helper)
    (iso_mod / "main_desktop.py").write_text(helper)
    (iso_mod / "config.py").write_text("""import json, os
from pathlib import Path
def load_config():
    path = Path(os.environ["HERMES_HOME"], "config.yaml")
    return json.loads(path.read_text()) if path.exists() else {}
""")
    (iso_rt / "hermes_constants.py").write_text("import os\ndef with_hermes_node_path(env=None): return (os.environ if env is None else env).copy()\n")
    iso_pm = iso_rt / "pm"
    iso_pm.mkdir()
    (iso_pm / "__init__.py").touch()
    (iso_pm / "environments.py").write_text(
        "from pathlib import Path\nimport os\n"
        f"def committed_venv(project_root):\n"
        f"    assert os.environ.get('HERMES_HOME') == {str(iso_home)!r}, os.environ.get('HERMES_HOME')\n"
        f"    return Path({str(environment)!r})\n")
    iso_cli = iso_rt / ".hermes/bin/hermes"
    iso_cli.parent.mkdir(parents=True)
    iso_bootstrap = (
        "import json, os, sys\n"
        f"assert os.environ.get('HERMES_HOME') == {str(iso_home)!r}, os.environ.get('HERMES_HOME')\n"
        "if sys.argv[1:] == ['--print-runtime-command']:\n"
        f"    print(json.dumps({command!r}))\n"
        "elif sys.argv[1:] == ['--version']:\n"
        f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(iso_rt)!r})\n"
        "else:\n"
        "    raise SystemExit(1)\n"
    )
    iso_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", iso_bootstrap])} "$@"\n')
    iso_cli.chmod(0o755)
    (iso_home / "config.yaml").write_text(json.dumps({"desktop": {"disable_gpu": True}}))
    # Even if an upstream-rebuilt native binary sits under the isolated checkout,
    # isolated launches stay on the patched packaged binary so probe-home isolation holds.
    iso_native = iso_rt / "apps/desktop/release/linux-unpacked/Hermes"
    iso_native.parent.mkdir(parents=True)
    shutil.copyfile(executable, iso_native)
    iso_native.chmod(0o755)
    app = check_launch([url], {**wayland, "HERMES_DESKTOP_USER_DATA_DIR": str(iso_ud)}, [url],
                       gpu="1", ignore=None, expected_home=None)
    assert app == root.name, f"isolated launch must use patched packaged app, got {app}"
    # P2-6: Empty expansion ($EMPTY) and whitespace-only HERMES_HOME fall through to isolated home
    # and unset HERMES_HOME in Electron's environment.
    app = check_launch([url], {**wayland, "EMPTY": "", "HERMES_HOME": "$EMPTY", "HERMES_DESKTOP_USER_DATA_DIR": str(iso_ud)},
                       [url], gpu="1", ignore=None, expected_home=None, cwd=decoy_cwd)
    assert app == root.name
    app = check_launch([url], {**wayland, "HERMES_HOME": "   ", "HERMES_DESKTOP_USER_DATA_DIR": str(iso_ud)},
                       [url], gpu="1", ignore=None, expected_home=None, cwd=decoy_cwd)
    assert app == root.name
    # Verify patched Electron source-backend.ts, backend-resolution.ts, backend-probes.ts,
    # and updater-process.ts pass isolated HERMES_HOME, honor IGNORE_EXISTING in published
    # launcher discovery (preserving afterInstall), and enforce hard kill on hung probes.
    if node_bin and probe_home_patch.is_file():
        el_tree = root / "electron-probe-check"
        shutil.copytree(source / "apps/desktop/electron", el_tree / "apps/desktop/electron")
        for _src_rel in (
            "apps/desktop/src/store/updates.ts",
            "apps/desktop/src/store/machine-versions.ts",
            "apps/desktop/src/store/updates-everything-fanout.ts",
            "apps/desktop/src/app/settings/machine-version.tsx",
            "apps/desktop/src/app/settings/update-channel-row.tsx",
            "apps/desktop/src/global.d.ts",
        ):
            if (source / _src_rel).is_file():
                (el_tree / _src_rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / _src_rel, el_tree / _src_rel)
        if (source / "scripts/desktop-update/posix.sh").is_file():
            (el_tree / "scripts/desktop-update").mkdir(parents=True, exist_ok=True)
            for _du_name in ("posix.sh", "marker.sh", "ui.html", "serve-ui.py"):
                if (source / "scripts/desktop-update" / _du_name).is_file():
                    shutil.copyfile(source / "scripts/desktop-update" / _du_name, el_tree / "scripts/desktop-update" / _du_name)
                    if _du_name == "posix.sh":
                        (el_tree / "scripts/desktop-update/posix.sh").chmod(0o755)
        rev = subprocess.run(["git", "apply", "--reverse", "--check", str(probe_home_patch.resolve())],
                             cwd=el_tree, capture_output=True)
        if rev.returncode != 0:
            subprocess.run(["git", "apply", str(probe_home_patch.resolve())], cwd=el_tree, check=True)
        # Also test a historical isolated launcher under iso_home/bin/hermes.
        iso_hist_rt = root / "populated-isolated-hist/hermes-home/hermes-agent"
        iso_hist_home = iso_hist_rt.parent
        (iso_hist_rt / "hermes_cli").mkdir(parents=True)
        (iso_hist_rt / "hermes_cli/main.py").write_text("# marker\n")
        (iso_hist_rt / "hermes_cli/_launchers.py").write_text("# marker\n")
        iso_hist_cli = iso_hist_home / "bin/hermes"
        iso_hist_cli.parent.mkdir(parents=True)
        iso_hist_bootstrap = (
            "import os, sys\n"
            f"assert os.environ.get('HERMES_HOME') == {str(iso_hist_home)!r}, os.environ.get('HERMES_HOME')\n"
            "if sys.argv[1:] == ['--version']:\n"
            f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(iso_hist_rt)!r})\n"
            "else:\n"
            "    raise SystemExit(1)\n"
        )
        iso_hist_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", iso_hist_bootstrap])} "$@"\n')
        iso_hist_cli.chmod(0o755)
        # Published user-bin launcher fixture for resolvePublishedLauncherInstall() tests.
        pub_home = root / "pub-home"
        pub_cli = pub_home / ".local/bin/hermes"
        pub_cli.parent.mkdir(parents=True)
        pub_log = root / "pub-probe.log"
        pub_bootstrap = (
            "import os, sys\n"
            "from pathlib import Path\n"
            f"Path({str(pub_log)!r}).write_text(os.environ.get('HERMES_HOME', 'UNSET'))\n"
            "if sys.argv[1:] == ['--version']:\n"
            f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(iso_rt)!r})\n"
            "else:\n"
            "    raise SystemExit(1)\n"
        )
        pub_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", pub_bootstrap])} "$@"\n')
        pub_cli.chmod(0o755)
        # Hung launchers: (1) parent obeys SIGTERM while descendant ignores SIGTERM (P2-4),
        # (2) setsid descendant holds stdout open (P2-5), (3) oversized >1 MiB stdout (P3-2).
        hung_rt = root / "hung-probe-rt"
        (hung_rt / "hermes_cli").mkdir(parents=True)
        (hung_rt / "hermes_cli/main.py").write_text("# marker\n")
        (hung_rt / "hermes_cli/_launchers.py").write_text("# marker\n")
        hung_desc_file = root / "hung-el-desc.pids"
        hung_cli = hung_rt / ".hermes/bin/hermes"
        hung_cli.parent.mkdir(parents=True)
        hung_cli.write_text(
            "#!/bin/sh\n"
            f"/usr/bin/python -I -c 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(10)' >/dev/null 2>&1 &\n"
            f"echo $! >> {shlex.quote(str(hung_desc_file))}\n"
            "wait\n"
        )
        hung_cli.chmod(0o755)
        hung_hist_rt = root / "hung-hist-home/hermes-agent"
        (hung_hist_rt / "hermes_cli").mkdir(parents=True)
        (hung_hist_rt / "hermes_cli/main.py").write_text("# marker\n")
        (hung_hist_rt / "hermes_cli/_launchers.py").write_text("# marker\n")
        hung_hist_desc_file = root / "hung-hist-desc.pids"
        hung_hist_cli = hung_hist_rt.parent / "bin/hermes"
        hung_hist_cli.parent.mkdir(parents=True)
        hung_hist_cli.write_text(
            "#!/bin/sh\n"
            f"/usr/bin/python -I -c 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(10)' >/dev/null 2>&1 &\n"
            f"echo $! >> {shlex.quote(str(hung_hist_desc_file))}\n"
            "wait\n"
        )
        hung_hist_cli.chmod(0o755)
        setsid_cli = root / "setsid-launcher"
        setsid_cli.write_text("#!/bin/sh\nsetsid sleep 1.5 & wait\n")
        setsid_cli.chmod(0o755)
        huge_cli = root / "huge-launcher"
        huge_cli.write_text(f"#!/bin/sh\n/usr/bin/python -I -c \"print('Install directory: ' + {str(iso_rt)!r}); print('x' * 1100000)\"\n")
        huge_cli.chmod(0o755)

        sb_ts = (el_tree / "apps/desktop/electron/source-backend.ts").resolve()
        br_ts = (el_tree / "apps/desktop/electron/backend-resolution.ts").resolve()
        up_ts = (el_tree / "apps/desktop/electron/updater-process.ts").resolve()
        bp_ts = (el_tree / "apps/desktop/electron/backend-probes.ts").resolve()
        lrv_ts = (el_tree / "apps/desktop/electron/local-runtime-version.ts").resolve()
        node_env = {k: v for k, v in env.items() if k != "HERMES_HOME"}
        node_env["HOME"] = str(pub_home)
        node_env["HERMES_PROBE_TIMEOUT_MS"] = "100"
        # R17 P3-8: write generated ESM test runner to a file rather than passing
        # via `node -e` argv so longer TMPDIR paths never hit Linux MAX_ARG_STRLEN (E2BIG).
        node_test_script = root / "electron-runtime-tests.mjs"
        node_test_script.write_text(f"""
            import assert from 'node:assert/strict';
            import fs from 'node:fs';
            import module from 'node:module';
            import path from 'node:path';
            import {{ fileURLToPath, pathToFileURL }} from 'node:url';
            module.registerHooks({{
              resolve(specifier, context, nextResolve) {{
                if (specifier === 'electron') {{
                  return {{ shortCircuit: true, url: 'data:text/javascript,export const BrowserWindow = {{ getAllWindows: () => [] }}; export const ipcMain = {{ handle: () => {{}} }}; export const session = {{ defaultSession: null }};' }};
                }}
                if (specifier === './connection-registry') {{
                  return {{ shortCircuit: true, url: 'data:text/javascript,export const LOCAL_CONNECTION_ID = "local";' }};
                }}
                if (specifier === './local-gateway') {{
                  return {{ shortCircuit: true, url: 'data:text/javascript,export const runGatewayEnsure = async () => {{ throw new Error("unexpected runGatewayEnsure"); }};' }};
                }}
                if (specifier === './presence') {{
                  return {{ shortCircuit: true, url: 'data:text/javascript,export const sendToEveryWindow = () => {{}};' }};
                }}
                if (specifier === './updater/external') {{
                  return {{ shortCircuit: true, url: 'data:text/javascript,export const COMMIT_BUILD_UPDATE_MESSAGE = "";' }};
                }}
                if (specifier.startsWith('.') && !path.extname(specifier) && context.parentURL) {{
                  const base = path.resolve(path.dirname(fileURLToPath(context.parentURL)), specifier);
                  for (const ext of ['.ts', '.mjs', '.js']) {{
                    if (fs.existsSync(base + ext)) return {{ shortCircuit: true, url: pathToFileURL(base + ext).href }};
                  }}
                }}
                return nextResolve(specifier, context);
              }},
            }});
            const {{ resolveSourceInstallationBackend }} = await import({str(sb_ts)!r});
            const {{ createInstalledRuntimeGate, resolvePublishedLauncherInstall }} = await import({str(br_ts)!r});
            const {{ resolveInstallationLauncherIdentity, resolveInstallationLauncherAsync, launcherInstallRoot, launcherInstallDirectory }} = await import({str(up_ts)!r});
            const {{ verifyHermesCli }} = await import({str(bp_ts)!r});
            const {{ resolveLocalRuntimeVersion, resolveDesktopClientVersion }} = await import({str(lrv_ts)!r});
            const nodePidAlive = pid => {{
              try {{
                const raw = fs.readFileSync(`/proc/${{pid}}/stat`, 'utf8');
                const rp = raw.lastIndexOf(')');
                if (rp === -1) return false;
                const state = raw.slice(rp + 2).trim().split(/\\s+/)[0];
                return Boolean(state) && state !== 'Z' && state !== 'X' && state !== 'x';
              }} catch {{
                return false;
              }}
            }};

            const staged = await resolveSourceInstallationBackend({str(iso_rt)!r}, ['serve'], {{ hermesHome: {str(iso_home)!r} }});
            assert.ok(staged, 'isolated staged backend should pass Electron second health probe');
            assert.equal(staged.command, {str(iso_cli)!r});
            assert.equal(staged.env.HERMES_HOME, undefined);

            const hist = await resolveSourceInstallationBackend({str(iso_hist_rt)!r}, ['serve'], {{ hermesHome: {str(iso_hist_home)!r} }});
            assert.ok(hist, 'isolated historical backend should pass Electron identity and second health probes');
            assert.equal(hist.command, {str(iso_hist_cli)!r});
            assert.equal(hist.env.HERMES_HOME, undefined);
            assert.equal(fs.readFileSync({str(pub_log)!r}, 'utf8'), {str(iso_hist_home)!r});
            fs.unlinkSync({str(pub_log)!r});

            // P2-1: IGNORE_EXISTING=1 skips published launcher discovery completely (no CLI spawn),
            // afterInstall() restores discovery and passes hermesHome to the published launcher.
            const gateIgnored = createInstalledRuntimeGate({{ HERMES_DESKTOP_IGNORE_EXISTING: '1' }}, () => {{}});
            const skipped = await resolvePublishedLauncherInstall(gateIgnored, ['serve'], {{
              activeRoot: {str(root / 'missing-active')!r}, hermesHome: {str(iso_home)!r}, isWindows: false, log: () => {{}}
            }});
            assert.equal(skipped, null);
            assert.equal(fs.existsSync({str(pub_log)!r}), false, 'IGNORE_EXISTING=1 must not probe ~/.local/bin/hermes');

            // P2-2: resolveDesktopClientVersion with skipLocal=true returns baked version without probing launcher.
            const bakedVer = await resolveDesktopClientVersion(
              {{ payload: 'bootstrap', version: '1.0.8' }}, {str(iso_rt)!r}, {str(iso_home)!r}, '1.0.8', {{ skipLocal: true }}
            );
            assert.equal(bakedVer, '1.0.8');

            const after = await gateIgnored.afterInstall(() => resolvePublishedLauncherInstall(gateIgnored, ['serve'], {{
              activeRoot: {str(root / 'missing-active')!r}, hermesHome: {str(iso_home)!r}, isWindows: false, log: () => {{}}
            }}));
            assert.ok(after, 'afterInstall() must re-enable published launcher resolution');
            assert.equal(fs.readFileSync({str(pub_log)!r}, 'utf8'), {str(iso_home)!r});

            // P2-7: verifyHermesCli and launcherInstallRoot forward hermesHome when HERMES_HOME is unset.
            fs.unlinkSync({str(pub_log)!r});
            assert.equal(await verifyHermesCli({str(pub_cli)!r}, {{ hermesHome: {str(iso_home)!r} }}), true);
            assert.equal(fs.readFileSync({str(pub_log)!r}, 'utf8'), {str(iso_home)!r});
            fs.unlinkSync({str(pub_log)!r});
            const overrideRoot = await launcherInstallRoot({str(pub_cli)!r}, {str(iso_home)!r});
            assert.equal(overrideRoot, fs.realpathSync({str(iso_rt)!r}));
            assert.equal(fs.readFileSync({str(pub_log)!r}, 'utf8'), {str(iso_home)!r});

            fs.unlinkSync({str(pub_log)!r});
            const gateNormal = createInstalledRuntimeGate({{}}, () => {{}});
            const normal = await resolvePublishedLauncherInstall(gateNormal, ['serve'], {{
              activeRoot: {str(root / 'missing-active')!r}, hermesHome: {str(iso_home)!r}, isWindows: false, log: () => {{}}
            }});
            assert.ok(normal);
            assert.equal(fs.readFileSync({str(pub_log)!r}, 'utf8'), {str(iso_home)!r});

            // P2-4 & P2-6: parent obeys SIGTERM while descendant ignores SIGTERM — all descendants die.
            const t0 = Date.now();
            const hungRes = await resolveSourceInstallationBackend({str(hung_rt)!r}, ['serve'], {{ hermesHome: {str(iso_home)!r} }});
            const elapsed0 = Date.now() - t0;
            assert.equal(hungRes, null, 'SIGTERM-ignoring hung probe must reject cleanly');
            assert.ok(elapsed0 < 3000, `execProbe took too long: ${{elapsed0}}ms`);

            const t1 = Date.now();
            const syncRes = resolveInstallationLauncherIdentity({str(hung_hist_rt)!r}, false, {str(hung_hist_rt.parent)!r});
            const elapsed1 = Date.now() - t1;
            assert.equal(syncRes.launcher, null);
            assert.equal(syncRes.timedOut, {str(hung_hist_cli)!r});
            assert.ok(elapsed1 < 1500, `sync identity probe took too long: ${{elapsed1}}ms`);

            const t2 = Date.now();
            const asyncRes = await resolveInstallationLauncherAsync({str(hung_hist_rt)!r}, false, {str(hung_hist_rt.parent)!r});
            const elapsed2 = Date.now() - t2;
            assert.equal(asyncRes, null);
            assert.ok(elapsed2 < 2000, `async identity probe took too long: ${{elapsed2}}ms`);

            // P2-5: setsid stdout-holding descendant and hung local-runtime-version settle at hard deadline.
            const t3 = Date.now();
            const setsidRes = await launcherInstallRoot({str(setsid_cli)!r}, {str(iso_home)!r});
            const elapsed3 = Date.now() - t3;
            assert.equal(setsidRes, undefined);
            assert.ok(elapsed3 < 1100, `setsid identity probe exceeded hard deadline: ${{elapsed3}}ms`);

            const t4 = Date.now();
            const hungVer = await resolveLocalRuntimeVersion({str(hung_rt)!r}, {str(iso_home)!r}, {{ launcher: {str(hung_cli)!r} }});
            const elapsed4 = Date.now() - t4;
            assert.equal(hungVer, '');
            assert.ok(elapsed4 < 1200, `resolveLocalRuntimeVersion exceeded hard deadline: ${{elapsed4}}ms`);

            // P3-2: >1 MiB stdout rejected by both sync and async identity probes.
        assert.equal(launcherInstallDirectory({str(huge_cli)!r}), null);
            assert.equal(await launcherInstallRoot({str(huge_cli)!r}, {str(iso_home)!r}), undefined);
            // Round 7 P3-2: Synchronous identity probe must ignore >1 MiB stderr without ENOBUFS.
            const loud_stderr_cli = path.join(path.dirname({str(huge_cli)!r}), 'loud-stderr-hermes');
            fs.writeFileSync(loud_stderr_cli, '#!/bin/sh\\n/usr/bin/python -I -c "import sys; print(\\'Install directory: ' + {str(runtime)!r} + '\\'); sys.stderr.write(\\'e\\' * 1100000)"\\n');
            fs.chmodSync(loud_stderr_cli, 0o755);
            assert.equal(launcherInstallDirectory(loud_stderr_cli, undefined, {str(iso_home)!r}), fs.realpathSync({str(runtime)!r}));
            // Round 7 P3-3: Local version refresh allows >64 KiB stdout (1 MiB limit).
            const big_ver_cli = path.join(path.dirname({str(huge_cli)!r}), 'big-ver-hermes');
            fs.writeFileSync(big_ver_cli, '#!/bin/sh\\n/usr/bin/python -I -c "print(\\'Hermes Agent v1.0.9\\'); print(\\'x\\' * 70000)"\\n');
            fs.chmodSync(big_ver_cli, 0o755);
            const bigVerRoot = fs.mkdtempSync(path.join(path.dirname({str(huge_cli)!r}), 'big-ver-rt-'));
            fs.mkdirSync(path.join(bigVerRoot, '.hermes/bin'), {{ recursive: true }});
            fs.copyFileSync(big_ver_cli, path.join(bigVerRoot, '.hermes/bin/hermes'));
            fs.chmodSync(path.join(bigVerRoot, '.hermes/bin/hermes'), 0o755);
            const gotBigVer = await resolveDesktopClientVersion({{ payload: 'bootstrap' }}, bigVerRoot, {str(iso_home)!r}, '1.0.8');
            assert.equal(gotBigVer, '1.0.9');
            // Round 9 P2-5 & P3-7: mid-probe update closure stops retries & fallback discovery,
            // and self-SIGTERMing Electron probes reap sleeping descendants.
            const bp_js = {str((el_tree / 'apps/desktop/electron/backend-probes.ts').resolve())!r};
            const {{ execProbe, setProbeUpdateGate, UpdateInProgressProbeError }} = await import(bp_js);
            const p25Tmp = fs.mkdtempSync(path.join(path.dirname({str(huge_cli)!r}), 'p25-test-'));
            try {{
              const gateFile = path.join(p25Tmp, 'closed');
              const countFile = path.join(p25Tmp, 'attempts');
              const selfSigDescFile = path.join(p25Tmp, 'sigterm-desc.pid');
              const p25Cli = path.join(p25Tmp, 'cli.sh');
              fs.writeFileSync(
                p25Cli,
                '#!/bin/sh\\n' +
                'echo x >> ' + JSON.stringify(countFile) + '\\n' +
                '/usr/bin/python -I -c "import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open(sys.argv[1], chr(119)).write(str(os.getpid())); time.sleep(10)" ' + JSON.stringify(selfSigDescFile) + ' >/dev/null 2>&1 &\\n' +
                'sleep 0.05\\n' +
                'touch ' + JSON.stringify(gateFile) + '\\n' +
                'kill -TERM $$\\n'
              );
              fs.chmodSync(p25Cli, 0o755);
              setProbeUpdateGate(async () => fs.existsSync(gateFile));
              try {{
                await assert.rejects(
                  () => execProbe(p25Cli, ['--version'], {{ timeout: 5000 }}),
                  err => err instanceof UpdateInProgressProbeError
                );
                assert.equal(fs.readFileSync(countFile, 'utf8').trim().split('\\n').length, 1, 'P2-5: execProbe must not retry once gate closes');
                // P3-7: verify self-SIGTERM descendant was reaped.
                const dpid = Number(fs.readFileSync(selfSigDescFile, 'utf8').trim());
                let dead = false;
                for (let k = 0; k < 40; k++) {{
                  if (!nodePidAlive(dpid)) {{ dead = true; break; }}
                  await new Promise(r => setTimeout(r, 25));
                }}
                assert.equal(dead, true, 'P3-7: self-SIGTERM Electron probe leaked descendant ' + dpid);
                // Published launcher fallback also rejects transiently when gate is closed.
                const gateOpen2 = createInstalledRuntimeGate({{}}, () => {{}});
                await assert.rejects(
                  () => resolvePublishedLauncherInstall(gateOpen2, ['serve'], {{
                    activeRoot: path.join(p25Tmp, 'missing'), hermesHome: {str(iso_home)!r}, isWindows: false, log: () => {{}}
                  }}),
                  err => err instanceof UpdateInProgressProbeError
                );
              }} finally {{
                setProbeUpdateGate(null);
              }}
            }} finally {{
              fs.rmSync(p25Tmp, {{ recursive: true, force: true }});
            }}
            // Round 7, Round 8 & Round 9 main.ts + updates.ts wiring checks:
            const mainSrc = fs.readFileSync(path.join(path.dirname({str(wslg_js)!r}), 'main.ts'), 'utf8');
            assert.ok(mainSrc.includes('async function isUpdateGateClosed()'), 'missing isUpdateGateClosed in main.ts');
            assert.ok(mainSrc.includes('async function hasForeignUpdateOwner()'), 'missing hasForeignUpdateOwner in main.ts');
            assert.ok(mainSrc.includes('const passiveForeignUpdateProbe = markerGateProbe('), 'missing shared passiveForeignUpdateProbe');
            assert.ok(mainSrc.includes('setProbeUpdateGate(() => isUpdateGateClosed())'), 'missing setProbeUpdateGate wiring');
            assert.ok(mainSrc.includes("reason: 'update-in-progress'"), 'checkUpdates must gate on live update');
            assert.ok(mainSrc.includes('relaunchDeferredNativeWrapper('), 'waitForUpdateToFinish must wire relaunchDeferredNativeWrapper');
            assert.ok(mainSrc.includes('void reconcileDeferredLocalUpdate()'), 'remote primary must trigger deferred update reconciliation');
            assert.ok(mainSrc.includes("if (localBackendLifecycle.signal.aborted || outcome === 'cancelled')"), 'P2-2: abort check must precede reporting/relaunch');
            assert.ok(mainSrc.includes("if (overridden) {{\\n      updateReconciliationDone = true\\n      void reportParkedRun()"), 'P2-3: overridden must precede clear/finished branches');
            assert.ok(mainSrc.includes("if (outcome === 'clear') {{\\n      if (await attemptDeferredWrapperRelaunch())"), 'outcome=clear must evaluate deferred wrapper relaunch');
            assert.ok(mainSrc.includes("ipcMain.handle('hermes:local-backend:probe', async () => {{\\n  if (await isUpdateGateClosed()) {{\\n    throw new Error('update-in-progress')"), 'local-backend:probe must reject transiently during live update');
            assert.ok(mainSrc.includes("if (await hasForeignUpdateOwner()) {{\\n        return {{ ok: false, error: 'update-in-progress'"), 'applyUpdates must check foreign owner before updateInFlight');
            assert.ok(mainSrc.includes("throw new Error('Another Hermes update is in progress. Please try again once it finishes.')"), 'P3-1: channel:set must reject transiently on closed gate');
            assert.ok(mainSrc.includes('installedRuntimeGate.isSkipped() || (await isUpdateGateClosed())'), 'P3-3: checkRendererSkew must suppress under IGNORE_EXISTING=1');
            assert.ok(mainSrc.includes('insertArgsBeforeDelimiter(process.argv.slice(1), extraArgs)'), 'NVIDIA EGL recovery relaunch must insert before --');
            assert.ok(mainSrc.includes('windowsSandboxFallbackActive || alreadyHasNoSandbox(process.argv, process.env)'), 'P3-10: bundle-swap must preserve existing sandbox choice');
            const updatesSrc = fs.readFileSync(path.join(path.dirname({str(wslg_js)!r}), '../src/store/updates.ts'), 'utf8');
            assert.ok(updatesSrc.includes("if (status.reason === 'update-in-progress')"), 'updates.ts must handle transient update-in-progress');
            assert.ok(updatesSrc.includes("persistString(FOCUS_RECHECK_KEY, '0')"), 'updates.ts must clear FOCUS_RECHECK_KEY on update-in-progress');
            assert.ok(updatesSrc.includes('transientRetryTimer'), 'updates.ts must schedule and clean up transientRetryTimer');
            assert.ok(updatesSrc.includes('if (previous && previous.supported)'), 'R10 P3-1: updates.ts must preserve previous usable status on update-in-progress');
            const csSrc = fs.readFileSync(path.join(path.dirname({str(wslg_js)!r}), 'updater/checkout-source.ts'), 'utf8');
            assert.ok(csSrc.includes('execBoundedProcess(execCommand, execArgs'), 'checkout-source.ts must use execBoundedProcess on POSIX');
            // Round 10 P2-1, P2-2, P2-3, P2-4, P2-6, P3-3, P3-4, P3-5, P3-6 behavioral checks:
            assert.ok(mainSrc.includes('async function isStartupUpdateGateClosed()'), 'R10 P2-1: missing isStartupUpdateGateClosed');
            assert.ok(mainSrc.includes('async function isInFlightUpdaterGateClosed()'), 'R10 P2-2: missing isInFlightUpdaterGateClosed');
            assert.ok(mainSrc.includes('probeGate: isInFlightUpdaterGateClosed'), 'R10 P2-2: preflightStateDb must pass isInFlightUpdaterGateClosed');
            assert.ok(mainSrc.includes('probeGate: isUpdateGateClosed'), 'R10 P2-4: local-backend:probe must pass passive isUpdateGateClosed');
            assert.ok(mainSrc.includes('return foreign || updateInFlight || isQuittingForHandoff'), 'R10 P2-4A: gate must recheck synchronous flags after async probe');
            assert.ok(mainSrc.includes('return coordinateDeferredWrapperRelaunch({{'), 'R10/R17/R19 P2-6B/P3-5/P2-13: attemptDeferredWrapperRelaunch must delegate to coordinateDeferredWrapperRelaunch');
            assert.ok(mainSrc.includes('(await attemptDeferredWrapperRelaunch()) ||\\n      (!closeHoldersOnReport &&\\n        !localBackendLifecycle.signal.aborted &&\\n        relaunchIntoSwappedBundle('), 'R10/R21 P3-3/P3-5: deferred wrapper must run before direct bundle swap and check abort signal');
            // Round 11 / Round 48 main.ts + checkout.ts wiring checks (P2-2..P2-7, P3-3, P3-4, P3-6):
            assert.ok(mainSrc.includes('resolveCheckoutUpdateStrategy({{\\n      probeGate: isUpdateGateClosed,\\n      pinnedIdentity: targetIdentity\\n    }})') && mainSrc.includes('resolveCheckoutUpdateStrategy({{ probeGate: isUpdateGateClosed, pinnedIdentity: targetIdentity }})'), 'R11/R48 P2-2/P2-3: passive update check and channel set must pass strict gate and pinnedIdentity');
            assert.ok(mainSrc.includes('resolveCheckoutUpdateStrategy({{\\n          probeGate: isInFlightUpdaterGateClosed,\\n          pinnedIdentity: preflightTargetIdentity\\n        }})'), 'R11/R48 P2-1/P2-3/P2-4: applyUpdates must pass in-flight updater gate and pre-async pinnedIdentity');
            assert.ok(mainSrc.includes('const preflightTargetIdentity = captureActiveCheckoutUpdateIdentity()'), 'R48 P2-1: applyUpdates must capture preflightTargetIdentity synchronously before async gate checks');
            const chSetStart = mainSrc.indexOf("'hermes:updates:channel:set'");
            const chSetEnd = mainSrc.indexOf('registerPrestageIpc(', chSetStart);
            const chSetBody = mainSrc.slice(chSetStart, chSetEnd);
            assert.ok(chSetBody.includes('if (hasUnresolvedCliOverrideUpdateTarget())'), 'R48 P2-2: channel:set must guard against unresolved CLI override targets');
            assert.ok(chSetBody.includes('displayedCheckoutUpdateIdentities.get(senderId)') && chSetBody.includes('checkoutUpdateTargetChanged(targetIdentity)'), 'R48/R50 P2-2: channel:set must validate per-sender displayed target identity and across async awaits');
            // Behavioral R48 P2-1/P2-2 check on createCheckoutStrategy: pinnedCheckoutIdentity refuses dispatch when resolveUpdateRoot switches checkouts mid-flight.
            const r48Mod = await import(path.join(path.dirname({str(wslg_js)!r}), 'updater/checkout.ts'));
            const r48IdMod = await import(path.join(path.dirname({str(wslg_js)!r}), 'updater-process.ts'));
            const r48Tmp = fs.mkdtempSync(path.join(path.dirname({str(huge_cli)!r}), 'r48-checkout-'));
            const r48A = path.join(r48Tmp, 'checkout-a');
            const r48B = path.join(r48Tmp, 'checkout-b');
            for (const dir of [r48A, r48B]) {{
              fs.mkdirSync(path.join(dir, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(dir, 'hermes_cli', 'main.py'), '# hermes\\n');
            }}
            const r48IdB = r48IdMod.captureCheckoutDirIdentity(r48B);
            let r48LiveRoot = r48A;
            let r48ReadCalled = false;
            const r48Strat = r48Mod.createCheckoutStrategy({{
              resolveUpdateRoot: () => r48LiveRoot,
              pinnedCheckoutIdentity: r48IdB,
              readSourceUpdate: async () => {{ r48ReadCalled = true; return {{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: r48LiveRoot }}; }},
              hermesHome: path.join(r48Tmp, 'home'),
              isWindows: false,
              isMac: false,
              defaultUpdateBranch: 'main',
              updateHandoffDwellMs: 50,
              resolveUpdaterBinary: () => null,
              remoteGatewayActive: () => false,
              rememberLog: () => {{}},
              emitUpdateProgress: () => {{}},
              startHermes: async () => {{}},
              stopBackendsForUpdate: async () => {{}},
              repairMacUpdaterHelper: () => {{}},
              preflightStateDb: async () => {{}},
              runningAppBundle: () => null,
              markQuittingForHandoff: () => {{}},
              quit: () => {{}}
            }});
            const r48Chk = await r48Strat.check({{ force: true, setChannel: 'canary' }});
            assert.strictEqual(r48Chk.reason, 'checkout-unavailable', 'R48 P2-2: check/setChannel must refuse when resolveUpdateRoot switched from pinned B to A');
            assert.strictEqual(r48ReadCalled, false, 'R48 P2-2: readSourceUpdate must not run after checkout switch');
            const r48App = await r48Strat.apply();
            assert.strictEqual(r48App.ok, false, 'R48 P2-1: apply must refuse when resolveUpdateRoot switched from pinned B to A');
            assert.strictEqual(r48App.error, 'checkout-unavailable', 'R48 P2-1: apply refusal error must be checkout-unavailable');
            assert.strictEqual(r48ReadCalled, false, 'R48 P2-1: apply must not call readSourceUpdate after checkout switch');
            // Behavioral R49 P2-2 / R50 P3-3 check: switching resolveUpdateRoot DURING readSourceUpdate (both normal return and assertTargetActive throw) must return consistent reason='checkout-unavailable' and error='update-already-running'.
            const r50ProbeMod = await import(path.join(path.dirname({str(wslg_js)!r}), 'backend-probes.ts'));
            for (const mode of ['return', 'throw']) {{
              r48LiveRoot = r48B;
              const r49MidSwitchStrat = r48Mod.createCheckoutStrategy({{
                resolveUpdateRoot: () => r48LiveRoot,
                pinnedCheckoutIdentity: r48IdB,
                readSourceUpdate: async (uRoot) => {{
                  r48LiveRoot = r48A;
                  if (mode === 'throw') {{
                    throw new r50ProbeMod.UpdateInProgressProbeError(uRoot, 'checkout-identity-changed');
                  }}
                  return {{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: r48B }};
                }},
                hermesHome: path.join(r48Tmp, 'home'),
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 50,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                rememberLog: () => {{}},
                emitUpdateProgress: () => {{}},
                startHermes: async () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: () => {{}},
                preflightStateDb: async () => {{}},
                runningAppBundle: () => null,
                markQuittingForHandoff: () => {{}},
                quit: () => {{}}
              }});
              const r49MidChk = await r49MidSwitchStrat.check({{ force: true }});
              assert.strictEqual(r49MidChk.reason, 'checkout-unavailable', `R49/R50 (${{mode}}): check() must reject stale status when resolveUpdateRoot switches`);
              assert.strictEqual(r49MidChk.error, 'update-already-running', `R50 P3-3 (${{mode}}): active target switch must report consistent error='update-already-running'`);
            }}
            // Wiring R49/R50/R51/R52/R53 checks: per-sender displayedCheckoutUpdateIdentities (including update-all confirmation-plan checkoutIdentity token + snapshot pinning, destroyed-sender guard, missing-initial-identity refusal, channelSelectable recording on partial errors like release-unavailable, channel:set throwing on unresolved-override/ignored-existing, physical disappearance error preservation), updates.ts excludes checkout-identity errors from cached fallback, and checkout-source calls assertTargetActive before spawn.
            const applyStart = mainSrc.indexOf('async function applyUpdates(');
            const applyEnd = mainSrc.indexOf('finally {{', applyStart);
            const applyBody = mainSrc.slice(applyStart, applyEnd);
            assert.ok(applyBody.includes('displayedCheckoutUpdateIdentities.get(senderId)') && applyBody.includes('pinnedDisplayedIdentity') && applyBody.includes('expectedCheckoutIdentityToken') && !applyBody.includes('displayedCheckoutUpdateIdentities.delete('), 'R49/R50/R52/R53: applyUpdates must read per-sender, bulk-pinned, and plan-bound checkout identity and preserve it on refusal');
            assert.ok(!chSetBody.includes('displayedCheckoutUpdateIdentities.delete(') && !chSetBody.includes("reason: 'unresolved-override'") && !chSetBody.includes("reason: 'ignored-existing'") && chSetBody.includes('if (result.supported && (!result.error || result.channelSelectable))') && chSetBody.includes('checkoutIdentityToken(targetIdentity) !== expectedCheckoutIdentity'), 'R49/R50/R52/R53/R54: channel:set must reject on unresolved-override/ignored-existing, validate expectedCheckoutIdentity, preserve displayed identity, and record identity when channelSelectable');
            const recStart = mainSrc.indexOf('function recordDisplayedCheckoutUpdateIdentity(');
            const recEnd = mainSrc.indexOf('function captureActiveCheckoutUpdateIdentity(', recStart);
            assert.ok(mainSrc.slice(recStart, recEnd).includes('sender?.isDestroyed?.()'), 'R51 P3-2: recordDisplayedCheckoutUpdateIdentity must skip destroyed senders');
            const updAllStart = mainSrc.indexOf("ipcMain.handle('hermes:connections:update-all'");
            const updAllEnd = mainSrc.indexOf('return {{ ok: true, results }}', updAllStart);
            const updAllBody = mainSrc.slice(updAllStart, updAllEnd);
            assert.ok(updAllStart >= 0 && updAllEnd > updAllStart && updAllBody.includes('const bulkPinnedIdentity =') && updAllBody.includes('pinnedDisplayedIdentity: bulkPinnedIdentity') && updAllBody.includes('expectedCheckoutIdentityToken: expectedLocalToken'), 'R51/R52/R53: hermes:connections:update-all must snapshot bulkPinnedIdentity and forward plan-bound localCheckoutIdentity to applyUpdates');
            const chkStart = mainSrc.indexOf('async function checkUpdates(');
            const chkEnd = mainSrc.indexOf('let updateInFlight =', chkStart);
            const chkBody = mainSrc.slice(chkStart, chkEnd);
            assert.ok(chkBody.includes('if (!targetIdentity || checkoutUpdateTargetChanged(targetIdentity))'), 'R52 P2-2: checkUpdates must refuse when initial targetIdentity is null');
            assert.ok(chkBody.includes('if (result.supported && (!result.error || result.channelSelectable))') && chkBody.includes('recordDisplayedCheckoutUpdateIdentity(senderId, targetIdentity, opts.sender)') && chkBody.includes('checkoutIdentity: checkoutIdentityToken(targetIdentity)'), 'R50/R53: checkUpdates must record displayed identity and attach checkoutIdentity token even when channelSelectable coexists with partial errors');
            assert.ok(chkBody.includes("error: physicalStillValid ? 'update-already-running' : 'checkout-unavailable'"), 'R51 P3-1: checkUpdates must preserve checkout-unavailable when pinned physical root disappeared');
            assert.ok(chkBody.split('displayedCheckoutUpdateIdentities.delete(').length === 2, 'R50 P2-1: checkUpdates must only delete sender identity on ignored-existing, preserving it on failed refreshes');
            const mvStoreSrc = fs.readFileSync(path.join(path.dirname({str(wslg_js)!r}), '../src/store/machine-versions.ts'), 'utf8');
            const mvUiSrc = fs.readFileSync(path.join(path.dirname({str(wslg_js)!r}), '../src/app/settings/machine-version.tsx'), 'utf8');
            const chRowSrc = fs.readFileSync(path.join(path.dirname({str(wslg_js)!r}), '../src/app/settings/update-channel-row.tsx'), 'utf8');
            const preloadSrc = fs.readFileSync(path.join(path.dirname({str(wslg_js)!r}), 'preload.ts'), 'utf8');
            // R53/R54/R55/R60 scoped + order-sensitive + behavioral assertions across all update entry points:
            assert.ok(mvStoreSrc.includes('client.checkoutIdentity'), 'R53: machine-versions.ts must propagate client.checkoutIdentity');
            const singleStart = mvUiSrc.indexOf('export async function updateMachine(');
            const singleEnd = mvUiSrc.indexOf('export function useUpdateAllMachines(', singleStart);
            const singleBody = mvUiSrc.slice(singleStart, singleEnd);
            const bulkStart = singleEnd;
            const bulkEnd = mvUiSrc.indexOf('export function MachineUpdateAction(', bulkStart);
            const bulkBody = mvUiSrc.slice(bulkStart, bulkEnd);
            for (const [label, body] of [['updateMachine', singleBody], ['useUpdateAllMachines', bulkBody]]) {{
              const guardPos = body.indexOf('isIntentionalNonSourceClientStatus(checkRes)');
              const failClosedPos = body.indexOf("localCheckoutIdentity = ''", guardPos);
              const uncheckedPos = body.indexOf('uncheckedLocalVersion(', failClosedPos);
              const pubPos = body.indexOf('markLocalVersionUnchecked(', uncheckedPos);
              const confirmPos = body.indexOf('await confirm(');
              const wcuPos = body.indexOf('withClientUpdater(');
              const planRecompPos = body.indexOf('updateAllPlan(', wcuPos);
              assert.ok(body.includes('machineVersionGeneration(') && !body.includes('$machineVersions.setKey('), `R60 P2-1: ${{label}} must capture probe generation and publish unchecked state through markLocalVersionUnchecked() instead of raw $machineVersions.setKey()`);
              assert.ok(body.includes('const {{ status: checkRes, superseded }} = await probeClientUpdateForLocalRow(() =>') && body.includes('isMachineVersionProbeCurrent(') && body.includes('if (!superseded) {{') && !body.includes('checkUpdates({{ force: false }})') && !body.includes('localCheckoutIdentity === undefined && window.hermesDesktop?.updates?.check'), `R57/R61/R62/R65 P2: ${{label}} must always validate local client status through probeClientUpdateForLocalRow() even when cached $updateStatus already carries a checkoutIdentity, and skip markLocalVersionUnchecked() when superseded`);
              assert.ok(guardPos > 0 && failClosedPos > guardPos && uncheckedPos > failClosedPos && pubPos > uncheckedPos && confirmPos > pubPos, `R54/R55/R57/R58/R60: ${{label}} must fail closed, mark local unchecked, and call markLocalVersionUnchecked() BEFORE await confirm()`);
              assert.ok(wcuPos > 0 && planRecompPos > wcuPos && confirmPos > planRecompPos, `R56/R57: ${{label}} must derive local version with withClientUpdater() and recompute updateAllPlan() BEFORE await confirm()`);
              assert.ok(body.includes('localCheckoutIdentity !== undefined ? {{ localCheckoutIdentity }} : {{}}'), `R53/R55 P3: ${{label}} must pass localCheckoutIdentity to updateAll()`);
            }}
            const bulkLocalFindPos = bulkBody.indexOf("const localRow = ordered.find(connection => connection.kind === 'local')");
            const bulkGenPos = bulkBody.indexOf('const localProbeGen = localRow ? machineVersionGeneration(localRow.id) : 0', bulkLocalFindPos);
            const bulkAwaitPos = bulkBody.indexOf('let answers = await answersPromise', bulkGenPos);
            const bulkPlanPos = bulkBody.indexOf('plan = updateAllPlan(ordered, answers)', bulkAwaitPos);
            const bulkEmptyPos = bulkBody.indexOf('if (plan.run.length === 0)');
            const bulkFinallyPos = bulkBody.indexOf('finally {{', bulkLocalFindPos);
            assert.ok(bulkLocalFindPos > 0 && bulkGenPos > bulkLocalFindPos && bulkAwaitPos > bulkGenPos && bulkPlanPos > bulkAwaitPos && bulkFinallyPos > bulkPlanPos && bulkEmptyPos > bulkFinallyPos, 'R57/R60: useUpdateAllMachines must capture localProbeGen before awaiting refreshMachineVersions, resolve localRow from ordered BEFORE empty-plan return, and keep busy active through fallback in try/finally');
            assert.ok(bulkBody.includes('if (!updateAll || busyRef.current)') && bulkBody.includes('hasLocalInPlan && localCheckoutIdentity !== undefined'), 'R56/R57: useUpdateAllMachines must prevent concurrent clicks via busyRef and only forward localCheckoutIdentity when local remains in plan.run');
            assert.ok(singleBody.includes("startActiveUpdate('client', nextShown.checkoutIdentity)") && singleBody.includes('probeClientUpdateForLocalRow('), 'R55/R66 P2: updateMachine viaApp shortcut must validate via probeClientUpdateForLocalRow before calling startActiveUpdate');
            // R56/R57/R58/R59/R60/R61 behavioral check of withClientUpdater() + publish() + followClientUpdater() + probeClientUpdateForLocalRow() + markLocalVersionUnchecked() + updateAllPlan() + uncheckedMachines() compiled directly from machine-versions.ts & updates.ts with a live subscription store:
            const wcuFnStart = mvStoreSrc.indexOf('const cleanVersion =');
            const wcuFnEnd = mvStoreSrc.indexOf('export const PROBE_ATTEMPTS', wcuFnStart);
            const pubStart = mvStoreSrc.indexOf('const probes = new Map');
            const pubEnd = mvStoreSrc.indexOf('/** Re-probe one machine', pubStart);
            const followStart = mvStoreSrc.indexOf('/** The app\\'s updater answered again:');
            const followEnd = mvStoreSrc.indexOf('/** A socket to a machine just opened', followStart);
            const planFnStart = mvStoreSrc.indexOf('export function updateAllPlan(');
            const mvHelpersSrc = module.stripTypeScriptTypes(
              mvStoreSrc.slice(wcuFnStart, wcuFnEnd) + '\\n' +
              mvStoreSrc.slice(pubStart, pubEnd) + '\\n' +
              mvStoreSrc.slice(followStart, followEnd) + '\\n' +
              mvStoreSrc.slice(planFnStart)
            ).replace(/export function /g, 'function ');
            const mockMvState = {{}};
            const mockMvStore = {{
              get: () => mockMvState,
              setKey: (k, v) => {{ mockMvState[k] = v; }}
            }};
            const r56LocalRow = {{ id: 'local', kind: 'local', label: 'Local' }};
            const mockRegStore = {{ get: () => ({{ connections: [r56LocalRow] }}) }};
            const makeMockAtom = (init) => {{
              let val = init;
              const listeners = new Set();
              return {{
                get: () => val,
                set: (next) => {{
                  if (Object.is(val, next)) return;
                  val = next;
                  for (const fn of [...listeners]) fn(val);
                }},
                listen: (fn) => {{
                  listeners.add(fn);
                  return () => listeners.delete(fn);
                }}
              }};
            }};
            const mockUpdateStatusAtom = makeMockAtom(null);
            const {{
              withClientUpdater: r56Wcu,
              updateAllPlan: r56Plan,
              uncheckedMachines: r58Unchecked,
              uncheckedLocalVersion: r59Unch,
              publish: r60Publish,
              followClientUpdater: r61Follow,
              isMachineVersionProbeCurrent: r61IsCurrent,
              markLocalVersionUnchecked: r60MarkUnchecked,
              machineVersionGeneration: r60Gen,
              _probes: r60Probes,
              _setClient: r60SetClient
            }} = Function(
              'shortVersion', 'isCloudMachineRow', '$machineVersions', '$connectionsRegistry', 'connectionTargetKey',
              `${{mvHelpersSrc}}\\nreturn {{ withClientUpdater, updateAllPlan, uncheckedMachines, uncheckedLocalVersion, publish, followClientUpdater, isMachineVersionProbeCurrent, markLocalVersionUnchecked, machineVersionGeneration, _probes: probes, _setClient: (c) => {{ clientUpdater = c; }} }};`
            )((v) => v, () => false, mockMvStore, mockRegStore, (r) => `${{r.kind}}:${{r.id}}`);
            r60SetClient(mockUpdateStatusAtom);
            mockUpdateStatusAtom.listen(r61Follow);
            const r56BackendBehind = {{ state: 'known', behind: 1, checked: true, cloud: false, current: '1.0.7', target: '1.0.8', updatable: true }};
            const r56ResolvedCurrent = r56Wcu(r56BackendBehind, {{ supported: true, behind: 0, updateAvailable: false, currentVersion: '1.0.8', checkoutIdentity: 'tok-C' }});
            assert.strictEqual(r56Plan([r56LocalRow], {{ local: r56ResolvedCurrent }}).run.length, 0, 'R56 P2-2: resolved checkout reporting current must be excluded from plan.run');
            const r56ResolvedDiffTarget = r56Wcu(r56BackendBehind, {{ supported: true, behind: 2, updateAvailable: true, currentVersion: '1.0.7', latestTag: '1.0.9', checkoutIdentity: 'tok-D' }});
            const r56DiffPlan = r56Plan([r56LocalRow], {{ local: r56ResolvedDiffTarget }});
            assert.strictEqual(r56DiffPlan.run.length, 1, 'R56 P2-2: resolved checkout behind must remain eligible');
            assert.strictEqual(r56DiffPlan.rows[0].version?.target, '1.0.9', 'R56 P2-2: confirm plan must display resolved checkout target release');
            assert.strictEqual(r56DiffPlan.rows[0].version?.checkoutIdentity, 'tok-D', 'R56 P2-2: resolved version must carry fallback checkoutIdentity');
            const r57BackendCurrent = {{ state: 'known', behind: 0, checked: true, cloud: false, current: '1.0.8', target: null, updatable: true }};
            for (const initLocal of [r57BackendCurrent, {{ state: 'unknown' }}]) {{
              const r57ResolvedBehind = r56Wcu(initLocal, {{ supported: true, behind: 1, updateAvailable: true, currentVersion: '1.0.8', latestTag: '1.0.9', checkoutIdentity: 'tok-E' }});
              const r57Plan = r56Plan([r56LocalRow], {{ local: r57ResolvedBehind }});
              assert.strictEqual(r57Plan.run.length, 1, 'R57 P2-2: initially current/unknown local row must become eligible when checkout updater reports behind');
              assert.strictEqual(r57Plan.rows[0].version?.checkoutIdentity, 'tok-E', 'R57 P2-2: promoted local row must carry checkoutIdentity');
            }}
            // R58/R59/R60/R61: Real publish() + probeClientUpdateForLocalRow() + $updateStatus.listen(followClientUpdater) subscription behavioral checks.
            const probeFnStart = updatesSrc.indexOf('export async function probeClientUpdateForLocalRow(');
            const probeFnEnd = updatesSrc.indexOf('/**\\n * Persist the source checkout', probeFnStart);
            assert.ok(probeFnStart > 0 && probeFnEnd > probeFnStart, 'R61: probeClientUpdateForLocalRow must exist in updates.ts');
            const probeFnSrc = module.stripTypeScriptTypes(updatesSrc.slice(probeFnStart, probeFnEnd)).replace('export async function ', 'async function ');
            let r61BridgeCheck = async () => null;
            let r61SaveGen = 0;
            let r61CacheCurrent = true;
            let r61InFlight = null;
            const r61MockWindow = {{ hermesDesktop: {{ updates: {{ check: (opts) => r61BridgeCheck(opts) }} }} }};
            const r61Lane = {{
              inFlight: () => r61InFlight,
              saveGeneration: () => r61SaveGen,
              isCacheCurrent: () => r61CacheCurrent
            }};
            const r61ProbeLocal = Function(
              'window', '$updateStatus', 'clientCheckLane', 'cloudOwnsUpdates', 'persistString', 'FOCUS_RECHECK_KEY',
              'pollerStarted', 'transientRetryTimer', 'checkUpdates', 'maybeNotifyDiscontinued', 'maybeNotifyUpdateAvailable', 'refreshDesktopVersion',
              `let clientStatusSeq = 0; $updateStatus.listen(() => {{ clientStatusSeq += 1; }});\\n${{probeFnSrc}}\\nreturn probeClientUpdateForLocalRow;`
            )(r61MockWindow, mockUpdateStatusAtom, r61Lane, () => false, () => {{}}, 'k', false, null, async () => null, () => {{}}, () => {{}}, async () => {{}});
            mockUpdateStatusAtom.set({{ supported: false, reason: 'checkout-unavailable', error: 'checkout-unavailable' }});
            r60Probes.set('local', {{ generation: 1, settled: Promise.resolve(), target: 'local:local' }});
            r60Publish(r56LocalRow, r56BackendBehind, 'local:local', true);
            assert.strictEqual(mockMvState.local?.behind, false, 'R59/R60: publish() must clear stale behind flag on checkout-unavailable');
            assert.strictEqual(mockMvState.local?.checked, false, 'R59/R60: publish() must mark stored row unchecked on checkout-unavailable');
            mockUpdateStatusAtom.set(null);
            r60Publish(r56LocalRow, r56BackendBehind, 'local:local', true);
            assert.strictEqual(mockMvState.local?.behind, 1, 'R60 setup: stored row initially behind');
            // Matching generation (1) updates stored row from latest state to unchecked:
            assert.strictEqual(r60Gen('local'), 1);
            r60MarkUnchecked('local', 'local:local', 1);
            assert.strictEqual(mockMvState.local?.behind, false, 'R60 P2-1: markLocalVersionUnchecked with current generation must clear behind');
            assert.strictEqual(mockMvState.local?.checked, false, 'R60 P2-1: markLocalVersionUnchecked with current generation must clear checked');
            // R61 P2: Stale generation-1 fallback resolving checkout-unavailable while generation-2 already published a healthy row MUST NOT publish to $updateStatus or fire followClientUpdater to clear gen-2's behind/checked flags!
            let resolveGen1Fallback;
            r61BridgeCheck = () => new Promise((resolve) => {{ resolveGen1Fallback = resolve; }});
            const p1Fallback = r61ProbeLocal(() => r61IsCurrent('local', 'local:local', 1));
            const r61Gen2Status = {{ supported: true, behind: 2, updateAvailable: true, currentVersion: '1.0.8', latestTag: '1.0.9', checkoutIdentity: 'cid-gen2' }};
            mockUpdateStatusAtom.set(r61Gen2Status);
            r60Probes.set('local', {{ generation: 2, settled: Promise.resolve(), target: 'local:local' }});
            r60Publish(r56LocalRow, r56BackendBehind, 'local:local', true);
            assert.strictEqual(mockMvState.local?.behind, true, 'R61 setup: gen 2 published behind=true');
            assert.strictEqual(mockMvState.local?.checked, true, 'R61 setup: gen 2 published checked=true');
            assert.strictEqual(mockMvState.local?.checkoutIdentity, 'cid-gen2', 'R61 setup: gen 2 published cid-gen2');
            resolveGen1Fallback({{ supported: false, reason: 'checkout-unavailable', error: 'checkout-unavailable' }});
            const gen1Out = await p1Fallback;
            assert.strictEqual(gen1Out.status, null, 'R63 P2: superseded gen-1 fallback must reject its stale result rather than returning it');
            assert.strictEqual(gen1Out.superseded, true, 'R62 P2: stale gen-1 fallback must report superseded=true');
            if (!gen1Out.superseded) r60MarkUnchecked('local', 'local:local', 1);
            assert.strictEqual(mockUpdateStatusAtom.get()?.checkoutIdentity, 'cid-gen2', 'R61 P2: stale gen-1 fallback must NOT overwrite $updateStatus');
            assert.strictEqual(mockMvState.local?.behind, true, 'R61 P2: stale gen-1 fallback must NOT clear gen-2 behind via followClientUpdater');
            assert.strictEqual(mockMvState.local?.checked, true, 'R61 P2: stale gen-1 fallback must NOT clear gen-2 checked via followClientUpdater');
            assert.strictEqual(mockMvState.local?.checkoutIdentity, 'cid-gen2', 'R61 P2: stale gen-1 fallback must preserve gen-2 checkoutIdentity');
            // R63 P2 stale-success across generations: gen-1 resolving behind=2 after gen-2 took over must return status=null so gen-1 cannot build a stale update plan.
            let resolveGen1StaleSuccess;
            r61BridgeCheck = () => new Promise((resolve) => {{ resolveGen1StaleSuccess = resolve; }});
            const p1StaleSuccess = r61ProbeLocal(() => r61IsCurrent('local', 'local:local', 1));
            resolveGen1StaleSuccess({{ supported: true, behind: 2, updateAvailable: true, currentVersion: '1.0.7', latestTag: '1.0.9', checkoutIdentity: 'cid-stale' }});
            const gen1StaleOut = await p1StaleSuccess;
            assert.strictEqual(gen1StaleOut.status, null, 'R63 P2: stale gen-1 success must return status=null');
            assert.strictEqual(gen1StaleOut.superseded, true, 'R63 P2: stale gen-1 success must report superseded=true');
            // R63 P2 stale-success same generation: newer $updateStatus reports checkout is CURRENT (behind=0) while older fallback resolves behind=2 -> must return the newer current status (behind=0) so updateAllPlan excludes local!
            let resolveGen2StaleSuccess;
            r61BridgeCheck = () => new Promise((resolve) => {{ resolveGen2StaleSuccess = resolve; }});
            const p2StaleSuccess = r61ProbeLocal(() => r61IsCurrent('local', 'local:local', 2));
            const r63NewerCurrent = {{ supported: true, behind: 0, updateAvailable: false, currentVersion: '1.0.8', checkoutIdentity: 'cid-same' }};
            mockUpdateStatusAtom.set(r63NewerCurrent);
            resolveGen2StaleSuccess({{ supported: true, behind: 2, updateAvailable: true, currentVersion: '1.0.7', latestTag: '1.0.9', checkoutIdentity: 'cid-same' }});
            const p2StaleOut = await p2StaleSuccess;
            assert.strictEqual(p2StaleOut.superseded, true, 'R63 P2: stale success beaten by newer current status must report superseded=true');
            assert.strictEqual(p2StaleOut.status, r63NewerCurrent, 'R63 P2: superseded same-gen success must return the newer current $updateStatus');
            const r63Plan = r56Plan([r56LocalRow], {{ local: r56Wcu(r56BackendBehind, p2StaleOut.status) }});
            assert.strictEqual(r63Plan.run.length, 0, 'R63 P2: recomputed plan from superseded probe must NOT offer a stale update');
            // R63/R64 P3 same-generation stale-success beaten by a newer in-flight check resolving current (yielding so probe actually awaits newer in-flight check!):
            let resolveGen2InFlightRace, resolveNewerInFlight;
            r61BridgeCheck = () => new Promise((resolve) => {{ resolveGen2InFlightRace = resolve; }});
            const p2IfRace = r61ProbeLocal(() => r61IsCurrent('local', 'local:local', 2));
            r61InFlight = new Promise((resolve) => {{ resolveNewerInFlight = resolve; }});
            resolveGen2InFlightRace({{ supported: true, behind: 2, updateAvailable: true, currentVersion: '1.0.7', latestTag: '1.0.9', checkoutIdentity: 'cid-same' }});
            await Promise.resolve();
            await Promise.resolve();
            const r63InFlightCurrent = {{ supported: true, behind: 0, updateAvailable: false, currentVersion: '1.0.8', checkoutIdentity: 'cid-same-2' }};
            r61InFlight = null;
            mockUpdateStatusAtom.set(r63InFlightCurrent);
            resolveNewerInFlight(r63InFlightCurrent);
            const p2IfOut = await p2IfRace;
            assert.strictEqual(p2IfOut.superseded, true, 'R63/R64 P3: fallback beaten by in-flight check must report superseded=true');
            assert.strictEqual(p2IfOut.status, r63InFlightCurrent, 'R63/R64 P3: fallback beaten by in-flight check must await and return the fresh in-flight status');
            // R64/R65/R66 P2/P3: Compile and execute the ACTUAL updateMachine() and useUpdateAllMachines() callers from machine-version.tsx with wired probeClientUpdateForLocalRow() + $updateStatus.listen(followClientUpdater)!
            const notifyNothingStart = mvUiSrc.indexOf('export function notifyNothingToUpdate(');
            const notifyNothingEnd = mvUiSrc.indexOf('/** Every update-all row', notifyNothingStart);
            const updateMachineStart = mvUiSrc.indexOf('export async function updateMachine(');
            const updateMachineEnd = mvUiSrc.indexOf('/**\\n * Update all:', updateMachineStart);
            const useUpdateAllStart = mvUiSrc.indexOf('export function useUpdateAllMachines(');
            const useUpdateAllEnd = mvUiSrc.indexOf('/** A row\\'s waiting update:', useUpdateAllStart);
            assert.ok(notifyNothingStart > 0 && updateMachineStart > 0 && useUpdateAllStart > 0 && useUpdateAllEnd > useUpdateAllStart, 'R66: machine-version.tsx must export notifyNothingToUpdate, updateMachine, and useUpdateAllMachines');
            const mvCallersSrc = module.stripTypeScriptTypes(
              mvUiSrc.slice(notifyNothingStart, notifyNothingEnd) + '\\n' +
              mvUiSrc.slice(updateMachineStart, updateMachineEnd) + '\\n' +
              mvUiSrc.slice(useUpdateAllStart, useUpdateAllEnd)
            ).replace(/export async function /g, 'async function ').replace(/export function /g, 'function ');
            const r66StartActiveCalls = [];
            const r66OverlayCalls = [];
            const r66ConfirmCalls = [];
            const r66NotifyCalls = [];
            const r66NotifyErrorCalls = [];
            const r66UpdateAllCalls = [];
            const r66RecheckCalls = [];
            let r66ConfirmAnswer = true;
            let r66RefreshOneImpl = async () => ({{ state: 'unknown' }});
            let r66RefreshAllImpl = async () => ({{}});
            const r66RemoteRow = {{ id: 'remote-1', kind: 'ssh', label: 'Studio' }};
            const r66Copy = {{
              update: 'Update',
              confirmDesc: 'desc',
              confirmTitle: (l) => `Update ${{l}}`,
              failed: 'failed',
              updateAllNothing: 'up-to-date',
              updateAllUnknown: 'could-not-check',
              updateAllConfirm: (n) => `Update ${{n}}`,
              updateAllDesc: 'all-desc',
              updateAllTitle: 'all-title',
              upToDate: 'Up to date',
              cloudManaged: 'Cloud',
              updateAvailable: 'Available',
              version: (v) => `v${{v}}`
            }};
            const r66ConnStrings = {{
              updateAll: 'Update all',
              updateAllConfirmDesc: 'confirm-all',
              updateAllConfirmTitle: 'confirm-all-title',
              updateAllFailed: 'all-failed',
              updateAllDone: 'done',
              updateSkippedCloud: 'cloud',
              updateSkippedTargetChanged: 'changed'
            }};
            const r66MockWindow = {{
              hermesDesktop: {{
                updates: {{ check: (opts) => r61BridgeCheck(opts) }},
                connections: {{
                  updateAll: async (opts) => {{
                    r66UpdateAllCalls.push(opts);
                    return {{ ok: true, results: [] }};
                  }}
                }}
              }}
            }};
            const {{ updateMachine: r66UpdateMachine, useUpdateAllMachines: r66UseUpdateAllMachines }} = Function(
              'window', 'useState', 'useRef', 'useCallback', 'useI18n', 'useMachineVersionCopy', 'usePortalShell',
              'sortConnectionsForDisplay', 'machinePlanCopy', 'machineUpdatePlanLine', 'notifyMachineUpdateResults',
              'windowMachineId', '$connection', 'openUpdateOverlayFor', 'startActiveUpdate', 'confirm', 'notify', 'notifyError',
              'recheckAfterUpdate', 'refreshMachineVersion', 'refreshMachineVersions', 'probeClientUpdateForLocalRow',
              'withClientUpdater', 'updateAllPlan', 'uncheckedMachines', 'uncheckedLocalVersion',
              'isIntentionalNonSourceClientStatus', 'isMachineVersionProbeCurrent', 'machineVersionGeneration', 'markLocalVersionUnchecked',
              'connectionTargetKey',
              `${{mvCallersSrc}}\\nreturn {{ updateMachine, useUpdateAllMachines }};`
            )(
              r66MockWindow,
              (init) => [init, () => {{}}],
              (init) => ({{ current: init }}),
              (fn) => fn,
              () => ({{ locale: 'en', t: {{ common: {{ cancel: 'Cancel' }}, settings: {{ connections: r66ConnStrings }} }} }}),
              () => r66Copy,
              () => true,
              (rows) => [...rows],
              () => r66Copy,
              () => 'plan-line',
              () => {{}},
              () => 'remote-1',
              {{ get: () => ({{ mode: 'remote' }}) }},
              (...args) => r66OverlayCalls.push(args),
              (...args) => r66StartActiveCalls.push(args),
              async (opts) => {{ r66ConfirmCalls.push(opts); return r66ConfirmAnswer; }},
              (opts) => r66NotifyCalls.push(opts),
              (...args) => r66NotifyErrorCalls.push(args),
              (rows) => r66RecheckCalls.push(rows),
              (row, opts) => r66RefreshOneImpl(row, opts),
              (opts) => r66RefreshAllImpl(opts),
              r61ProbeLocal,
              r56Wcu,
              r56Plan,
              r58Unchecked,
              r59Unch,
              (c) => c.mechanism === 'electron-updater' || c.mechanism === 'app-installer' || c.mechanism === 'microsoft-store' || c.mechanism === 'external' || c.reason === 'commit-build' || c.reason === 'browser-hosted',
              r61IsCurrent,
              r60Gen,
              r60MarkUnchecked,
              (r) => `${{r.kind}}:${{r.id}}`
            );
            const resetR66Spies = () => {{
              r66StartActiveCalls.length = 0;
              r66OverlayCalls.length = 0;
              r66ConfirmCalls.length = 0;
              r66NotifyCalls.length = 0;
              r66NotifyErrorCalls.length = 0;
              r66UpdateAllCalls.length = 0;
              r66RecheckCalls.length = 0;
            }};
            // R66 P2/P3 Case 1: Actual updateMachine() with a cached viaApp=true, behind=true row while an in-flight update-in-progress check resolves MUST NOT call startActiveUpdate(), confirm(), or updateAll(), must notify unchecked, and must leave $machineVersions untouched!
            const r64RetainedBehind = {{ supported: true, behind: 1, updateAvailable: true, currentVersion: '1.0.7', latestTag: '1.0.9', checkoutIdentity: 'cid-old-retained' }};
            mockUpdateStatusAtom.set(r64RetainedBehind);
            r60Probes.set('local', {{ generation: 2, settled: Promise.resolve(), target: 'local:local' }});
            r60Publish(r56LocalRow, r56BackendBehind, 'local:local', true);
            assert.strictEqual(mockMvState.local?.viaApp, true, 'R66 setup: cached local row is viaApp=true');
            assert.strictEqual(mockMvState.local?.checkoutIdentity, 'cid-old-retained', 'R66 setup: cached local row carries retained checkoutIdentity');
            resetR66Spies();
            let resolveRunningUip;
            r61InFlight = new Promise((resolve) => {{ resolveRunningUip = resolve; }});
            const pUpdateViaAppUip = r66UpdateMachine(r56LocalRow, mockMvState.local, r66Copy, r66ConnStrings, 'Cancel');
            r61InFlight = null;
            resolveRunningUip({{ supported: false, reason: 'update-in-progress' }});
            await pUpdateViaAppUip;
            assert.strictEqual(r66StartActiveCalls.length, 0, 'R66 P2: updateMachine() with cached viaApp=true must NOT call startActiveUpdate() when in-flight check returns update-in-progress');
            assert.strictEqual(r66ConfirmCalls.length, 0, 'R66 P2: updateMachine() must NOT prompt confirm() when in-flight check returns update-in-progress');
            assert.strictEqual(r66UpdateAllCalls.length, 0, 'R66 P2: updateMachine() must NOT call updateAll() when in-flight check returns update-in-progress');
            assert.deepStrictEqual(r66NotifyCalls, [{{ title: 'Local', message: 'could-not-check' }}], 'R66 P2: updateMachine() must notify unchecked when update-in-progress blocks cached viaApp update');
            assert.strictEqual(mockMvState.local?.behind, true, 'R66 P2: updateMachine() must leave retained $machineVersions row untouched when superseded by update-in-progress');
            // R66 P2/P3 Case 2: Actual updateMachine() with cached viaApp=true when direct bridge.check() returns update-in-progress against retained cache must ALSO block apply and preserve $machineVersions!
            resetR66Spies();
            r61BridgeCheck = async () => ({{ supported: false, reason: 'update-in-progress' }});
            await r66UpdateMachine(r56LocalRow, mockMvState.local, r66Copy, r66ConnStrings, 'Cancel');
            assert.strictEqual(r66StartActiveCalls.length, 0, 'R66 P2: updateMachine() must NOT call startActiveUpdate() when direct check returns update-in-progress');
            assert.strictEqual(r66ConfirmCalls.length, 0, 'R66 P2: updateMachine() must NOT prompt confirm() on direct update-in-progress');
            assert.deepStrictEqual(r66NotifyCalls, [{{ title: 'Local', message: 'could-not-check' }}], 'R66 P2: updateMachine() must notify unchecked on direct update-in-progress');
            assert.strictEqual(mockMvState.local?.behind, true, 'R66 P2: direct update-in-progress retaining supported cache must leave $machineVersions untouched');
            // R66 P2/P3 Case 3: Actual updateMachine() with cached viaApp=true when fresh check reports behind=0 (already current) must NOT call startActiveUpdate() and must report up to date!
            resetR66Spies();
            r61BridgeCheck = async () => ({{ supported: true, behind: 0, updateAvailable: false, currentVersion: '1.0.9', checkoutIdentity: 'cid-now-current' }});
            await r66UpdateMachine(r56LocalRow, mockMvState.local, r66Copy, r66ConnStrings, 'Cancel');
            assert.strictEqual(r66StartActiveCalls.length, 0, 'R66 P2: updateMachine() must NOT call startActiveUpdate() when fresh check shows checkout is already current');
            assert.deepStrictEqual(r66NotifyCalls, [{{ title: 'Local', message: 'up-to-date' }}], 'R66 P2: updateMachine() must notify up to date when fresh check shows behind=0');
            // R66 P2/P3 Case 4: Actual updateMachine() with cached viaApp=true when fresh check reports healthy behind=1 with cid-fresh DOES call startActiveUpdate('client', 'cid-fresh')!
            mockUpdateStatusAtom.set(r64RetainedBehind);
            r60Publish(r56LocalRow, r56BackendBehind, 'local:local', true);
            resetR66Spies();
            r61BridgeCheck = async () => ({{ supported: true, behind: 1, updateAvailable: true, currentVersion: '1.0.8', latestTag: '1.0.9', checkoutIdentity: 'cid-fresh' }});
            await r66UpdateMachine(r56LocalRow, mockMvState.local, r66Copy, r66ConnStrings, 'Cancel');
            assert.deepStrictEqual(r66StartActiveCalls, [['client', 'cid-fresh']], 'R66 control: updateMachine() must forward fresh checkoutIdentity to startActiveUpdate() after validation succeeds');
            assert.strictEqual(r66ConfirmCalls.length, 0, 'R66 control: validated viaApp updateMachine() must use startActiveUpdate(), not confirm()');
            // R66 P2/P3 Case 5: Actual useUpdateAllMachines() with populated behind=1 cache merged by refreshMachineVersions() + in-flight update-in-progress MUST NOT call confirm() or updateAll(), must notify Local unchecked, and must leave $machineVersions untouched!
            mockUpdateStatusAtom.set(r64RetainedBehind);
            r60Probes.set('local', {{ generation: 2, settled: Promise.resolve(), target: 'local:local' }});
            r60Publish(r56LocalRow, r56BackendBehind, 'local:local', true);
            resetR66Spies();
            r66RefreshAllImpl = async () => ({{
              local: r56Wcu(r56BackendBehind, mockUpdateStatusAtom.get()),
              'remote-1': {{ state: 'known', behind: 0, checked: true, cloud: false, current: '1.0.8', target: null, updatable: true }}
            }});
            let resolveBulkUip;
            r61InFlight = new Promise((resolve) => {{ resolveBulkUip = resolve; }});
            const bulkHook = r66UseUpdateAllMachines([r56LocalRow, r66RemoteRow]);
            const pBulkRun = bulkHook.run();
            await Promise.resolve();
            await Promise.resolve();
            r61InFlight = null;
            resolveBulkUip({{ supported: false, reason: 'update-in-progress' }});
            await pBulkRun;
            assert.strictEqual(r66ConfirmCalls.length, 0, 'R65/R66 P3: actual useUpdateAllMachines() must NOT call confirm() when cached behind=1 is blocked by in-flight update-in-progress');
            assert.strictEqual(r66UpdateAllCalls.length, 0, 'R65/R66 P3: actual useUpdateAllMachines() must NOT call updateAll() when cached behind=1 is blocked by in-flight update-in-progress');
            assert.deepStrictEqual(r66NotifyCalls, [{{ title: 'Local', message: 'could-not-check' }}], 'R65/R66 P3: actual useUpdateAllMachines() must notify Local unchecked rather than up to date');
            assert.strictEqual(mockMvState.local?.behind, true, 'R65/R66 P3: actual useUpdateAllMachines() must leave retained $machineVersions row untouched when superseded by update-in-progress');
            // R66 P2/P3 Case 6: Actual updateMachine() with cached viaApp=true when fresh check fails with non-raced checkout-unavailable MUST mark row unchecked and skip startActiveUpdate!
            resetR66Spies();
            r61BridgeCheck = async () => ({{ supported: false, reason: 'checkout-unavailable', error: 'checkout-unavailable' }});
            await r66UpdateMachine(r56LocalRow, mockMvState.local, r66Copy, r66ConnStrings, 'Cancel');
            assert.strictEqual(r66StartActiveCalls.length, 0, 'R66 control: failed checkout-unavailable must NOT call startActiveUpdate()');
            assert.deepStrictEqual(r66NotifyCalls, [{{ title: 'Local', message: 'could-not-check' }}], 'R66 control: failed checkout-unavailable must notify unchecked');
            assert.strictEqual(mockMvState.local?.behind, false, 'R66 control: non-raced checkout-unavailable must clear behind in $machineVersions');
            assert.strictEqual(mockMvState.local?.checked, false, 'R66 control: non-raced checkout-unavailable must mark checked=false in $machineVersions');
            // Restore clean behind=1 state before subsequent R61 control assertions.
            mockUpdateStatusAtom.set(r64RetainedBehind);
            r60Probes.set('local', {{ generation: 2, settled: Promise.resolve(), target: 'local:local' }});
            r60Publish(r56LocalRow, r56BackendBehind, 'local:local', true);
            // R61 P2 positive control: current generation-2 fallback resolving checkout-unavailable DOES publish to $updateStatus and mark gen-2 unchecked via followClientUpdater!
            r61BridgeCheck = async () => ({{ supported: false, reason: 'checkout-unavailable', error: 'checkout-unavailable' }});
            const gen2Out = await r61ProbeLocal(() => r61IsCurrent('local', 'local:local', 2));
            assert.strictEqual(gen2Out.superseded, false, 'R62 control: current gen-2 fallback must report superseded=false');
            if (!gen2Out.superseded) r60MarkUnchecked('local', 'local:local', 2);
            assert.strictEqual(mockUpdateStatusAtom.get()?.reason, 'checkout-unavailable', 'R61 control: current gen-2 fallback must publish to $updateStatus');
            assert.strictEqual(mockMvState.local?.behind, false, 'R61 control: followClientUpdater must clear behind on current gen-2 checkout-unavailable');
            assert.strictEqual(mockMvState.local?.checked, false, 'R61 control: followClientUpdater must mark checked=false on current gen-2 checkout-unavailable');
            // R61/R62 P2 same-generation concurrent status write race: if a newer $updateStatus write lands while fallback is in flight at the SAME generation, probeClientUpdateForLocalRow must report superseded=true so the caller ALSO skips markLocalVersionUnchecked()!
            let resolveGen2Race;
            r61BridgeCheck = () => new Promise((resolve) => {{ resolveGen2Race = resolve; }});
            const p2Race = r61ProbeLocal(() => r61IsCurrent('local', 'local:local', 2));
            mockUpdateStatusAtom.set({{ supported: true, behind: 1, updateAvailable: true, currentVersion: '1.0.8', latestTag: '1.0.9', checkoutIdentity: 'cid-race-winner' }});
            resolveGen2Race({{ supported: false, reason: 'checkout-unavailable', error: 'checkout-unavailable' }});
            const p2RaceOut = await p2Race;
            assert.strictEqual(p2RaceOut.superseded, true, 'R62 P2: same-generation fallback beaten by newer $updateStatus must report superseded=true');
            assert.strictEqual(p2RaceOut.status?.checkoutIdentity, 'cid-race-winner', 'R63 P2: superseded same-gen failure must return newer $updateStatus');
            if (!p2RaceOut.superseded) r60MarkUnchecked('local', 'local:local', 2);
            assert.strictEqual(mockUpdateStatusAtom.get()?.checkoutIdentity, 'cid-race-winner', 'R61/R62 P2: slower fallback must NOT overwrite a newer $updateStatus write');
            assert.strictEqual(mockMvState.local?.behind, true, 'R61/R62 P2: caller-side markLocalVersionUnchecked must NOT clear newer row when superseded=true');
            assert.strictEqual(mockMvState.local?.checked, true, 'R61/R62 P2: caller-side markLocalVersionUnchecked must keep checked=true when superseded=true');
            // R62 P2 rejection race + non-race rejection: thrown bridge.check reports superseded=true when raced (returning newer status) and superseded=false/status=null when current.
            let rejectGen2Race;
            r61BridgeCheck = () => new Promise((_, reject) => {{ rejectGen2Race = reject; }});
            const p2RejRace = r61ProbeLocal(() => r61IsCurrent('local', 'local:local', 2));
            mockUpdateStatusAtom.set({{ supported: true, behind: 1, updateAvailable: true, currentVersion: '1.0.8', latestTag: '1.0.9', checkoutIdentity: 'cid-reject-race-winner' }});
            rejectGen2Race(new Error('ipc-failed'));
            const p2RejRaceOut = await p2RejRace;
            assert.strictEqual(p2RejRaceOut.status?.checkoutIdentity, 'cid-reject-race-winner');
            assert.strictEqual(p2RejRaceOut.superseded, true, 'R62 P2: thrown fallback beaten by newer $updateStatus must report superseded=true');
            if (!p2RejRaceOut.superseded) r60MarkUnchecked('local', 'local:local', 2);
            assert.strictEqual(mockMvState.local?.behind, true, 'R62 P2: thrown superseded fallback must preserve newer row');
            r61BridgeCheck = async () => {{ throw new Error('ipc-failed'); }};
            const p2RejCleanOut = await r61ProbeLocal(() => r61IsCurrent('local', 'local:local', 2));
            assert.strictEqual(p2RejCleanOut.status, null);
            assert.strictEqual(p2RejCleanOut.superseded, false, 'R62 control: non-raced thrown fallback must report superseded=false');
            if (!p2RejCleanOut.superseded) r60MarkUnchecked('local', 'local:local', 2);
            assert.strictEqual(mockMvState.local?.behind, false, 'R62 control: non-raced thrown fallback must mark row unchecked via markLocalVersionUnchecked');
            assert.strictEqual(mockMvState.local?.checked, false, 'R62 control: non-raced thrown fallback must mark checked=false via markLocalVersionUnchecked');
            assert.ok(mvUiSrc.includes('const {{ status: checkRes, superseded }} = await probeClientUpdateForLocalRow(() =>') && mvUiSrc.includes('if (!superseded) {{') && mvUiSrc.includes('isMachineVersionProbeCurrent(') && !mvUiSrc.includes('checkUpdates({{ force: false }})'), 'R61/R62 P2: machine-version.tsx fallbacks must route through probeClientUpdateForLocalRow with isMachineVersionProbeCurrent and superseded guard');
            for (const origLocal of [r56BackendBehind, r57BackendCurrent, {{ state: 'unknown' }}]) {{
              const failedLocal = r59Unch(origLocal);
              const failedPlan = r56Plan([r56LocalRow], {{ local: failedLocal }});
              assert.strictEqual(failedPlan.run.length, 0, 'R58 P2-1: failed non-packaged client fallback must exclude local row from plan.run');
              assert.strictEqual(r58Unchecked(failedPlan).length, 1, 'R58 P2-1: failed non-packaged client fallback must report local row as unchecked rather than up to date');
            }}
            for (const keptClient of [
              {{ supported: false, mechanism: 'external', reason: 'commit-build' }},
              {{ supported: false, mechanism: 'external', reason: 'bundled-not-appinstaller' }},
              {{ supported: false, reason: 'browser-hosted' }}
            ]) {{
              assert.deepStrictEqual(r56Wcu(r56BackendBehind, keptClient), r56BackendBehind, `R59 P2-1: withClientUpdater must preserve backend answer for intentional ${{keptClient.reason}}`);
            }}
            const chAskPos = chRowSrc.indexOf('const checkoutIdentityAtAsk =');
            const chConfirmPos = chRowSrc.indexOf('await ask(');
            assert.ok(chAskPos > 0 && chConfirmPos > chAskPos && chRowSrc.includes('setUpdateChannel(next, checkoutIdentityAtAsk)'), 'R54/R55 P3: update-channel-row.tsx must capture checkoutIdentityAtAsk BEFORE await ask() and pass it to setUpdateChannel()');
            assert.ok(preloadSrc.includes("ipcRenderer.invoke('hermes:updates:channel:set', name, expectedCheckoutIdentity)"), 'R54: preload.ts must forward expectedCheckoutIdentity to channel:set');
            const uiApplyStart = updatesSrc.indexOf('export async function applyUpdates(');
            const uiApplyEnd = updatesSrc.indexOf('if (result?.manual)', uiApplyStart);
            const uiApplyBody = updatesSrc.slice(uiApplyStart, uiApplyEnd);
            assert.ok(uiApplyStart > 0 && uiApplyBody.includes('bridge.apply(applyOpts)') && uiApplyBody.includes('expectedCheckoutIdentity: targetToken'), 'R54/R55 P3: updates.ts applyUpdates() must forward expectedCheckoutIdentity via bridge.apply(applyOpts)');
            const startActStart = updatesSrc.indexOf('export function startActiveUpdate(');
            const startActEnd = updatesSrc.indexOf('export function requestActiveUpdate(', startActStart);
            const startActBody = updatesSrc.slice(startActStart, startActEnd);
            const capInitPos = startActBody.indexOf('const initialClientCheckoutIdentity = $updateStatus.get()?.checkoutIdentity');
            const preflightPos = startActBody.indexOf('startWithBackendPreflight(');
            assert.ok(capInitPos > 0 && preflightPos > capInitPos && startActBody.includes('checkoutIdentity: initialClientCheckoutIdentity'), 'R56/R57 P2-1: startActiveUpdate must capture displayed checkoutIdentity independently of cache eligibility BEFORE backend preflight');
            const swbpStart = updatesSrc.indexOf('async function startWithBackendPreflight(');
            const swbpBody = updatesSrc.slice(swbpStart, startActStart);
            assert.ok(swbpBody.includes('const clientSnapshot = pendingEverythingClientSnapshot') && swbpBody.includes('initialClientCheckoutIdentity: clientSnapshot.checkoutIdentity') && swbpBody.includes('initialClientSaveGen: clientSnapshot.saveGen'), 'R56/R57 P2-1: startWithBackendPreflight must forward preserved checkoutIdentity and snapshot to applyEverythingUpdate');
            const applyBeStart = updatesSrc.indexOf('export function applyBackendUpdate(');
            const applyBeEnd = updatesSrc.indexOf('export async function cancelBackendUpdate(', applyBeStart);
            const applyBeBody = updatesSrc.slice(applyBeStart, applyBeEnd);
            assert.ok(applyBeBody.includes('const clientSnapshot = runEverythingAfter ? pendingEverythingClientSnapshot : null') && applyBeBody.includes('initialClientCheckoutIdentity: clientSnapshot.checkoutIdentity') && applyBeBody.includes('initialClientSaveGen: clientSnapshot.saveGen'), 'R56/R57 P2-1: deferred applyBackendUpdate continuation must forward preserved checkoutIdentity and snapshot to applyEverythingUpdate');
            const runEvStart = updatesSrc.indexOf('async function runEverythingUpdate(');
            const runEvEnd = updatesSrc.indexOf('function ingestProgress(', runEvStart);
            const runEvBody = updatesSrc.slice(runEvStart, runEvEnd);
            assert.ok(runEvBody.includes("'initialClientStatus' in options") && runEvBody.includes("'initialClientCheckoutIdentity' in options") && runEvBody.includes('options?.initialClientSaveGen !== undefined'), 'R56/R57: runEverythingUpdate must preserve initialClientCheckoutIdentity/status/saveGen');
            const nudgeStart = updatesSrc.indexOf('async function maybeNudgeClientAfterBackendUpdate(');
            const nudgeEnd = updatesSrc.indexOf('export interface UpdateEverythingState', nudgeStart);
            const nudgeBody = updatesSrc.slice(nudgeStart, nudgeEnd);
            const nudgeCapPos = nudgeBody.indexOf('const expectedCheckoutIdentity = status.checkoutIdentity');
            const nudgeNotifyPos = nudgeBody.indexOf('notify({{');
            assert.ok(nudgeBody.includes('const status = fresh ?? $updateStatus.get()') && nudgeCapPos > 0 && nudgeNotifyPos > nudgeCapPos && nudgeBody.includes('applyUpdates(expectedCheckoutIdentity !== undefined ? {{ expectedCheckoutIdentity }} : {{}})'), 'R55/R57 P3: maybeNudgeClientAfterBackendUpdate must use simplified status selection and capture status.checkoutIdentity before notify()');
            assert.ok(updatesSrc.includes('setChannel(channel, targetToken)'), 'R54: setUpdateChannel must pass targetToken to setChannel');
            // Behavioral check of patched resolveEverythingClientStatus() directly compiled from updates.ts:
            const resEvStart = updatesSrc.indexOf('async function resolveEverythingClientStatus(');
            const resEvEnd = updatesSrc.indexOf('const snapshotClientCache =', resEvStart);
            const resEvSrc = module.stripTypeScriptTypes(updatesSrc.slice(resEvStart, resEvEnd));
            assert.ok(resEvSrc.includes("fresh.reason === 'checkout-unavailable'") && resEvSrc.includes("fresh.reason === 'unresolved-override'"), 'R50/R56 P3: resolveEverythingClientStatus itself must guard checkout-unavailable and unresolved-override');
            const runResolveEv = Function('checkUpdates', 'clientCheckLane', `${{resEvSrc}}\\nreturn resolveEverythingClientStatus;`);
            const laneOk = {{ isCacheCurrent: () => true, saveGeneration: () => 1 }};
            const lanePendingSave = {{ isCacheCurrent: () => false, saveGeneration: () => 2 }};
            const resPendingSaveMismatch = await runResolveEv(
              async () => ({{ supported: true, behind: 1, updateAvailable: true, checkoutIdentity: 'tok-B' }}),
              lanePendingSave
            )(null, 1, 'tok-A');
            assert.strictEqual(resPendingSaveMismatch, null, 'R57 P2-1: resolveEverythingClientStatus must refuse checkout B even when cachedClientStatus was null due to a pending channel save');
            const resPendingSaveSame = await runResolveEv(
              async () => ({{ supported: true, behind: 1, updateAvailable: true, checkoutIdentity: 'tok-A' }}),
              lanePendingSave
            )(null, 1, 'tok-A');
            assert.strictEqual(resPendingSaveSame?.checkoutIdentity, 'tok-A', 'R57 P2-1: resolveEverythingClientStatus must allow fresh checkout A after pending channel save completes');
            const resPendingSaveErr = await runResolveEv(
              async () => ({{ supported: true, channelSelectable: true, error: 'release-unavailable', checkoutIdentity: 'tok-A' }}),
              lanePendingSave
            )(null, 1, 'tok-A');
            assert.strictEqual(resPendingSaveErr, null, 'R57 P2-1: resolveEverythingClientStatus must not reuse null/stale cache when saveGeneration changed');
            const laneChangedSaveGen = {{ isCacheCurrent: () => true, saveGeneration: () => 2 }};
            const resChangedSaveGen = await runResolveEv(
              async () => ({{ supported: true, channelSelectable: true, error: 'release-unavailable', checkoutIdentity: 'tok-A' }}),
              laneChangedSaveGen
            )({{ supported: true, behind: 1, updateAvailable: true, checkoutIdentity: 'tok-A' }}, 1, 'tok-A');
            assert.strictEqual(resChangedSaveGen, null, 'R58 P3: resolveEverythingClientStatus must refuse non-null checkout-A cache when isCacheCurrent() is true but saveGeneration changed');
            const resUnavail = await runResolveEv(
              async () => ({{ supported: false, reason: 'checkout-unavailable', error: 'checkout-unavailable' }}),
              laneOk
            )({{ supported: true, behind: 1, updateAvailable: true, checkoutIdentity: 'tok-A' }}, 1);
            assert.strictEqual(resUnavail?.reason, 'checkout-unavailable', 'R56 P3: resolveEverythingClientStatus must return checkout-unavailable directly without falling back to stale cache');
            assert.ok(!resUnavail?.updateAvailable && !resUnavail?.behind, 'R56 P3: checkout-unavailable must not appear updatable');
            const resUnres = await runResolveEv(
              async () => ({{ supported: false, reason: 'unresolved-override', error: 'unresolved-override' }}),
              laneOk
            )({{ supported: true, behind: 1, updateAvailable: true, checkoutIdentity: 'tok-A' }}, 1);
            assert.strictEqual(resUnres?.reason, 'unresolved-override', 'R56 P3: resolveEverythingClientStatus must return unresolved-override directly without falling back to stale cache');
            assert.ok(!resUnres?.updateAvailable && !resUnres?.behind, 'R56 P3: unresolved-override must not appear updatable');
            const resMismatchErr = await runResolveEv(
              async () => ({{ supported: true, channelSelectable: true, error: 'release-unavailable', checkoutIdentity: 'tok-B' }}),
              laneOk
            )({{ supported: true, behind: 1, updateAvailable: true, checkoutIdentity: 'tok-A' }}, 1);
            assert.strictEqual(resMismatchErr, null, 'R54/R55 P2-2: resolveEverythingClientStatus must NEVER reuse checkout A cache when fresh check reports checkout B error');
            const resMismatchOk = await runResolveEv(
              async () => ({{ supported: true, behind: 1, updateAvailable: true, checkoutIdentity: 'tok-B' }}),
              laneOk
            )({{ supported: true, behind: 1, updateAvailable: true, checkoutIdentity: 'tok-A' }}, 1);
            assert.strictEqual(resMismatchOk, null, 'R55/R56: resolveEverythingClientStatus must refuse checkout B when preflight snapshot was checkout A');
            const resSameErr = await runResolveEv(
              async () => ({{ supported: true, channelSelectable: true, error: 'release-unavailable', checkoutIdentity: 'tok-A' }}),
              laneOk
            )({{ supported: true, behind: 1, updateAvailable: true, checkoutIdentity: 'tok-A' }}, 1);
            assert.strictEqual(resSameErr?.checkoutIdentity, 'tok-A', 'R54/R55: resolveEverythingClientStatus may reuse checkout A cache when fresh error matches checkout A');
            assert.ok(csSrc.includes('probe.assertTargetActive?.()') && mainSrc.includes('assertTargetActive,'), 'R49 P2-3: readSourceUpdate must revalidate active target via assertTargetActive immediately before mutating spawn');
            // Behavioral R51 check: physical checkout disappearance during checkoutStrategy.check() returns error='checkout-unavailable' (not 'update-already-running').
            const r51Gone = path.join(r48Tmp, 'gone');
            fs.mkdirSync(path.join(r51Gone, 'hermes_cli'), {{ recursive: true }});
            fs.writeFileSync(path.join(r51Gone, 'hermes_cli', 'main.py'), '# gone\\n');
            const r51IdGone = r48IdMod.captureCheckoutDirIdentity(r51Gone);
            assert.ok(r51IdGone, 'R51: fixture checkout identity');
            const r51GoneStrat = r48Mod.createCheckoutStrategy({{
              resolveUpdateRoot: () => r51Gone,
              pinnedCheckoutIdentity: r51IdGone,
              readSourceUpdate: async () => {{
                fs.rmSync(r51Gone, {{ recursive: true, force: true }});
                return {{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: r51Gone }};
              }},
              hermesHome: path.join(r48Tmp, 'home'),
              isWindows: false,
              isMac: false,
              defaultUpdateBranch: 'main',
              updateHandoffDwellMs: 50,
              resolveUpdaterBinary: () => null,
              remoteGatewayActive: () => false,
              rememberLog: () => {{}},
              emitUpdateProgress: () => {{}},
              startHermes: async () => {{}},
              stopBackendsForUpdate: async () => {{}},
              repairMacUpdaterHelper: () => {{}},
              preflightStateDb: async () => {{}},
              runningAppBundle: () => null,
              markQuittingForHandoff: () => {{}},
              quit: () => {{}}
            }});
            const r51GoneChk = await r51GoneStrat.check({{ force: true }});
            assert.strictEqual(r51GoneChk.reason, 'checkout-unavailable', 'R51 P3-1: disappeared checkout must report reason checkout-unavailable');
            assert.strictEqual(r51GoneChk.error, 'checkout-unavailable', 'R51 P3-1: disappeared checkout must report error checkout-unavailable');
            fs.rmSync(r48Tmp, {{ recursive: true, force: true }});
            assert.ok(mainSrc.includes('await launcherInstallRoot(hermesCommand, HERMES_HOME, initialGate, {{'), 'R11 P2-5 / R16 P2-3: HERMES_DESKTOP_HERMES override must pass static-root-aware initialGate and root options to launcherInstallRoot');
            assert.ok(mainSrc.includes('isGateClosed: root => updateGateForRoot(root, isUpdateGateClosed)()'), 'R11 P2-6 / R13 P2-4: registerLocalGatewayService must pass root-aware strict gate');
            assert.ok(mainSrc.includes('if (startupBypassesPrimaryLocalWait(defaultRoute)) {{\\n    void reconcileDeferredLocalUpdate()'), 'R11 P2-7 / R12 P2-6: saved bypassing defaultRoute must reconcile before network bootstrap');
            assert.ok(mainSrc.includes('if (attemptedRemote) {{\\n              // Start idempotent local-update reconciliation'), 'R11 P2-7: SSH/remote primary must reconcile before resolveRemoteBackend');
            assert.ok(mainSrc.includes('predictDeferredWrapperTargetAsync(') && mainSrc.includes('ACTIVE_HERMES_ROOT,'), 'R11/R17/R19 P3-3/P3-4/P3-5/P2-13: async native selection prediction must inspect ACTIVE_HERMES_ROOT');
            assert.ok(!mainSrc.includes('newestNativeBundleBinary(updateRoot)'), 'R11 P3-4: must not predict wrapper native selection from resolveUpdateRoot()');
            assert.ok(mainSrc.includes('await resolveInstallationLauncherIdentityAsync(') && mainSrc.includes('preflightGateForRoot'), 'R11/R19 P2-4/P2-5/P3-6: preflightStateDb must use guarded root-aware async launcher identity resolution');
            assert.ok(mainSrc.includes('if (await isProbeUpdateGateClosed(rootPreflightGate)) {{\\n        throw new UpdateInProgressProbeError(root)\\n      }}') && mainSrc.slice(mainSrc.indexOf('if (await isProbeUpdateGateClosed(rootPreflightGate))'), mainSrc.indexOf('await preflightStateDb({{')).includes('assertPreflightIdentityUnchanged()') && mainSrc.slice(mainSrc.indexOf('if (await isProbeUpdateGateClosed(rootPreflightGate))'), mainSrc.indexOf('await preflightStateDb({{')).includes('launcherStatFingerprint(launcher, preflightLauncherCwd, preflightEnvPath) !== launcherFp'), 'R11/R19/R20/R22/R25/R38: must recheck root-aware in-flight updater gate, pinned checkout+launcher identity, AND final launcher fingerprint with preflightLauncherCwd and preflightEnvPath immediately before backup_sqlite');
            const checkoutSrc = fs.readFileSync(path.join(path.dirname({str(wslg_js)!r}), 'updater/checkout.ts'), 'utf8');
            assert.ok(checkoutSrc.includes('await resolveInstallationLauncherIdentityAsync('), 'R11 P2-3/P3-6: checkout.ts must use async guarded launcher discovery');
            assert.ok(!checkoutSrc.includes('resolveInstallationLauncher('), 'R11 P3-6: checkout.ts must not call sync resolveInstallationLauncher');

            // P2-1 / P2-2: explicit probeGate overrides global closed passive gate.
            const r10Tmp = fs.mkdtempSync(path.join(path.dirname({str(huge_cli)!r}), 'r10-test-'));
            try {{
              const {{ execBoundedProcess }} = await import(bp_js);
              const {{ resolveInstallationLauncherIdentityAsync }} = await import({str(up_ts)!r});
              const {{ liveMarkerProbe }} = await import({str((el_tree / 'apps/desktop/electron/update-marker-gate.ts').resolve())!r});
              const {{ consumeInheritedParkedRun, handoffIdentityEnv, parkedRunReport }} = await import({str((el_tree / 'apps/desktop/electron/update-handoff-report.ts').resolve())!r});
              const {{ readDesktopLaunchConfig }} = await import({str((el_tree / 'apps/desktop/electron/renderer-heap-flags.ts').resolve())!r});
              const okRt = path.join(r10Tmp, 'ok-rt');
              fs.mkdirSync(path.join(okRt, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(okRt, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(okRt, 'hermes_cli/main.py'), '# ok\\n');
              const okCli = path.join(okRt, '.hermes/bin/hermes');
              fs.writeFileSync(okCli, `#!/bin/sh\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{okRt}}"\\n`);
              fs.chmodSync(okCli, 0o755);
              setProbeUpdateGate(async () => true);
              try {{
                await assert.rejects(
                  () => resolveSourceInstallationBackend(okRt, ['--version'], {{ hermesHome: {str(iso_home)!r} }}),
                  err => err instanceof UpdateInProgressProbeError
                );
                const allowed = await resolveSourceInstallationBackend(okRt, ['--version'], {{
                  hermesHome: {str(iso_home)!r},
                  probeGate: async () => false
                }});
                assert.ok(allowed && allowed.command === okCli, 'R10 P2-1/P2-2: explicit open probeGate must allow startup/updater resolution');
              }} finally {{
                setProbeUpdateGate(null);
              }}

              // P2-3: shared liveMarkerProbe must re-probe markerless checkouts after `absent`.
              let lockState = 'absent';
              let helperCalls = 0;
              const sharedProbe = liveMarkerProbe({{
                hermesHome: path.join(r10Tmp, 'no-marker-home'),
                checkoutLockMayBeHeld: () => true,
                reclaim: async () => {{
                  helperCalls += 1;
                  return lockState === 'held' ? {{ kind: 'held', pid: 12345 }} : {{ kind: 'absent' }};
                }}
              }});
              assert.equal(await sharedProbe(), false, 'R10 P2-3: initial unlocked check must be open');
              lockState = 'held';
              assert.equal(await sharedProbe(), true, 'R10 P2-3: subsequent check after markerless lock acquisition must close');
              assert.equal(helperCalls, 2, 'R10 P2-3: helper must run again after absent');

              // P2-4B: historical discovery stops between candidates once gate closes.
              const histRt = path.join(r10Tmp, 'hist-rt');
              const histHome = path.join(r10Tmp, 'hist-home');
              fs.mkdirSync(path.join(histRt, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(histRt, 'hermes_cli/_launchers.py'), '# marker\\n');
              fs.mkdirSync(path.join(histHome, 'bin'), {{ recursive: true }});
              const hGateFile = path.join(r10Tmp, 'h-gate');
              const h2Hit = path.join(r10Tmp, 'h2-hit');
              const origHome = process.env.HOME;
              const fakeHome = path.join(r10Tmp, 'fake-home');
              fs.mkdirSync(path.join(fakeHome, '.local/bin'), {{ recursive: true }});
              const h1 = path.join(fakeHome, '.local/bin/hermes');
              const h2 = path.join(histHome, 'bin/hermes');
              fs.writeFileSync(h1, '#!/bin/sh\\ntouch ' + JSON.stringify(hGateFile) + '\\necho "Install directory: /nonexistent"\\n');
              fs.chmodSync(h1, 0o755);
              fs.writeFileSync(h2, '#!/bin/sh\\ntouch ' + JSON.stringify(h2Hit) + '\\necho "Install directory: " ' + JSON.stringify(histRt) + '\\n');
              fs.chmodSync(h2, 0o755);
              process.env.HOME = fakeHome;
              try {{
                await assert.rejects(
                  () => resolveInstallationLauncherIdentityAsync(histRt, false, histHome, async () => fs.existsSync(hGateFile)),
                  err => err instanceof UpdateInProgressProbeError
                );
                assert.equal(fs.existsSync(h2Hit), false, 'R10 P2-4B: second historical candidate must not run after gate closes');
              }} finally {{
                process.env.HOME = origHome;
              }}

              // P3-4: carried run identity rejects stale result from an earlier run.
              const carriedEnv = handoffIdentityEnv({{ runId: 'run-B', startedAt: 2000 }});
              const restored = consumeInheritedParkedRun(carriedEnv);
              assert.deepEqual(restored, {{ runId: 'run-B', startedAt: 2000 }});
              assert.equal(carriedEnv.HERMES_DESKTOP_DEFERRED_HANDOFF_RUN_ID, undefined);
              const resHome = path.join(r10Tmp, 'res-home');
              fs.mkdirSync(resHome, {{ recursive: true }});
              fs.writeFileSync(path.join(resHome, '.hermes-update-result.json'), JSON.stringify({{
                ok: false, exit_code: 1, message: 'old run A', branch: 'main', run_id: 'run-A',
                started_at: 1000, finished_at: Math.floor(Date.now() / 1000)
              }}));
              let shownDialogs = 0;
              const rep = parkedRunReport(restored);
              rep.report({{
                hermesHome: resHome,
                log: () => {{}},
                dialog: {{ showMessageBox: async () => {{ shownDialogs += 1; return {{ response: 0, checkboxChecked: false }}; }} }},
                shell: {{ showItemInFolder: () => {{}} }},
                openUpdates: () => {{}}
              }});
              assert.equal(shownDialogs, 0, 'R10 P3-4: inherited run-B identity must discard older run-A result');

              // P3-5: empty list item and YAML-escaped NUL must not slide following tokens into Ozone flags.
              const cfgEmpty = readDesktopLaunchConfig('desktop:\\n  electron_flags: ["--ozone-platform", "", "doc.txt"]\\n');
              assert.deepEqual(cfgEmpty.electronFlags, ['doc.txt'], 'R10 P3-5: empty item must consume --ozone-platform without capturing doc.txt');
              const cfgEscNul = readDesktopLaunchConfig('desktop:\\n  electron_flags: ["--ozone-platform", "x11\\\\u0000bad", "--foo"]\\n');
              assert.deepEqual(cfgEscNul.electronFlags, ['--foo'], 'R10 P3-5: YAML-escaped NUL Ozone value must be dropped');

              // P3-6: self-SIGTERM child with descendant inheriting stdout settles quickly and reaps group (both async and sync).
              const asyncDescPid = path.join(r10Tmp, 'async-sigterm.pid');
              const asyncSigCli = path.join(r10Tmp, 'async-sigterm.sh');
              fs.writeFileSync(
                asyncSigCli,
                '#!/bin/sh\\n' +
                '/usr/bin/python -I -c "import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open(sys.argv[1], chr(119)).write(str(os.getpid())); time.sleep(10)" ' + JSON.stringify(asyncDescPid) + ' &\\n' +
                'sleep 0.05\\n' +
                'kill -TERM $$\\n'
              );
              fs.chmodSync(asyncSigCli, 0o755);
              const tsStart = Date.now();
              await assert.rejects(() => execBoundedProcess(asyncSigCli, [], {{ timeout: 5000, captureStdout: true }}));
              assert.ok(Date.now() - tsStart < 2000, 'R10 P3-6: async self-SIGTERM with stdout-holding descendant must not wait for timeout');
              const aPid = Number(fs.readFileSync(asyncDescPid, 'utf8').trim());
              let aDead = false;
              for (let k = 0; k < 40; k++) {{
                if (!nodePidAlive(aPid)) {{ aDead = true; break; }}
                await new Promise(r => setTimeout(r, 25));
              }}
              assert.equal(aDead, true, 'R10 P3-6: async self-SIGTERM leaked descendant ' + aPid);
              const syncDescPid = path.join(r10Tmp, 'sync-sigterm.pid');
              const syncSigCli = path.join(r10Tmp, 'sync-sigterm.sh');
              fs.writeFileSync(
                syncSigCli,
                '#!/bin/sh\\n' +
                '/usr/bin/python -I -c "import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open(sys.argv[1], chr(119)).write(str(os.getpid())); time.sleep(10)" ' + JSON.stringify(syncDescPid) + ' >/dev/null 2>&1 &\\n' +
                'sleep 0.05\\n' +
                'kill -TERM $$\\n'
              );
              fs.chmodSync(syncSigCli, 0o755);
              assert.equal(launcherInstallDirectory(syncSigCli), null);
              const sPid = Number(fs.readFileSync(syncDescPid, 'utf8').trim());
              let sDead = false;
              for (let k = 0; k < 40; k++) {{
                if (!nodePidAlive(sPid)) {{ sDead = true; break; }}
                await new Promise(r => setTimeout(r, 25));
              }}
              assert.equal(sDead, true, 'R10 P3-6: sync self-SIGTERM leaked descendant ' + sPid);

              // Round 11 behavioral regressions (P2-1..P2-8, P3-1..P3-5):
              const {{ allowStartOverHold, resetHoldStateForTests }} = await import({str((el_tree / 'apps/desktop/electron/update-marker-gate.ts').resolve())!r});
              const {{ readPreUpdateBackupEnabled }} = await import({str((el_tree / 'apps/desktop/electron/pre-update-backup-config.ts').resolve())!r});
              const {{ gatewayServiceRunner }} = await import({str((el_tree / 'apps/desktop/electron/gateway-service.ts').resolve())!r});
              const {{ readSourceUpdate }} = await import({str((el_tree / 'apps/desktop/electron/updater/checkout-source.ts').resolve())!r});

              // R11 P2-1: markerless probe accepts helper `live <pid>` verdict and refreshes marker identity.
              resetHoldStateForTests();
              const r11LiveHome = path.join(r10Tmp, 'r11-live-home');
              fs.mkdirSync(r11LiveHome, {{ recursive: true }});
              const seenMarkers = [];
              const liveRaceProbe = liveMarkerProbe({{
                hermesHome: r11LiveHome,
                checkoutLockMayBeHeld: () => true,
                createTime: async () => 100,
                onLiveMarker: m => seenMarkers.push(m),
                reclaim: async () => {{
                  fs.writeFileSync(path.join(r11LiveHome, '.hermes-update-in-progress'), `${{process.ppid}}\\n${{Math.floor(Date.now() / 1000)}}\\nct:100\\nrun:r11-live-run\\n`);
                  return {{ kind: 'live', pid: process.ppid }};
                }}
              }});
              assert.equal(await liveRaceProbe(), true, 'R11 P2-1: markerless reclaim live verdict must keep gate shut');
              assert.equal(seenMarkers.at(-1)?.runId, 'r11-live-run', 'R11 P2-1: must refresh run identity from newly published marker');

              // R11 P2-8: markerless Start-anyway override expires on observed clearance and does not survive a second hold.
              resetHoldStateForTests();
              const r11HoldHome = path.join(r10Tmp, 'r11-hold-home');
              fs.mkdirSync(r11HoldHome, {{ recursive: true }});
              let r11Lock = 'held';
              let r11HoldId = null;
              let fakeNow = 1_000_000;
              const r11StartupProbe = liveMarkerProbe({{
                hermesHome: r11HoldHome,
                checkoutLockMayBeHeld: () => true,
                ignoreOverrides: false,
                now: () => fakeNow,
                onHeld: st => {{ r11HoldId = st.holdId; }},
                reclaim: async () => (r11Lock === 'held' ? {{ kind: 'held', pid: 4242 }} : {{ kind: 'absent' }})
              }});
              assert.equal(await r11StartupProbe(), true, 'R11 P2-8: first markerless hold must close gate');
              assert.ok(r11HoldId, 'R11 P2-8: expected holdId for markerless hold');
              allowStartOverHold(r11HoldId);
              assert.equal(await r11StartupProbe(), false, 'R11 P2-8: Start anyway opens gate for active markerless hold');
              r11Lock = 'absent';
              fakeNow += 10_000;
              assert.equal(await r11StartupProbe(), false, 'R11 P2-8: cleared lock opens gate and expires override');
              r11Lock = 'held';
              fakeNow += 10_000;
              assert.equal(await r11StartupProbe(), true, 'R11 P2-8: second unrelated markerless hold must close gate again');

              // R11 P3-1: overlapping long-lived probes get distinct per-invocation createTime memos.
              let factoryCalls = 0;
              const seenIds = [];
              const r11CtHome = path.join(r10Tmp, 'r11-ct-home');
              fs.mkdirSync(r11CtHome, {{ recursive: true }});
              fs.writeFileSync(path.join(r11CtHome, '.hermes-update-in-progress'), `${{process.pid}}\\n${{Math.floor(Date.now() / 1000)}}\\nct:100\\n`);
              let releaseFirst;
              const firstHeld = new Promise(r => {{ releaseFirst = r; }});
              const concProbe = liveMarkerProbe({{
                hermesHome: r11CtHome,
                reclaim: null,
                createTimeFactory: () => {{
                  const id = ++factoryCalls;
                  return async () => {{
                    seenIds.push(id);
                    if (id === 1) await firstHeld;
                    return 100;
                  }};
                }}
              }});
              const p1 = concProbe();
              const p2 = concProbe();
              releaseFirst();
              await Promise.all([p1, p2]);
              assert.deepEqual(seenIds.sort(), [1, 2], 'R11 P3-1: concurrent probes must not share activeCreateTime');

              // R11 P3-2: markerless poll does not erase previously observed parked run identity.
              const repKeep = parkedRunReport();
              repKeep.park({{ runId: 'run-B', startedAt: 2000 }});
              repKeep.park({{ runId: null, startedAt: null }});
              assert.deepEqual(repKeep.current(), {{ runId: 'run-B', startedAt: 2000 }}, 'R11 P3-2: markerless poll must preserve parked run B');

              // R11 P2-2: resolveLocalRuntimeVersion stops when gate closes during historical discovery and never caches interrupted result.
              const r11VerRt = path.join(r10Tmp, 'r11-ver-rt');
              const r11VerHome = path.join(r10Tmp, 'r11-ver-home');
              const r11VerFakeHome = path.join(r10Tmp, 'r11-ver-fakehome');
              fs.mkdirSync(path.join(r11VerRt, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(r11VerRt, 'hermes_cli/_launchers.py'), '# marker\\n');
              fs.mkdirSync(path.join(r11VerHome, 'bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r11VerFakeHome, '.local/bin'), {{ recursive: true }});
              const r11VGate = path.join(r10Tmp, 'r11-vgate');
              const r11V2Hit = path.join(r10Tmp, 'r11-v2hit');
              fs.writeFileSync(path.join(r11VerFakeHome, '.local/bin/hermes'), '#!/bin/sh\\nif [ ! -f ' + JSON.stringify(r11VGate) + ' ]; then touch ' + JSON.stringify(r11VGate) + '; fi\\necho "Install directory: /wrong"\\n');
              fs.chmodSync(path.join(r11VerFakeHome, '.local/bin/hermes'), 0o755);
              fs.writeFileSync(path.join(r11VerHome, 'bin/hermes'), '#!/bin/sh\\ntouch ' + JSON.stringify(r11V2Hit) + '\\necho "Hermes Agent 1.0.8"\\necho "Install directory: " ' + JSON.stringify(r11VerRt) + '\\n');
              fs.chmodSync(path.join(r11VerHome, 'bin/hermes'), 0o755);
              const savedHome2 = process.env.HOME;
              process.env.HOME = r11VerFakeHome;
              try {{
                let allowGate = true;
                const interruptedVer = await resolveLocalRuntimeVersion(r11VerRt, r11VerHome, {{
                  probeGate: async () => allowGate && fs.existsSync(r11VGate)
                }});
                assert.equal(interruptedVer, '', 'R11 P2-2: interrupted version probe must return empty');
                assert.equal(fs.existsSync(r11V2Hit), false, 'R11 P2-2: must not probe second historical candidate once gate closes');
                allowGate = false;
                const recoveredVer = await resolveLocalRuntimeVersion(r11VerRt, r11VerHome, {{
                  probeGate: async () => false
                }});
                assert.equal(recoveredVer, '1.0.8', 'R11 P2-2: interrupted probe must not poison cache');
              }} finally {{
                process.env.HOME = savedHome2;
              }}

              // R11 P2-3: readSourceUpdate aborts before running source_check when gate closes during historical discovery.
              const r11SrcRt = path.join(r10Tmp, 'r11-src-rt');
              const r11SrcHome = path.join(r10Tmp, 'r11-src-home');
              const r11SrcFakeHome = path.join(r10Tmp, 'r11-src-fakehome');
              fs.mkdirSync(path.join(r11SrcRt, 'pm'), {{ recursive: true }});
              fs.mkdirSync(path.join(r11SrcRt, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(r11SrcRt, 'hermes_cli/_launchers.py'), '# marker\\n');
              fs.mkdirSync(path.join(r11SrcFakeHome, '.local/bin'), {{ recursive: true }});
              const r11SGate = path.join(r10Tmp, 'r11-sgate');
              const r11SMutated = path.join(r10Tmp, 'r11-smutated');
              fs.writeFileSync(path.join(r11SrcFakeHome, '.local/bin/hermes'), '#!/bin/sh\\nif [ "$1" = "--version" ]; then touch ' + JSON.stringify(r11SGate) + '; echo "Install directory: " ' + JSON.stringify(r11SrcRt) + '; exit 0; fi\\ntouch ' + JSON.stringify(r11SMutated) + '\\necho "{{}}"\\n');
              fs.chmodSync(path.join(r11SrcFakeHome, '.local/bin/hermes'), 0o755);
              const savedHome3 = process.env.HOME;
              process.env.HOME = r11SrcFakeHome;
              try {{
                await assert.rejects(
                  () => readSourceUpdate({{
                    python: null, git: null, updateRoot: r11SrcRt, hermesHome: r11SrcHome,
                    setChannel: 'stable', probeGate: async () => fs.existsSync(r11SGate)
                  }}),
                  err => err instanceof UpdateInProgressProbeError
                );
                assert.equal(fs.existsSync(r11SMutated), false, 'R11 P2-3: source_check --set-channel must not run once gate closes');
              }} finally {{
                process.env.HOME = savedHome3;
              }}

              // R11 P2-4: readPreUpdateBackupEnabled propagates UpdateInProgressProbeError instead of returning true.
              await assert.rejects(
                () => readPreUpdateBackupEnabled(Promise.reject(new UpdateInProgressProbeError()), r10Tmp),
                err => err instanceof UpdateInProgressProbeError
              );
              let backupRunCount = 0;
              await assert.rejects(
                () => readPreUpdateBackupEnabled(
                  Promise.resolve({{ command: '/bin/true', args: [] }}),
                  r10Tmp,
                  async () => {{ backupRunCount += 1; return {{ stdout: 'false', stderr: '' }}; }},
                  async () => true
                ),
                err => err instanceof UpdateInProgressProbeError
              );
              assert.equal(backupRunCount, 0, 'R11 P2-4: config get must not run when gate closes before spawn');

              // R11 P2-5: launcherInstallRoot respects probeGate before spawning and does not cache interrupted result.
              const r11OvCli = path.join(r10Tmp, 'r11-override-hermes');
              const r11OvHit = path.join(r10Tmp, 'r11-ov-hit');
              fs.writeFileSync(r11OvCli, '#!/bin/sh\\ntouch ' + JSON.stringify(r11OvHit) + '\\necho "Install directory: " ' + JSON.stringify(r10Tmp) + '\\n');
              fs.chmodSync(r11OvCli, 0o755);
              await assert.rejects(
                () => launcherInstallRoot(r11OvCli, r10Tmp, async () => true),
                err => err instanceof UpdateInProgressProbeError
              );
              assert.equal(fs.existsSync(r11OvHit), false, 'R11 P2-5: launcherInstallRoot must not spawn while gate closed');
              const ovRoot = await launcherInstallRoot(r11OvCli, r10Tmp, async () => false);
              assert.equal(ovRoot, r10Tmp, 'R11 P2-5: launcherInstallRoot must recover once gate opens');

              // R11 P2-6: gatewayServiceRunner rejects when strict isGateClosed is true (before resolveBackend and before spawn).
              let gwResolved = 0;
              const gwRunClosed = gatewayServiceRunner({{
                resolveBackend: async () => {{ gwResolved += 1; return {{ command: '/bin/true', args: [] }}; }},
                cwd: () => r10Tmp, home: r10Tmp, parentEnv: () => ({{}}),
                isGateClosed: async () => true
              }});
              await assert.rejects(() => gwRunClosed(['service-status'], {{ label: 'test', timeoutMs: 1000 }}), /update is in progress/i);
              assert.equal(gwResolved, 0, 'R11 P2-6: gatewayServiceRunner must not resolve backend when strict gate closed');
              let gwGate = false;
              const gwRunMidClose = gatewayServiceRunner({{
                resolveBackend: async () => {{ gwGate = true; return {{ command: '/bin/false', args: [] }}; }},
                cwd: () => r10Tmp, home: r10Tmp, parentEnv: () => ({{}}),
                isGateClosed: async () => gwGate
              }});
              await assert.rejects(() => gwRunMidClose(['service-status'], {{ label: 'test', timeoutMs: 1000 }}), /update is in progress/i);

              // R11 P3-5: quote-aware YAML comment stripping and flow-list splitting.
              const cfgBlockComment = readDesktopLaunchConfig('desktop:\\n  electron_flags:\\n    - --ozone-platform\\n    - "" # empty\\n    - --foo\\n');
              assert.deepEqual(cfgBlockComment.electronFlags, ['--foo'], 'R11 P3-5: block-list empty string with inline comment must not become literal platform');
              const cfgQuotedComma = readDesktopLaunchConfig('desktop:\\n  electron_flags: ["--ozone-platform", "wayland,x11", "--bar=a,b", "--ok"]\\n');
              assert.deepEqual(cfgQuotedComma.electronFlags, ['--ozone-platform=wayland,x11', '--bar=a,b', '--ok'], 'R11 P3-5: quoted commas must not split flow-list tokens');
              const cfgQuotedCommaNul = readDesktopLaunchConfig('desktop:\\n  electron_flags: ["--ozone-platform", "wayland,\\\\u0000x11", "--ok"]\\n');
              assert.deepEqual(cfgQuotedCommaNul.electronFlags, ['--ok'], 'R11 P3-5: quoted comma with NUL escape must drop whole token without leaking tail');
              const cfgQuotedHash = readDesktopLaunchConfig('desktop:\\n  electron_flags:\\n    - "--title=#hash" # comment\\n');
              assert.deepEqual(cfgQuotedHash.electronFlags, ['--title=#hash'], 'R11 P3-5: # inside quotes must not be stripped as comment');

              // Round 12 behavioral regressions (P2-1..P2-7, P3-1, P3-3..P3-6, P3-10):
              const {{ markerGateProbe }} = await import({str((el_tree / 'apps/desktop/electron/update-hold-wiring.ts').resolve())!r});
              const {{ createPreflightGatewayRunner }} = await import({str((el_tree / 'apps/desktop/electron/default-plugins-preflight.ts').resolve())!r});
              const {{ isTimeoutError }} = await import(bp_js);

              // R12 P2-1: initially absent marker + helper `busy` after young empty marker published keeps gate CLOSED.
              resetHoldStateForTests();
              const r12EmptyHome = path.join(r10Tmp, 'r12-empty-home');
              fs.mkdirSync(r12EmptyHome, {{ recursive: true }});
              const r12EmptyProbe = liveMarkerProbe({{
                hermesHome: r12EmptyHome,
                checkoutLockMayBeHeld: () => true,
                reclaim: async () => {{
                  fs.writeFileSync(path.join(r12EmptyHome, '.hermes-update-in-progress'), '');
                  return {{ kind: 'busy' }};
                }}
              }});
              assert.equal(await r12EmptyProbe(), true, 'R12 P2-1: young empty marker published before helper busy must keep gate closed');

              // R12 P2-2: markerless Start-anyway consent expires when cleared through a dead marker `reclaimed` verdict.
              resetHoldStateForTests();
              const r12ReclaimHome = path.join(r10Tmp, 'r12-reclaim-home');
              fs.mkdirSync(r12ReclaimHome, {{ recursive: true }});
              let r12State = 'held';
              let r12HoldId = null;
              let r12Now = 2_000_000;
              const r12ReclaimProbe = liveMarkerProbe({{
                hermesHome: r12ReclaimHome,
                checkoutLockMayBeHeld: () => true,
                ignoreOverrides: false,
                now: () => r12Now,
                onHeld: st => {{ r12HoldId = st.holdId; }},
                reclaim: async () => (r12State === 'held' ? {{ kind: 'held' }} : {{ kind: 'reclaimed' }})
              }});
              assert.equal(await r12ReclaimProbe(), true, 'R12 P2-2: first markerless hold A closes gate');
              allowStartOverHold(r12HoldId);
              assert.equal(await r12ReclaimProbe(), false, 'R12 P2-2: Start anyway opens gate for hold A');
              fs.writeFileSync(path.join(r12ReclaimHome, '.hermes-update-in-progress'), '999999\\n1000\\n');
              r12State = 'reclaimed';
              r12Now += 10_000;
              assert.equal(await r12ReclaimProbe(), false, 'R12 P2-2: reclaimed dead marker opens gate and expires markerless consent');
              fs.unlinkSync(path.join(r12ReclaimHome, '.hermes-update-in-progress'));
              r12State = 'held';
              r12Now += 10_000;
              assert.equal(await r12ReclaimProbe(), true, 'R12 P2-2: second unrelated markerless hold B must close gate again');

              // R12 P2-3: unlocked override checkout (missing hermes_cli/main.py) cannot hide locked canonical ACTIVE_HERMES_ROOT.
              resetHoldStateForTests();
              const r12Override = path.join(r10Tmp, 'r12-override');
              const r12Active = path.join(r10Tmp, 'r12-active');
              const r12Home = path.join(r10Tmp, 'r12-p23-home');
              fs.mkdirSync(path.join(r12Override, '.git'), {{ recursive: true }});
              fs.mkdirSync(path.join(r12Active, '.git'), {{ recursive: true }});
              fs.mkdirSync(path.join(r12Active, 'scripts/desktop-update'), {{ recursive: true }});
              fs.mkdirSync(r12Home, {{ recursive: true }});
              fs.copyFileSync({str((source / 'scripts/desktop-update/posix.sh').resolve())!r}, path.join(r12Active, 'scripts/desktop-update/posix.sh'));
              fs.copyFileSync({str((source / 'scripts/desktop-update/marker.sh').resolve())!r}, path.join(r12Active, 'scripts/desktop-update/marker.sh'));
              const activeLockFile = path.join(r12Active, '.git/hermes-update.lock');
              const {{ spawn }} = await import('node:child_process');
              const lockHolder = spawn('/usr/bin/python', ['-c', `
import fcntl, sys, time
f = open(sys.argv[1], 'w')
fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print('locked', flush=True)
time.sleep(30)
`, activeLockFile], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise((resolve, reject) => {{
                lockHolder.stdout.once('data', () => resolve());
                lockHolder.once('exit', () => reject(new Error('lockHolder exited early')));
              }});
              try {{
                const multiProbe = markerGateProbe({{
                  hermesHome: r12Home,
                  isWindows: false,
                  log: () => {{}},
                  updateRoot: () => r12Override,
                  extraUpdateRoots: () => [r12Active]
                }}, {{ ignoreOverrides: true, longLived: true }});
                assert.equal(await multiProbe(), true, 'R12 P2-3: locked canonical active root must close gate even with unlocked override checkout');
              }} finally {{
                lockHolder.kill('SIGKILL');
              }}

              // R12 P2-5: createPreflightGatewayRunner rechecks beforeEnsure after async preflight AND on restart re-ensures.
              let r12EnsureCalls = 0;
              let r12GateClosed = false;
              const r12Runner = createPreflightGatewayRunner({{
                hermesHome: r12Home,
                resolveCwd: () => r10Tmp,
                buildSpawnEnv: e => e,
                buildParentEnv: () => ({{}}),
                runEnsure: async () => {{ r12EnsureCalls += 1; return {{ code: 0, stdout: '{{}}', stderr: '' }}; }},
                log: () => {{}},
                getSignal: () => new AbortController().signal,
                runPreflight: async () => {{
                  r12GateClosed = true;
                  return {{ skipped: false, exitCode: 0, timedOut: false, aborted: false, elapsedMs: 1, payload: null, error: null, logLine: null }};
                }}
              }});
              const r12Invoke = await r12Runner.prepare(
                {{ kind: 'command', command: '/bin/true' }},
                'default',
                {{ beforeEnsure: async () => {{ if (r12GateClosed) throw new UpdateInProgressProbeError(); }} }}
              );
              await assert.rejects(() => r12Invoke(), err => err instanceof UpdateInProgressProbeError);
              assert.equal(r12EnsureCalls, 0, 'R12 P2-5: gateway ensure must not run when update starts during plugin preflight');
              r12GateClosed = false;
              await r12Invoke();
              assert.equal(r12EnsureCalls, 1, 'R12 P2-5: gateway ensure runs when gate is open');
              r12GateClosed = true;
              await assert.rejects(() => r12Invoke(), err => err instanceof UpdateInProgressProbeError);
              assert.equal(r12EnsureCalls, 1, 'R12 P2-5: re-ensure tick during restart must also honor beforeEnsure');

              // R12 P3-1: dead run A replaced by live run B before helper returns `live <pid>` refreshes identity to B.
              resetHoldStateForTests();
              const r12SwapHome = path.join(r10Tmp, 'r12-swap-home');
              fs.mkdirSync(r12SwapHome, {{ recursive: true }});
              const r12SwapMarker = path.join(r12SwapHome, '.hermes-update-in-progress');
              fs.writeFileSync(r12SwapMarker, '999999\\n1000\\nct:10\\nrun:run-A\\n');
              const r12Seen = [];
              const r12SwapProbe = liveMarkerProbe({{
                hermesHome: r12SwapHome,
                createTime: async () => 200,
                onLiveMarker: m => r12Seen.push(m),
                reclaim: async () => {{
                  fs.writeFileSync(r12SwapMarker, `${{process.ppid}}\\n${{Math.floor(Date.now() / 1000)}}\\nct:200\\nrun:run-B\\n`);
                  return {{ kind: 'live', pid: process.ppid }};
                }}
              }});
              assert.equal(await r12SwapProbe(), true, 'R12 P3-1: dead-to-live transition must keep gate closed');
              assert.equal(r12Seen.at(-1)?.runId, 'run-B', 'R12 P3-1: must record run-B, not stale dead run-A');

              // R12 P3-3 & R13 P3-11: nonzero `--version` failure while update starts must execute the launcher
              // once, reject without caching empty string, and immediately succeed on retry.
              const r12VerRt = path.join(r10Tmp, 'r12-ver-rt');
              fs.mkdirSync(path.join(r12VerRt, '.hermes/bin'), {{ recursive: true }});
              const r12VerCli = path.join(r12VerRt, '.hermes/bin/hermes');
              const r12FailFlag = path.join(r10Tmp, 'r12-ver-fail');
              const r12GateFlag = path.join(r10Tmp, 'r12-ver-gate');
              const r12CountFile = path.join(r10Tmp, 'r12-ver-count');
              fs.writeFileSync(r12FailFlag, '1');
              fs.writeFileSync(
                r12VerCli,
                '#!/bin/sh\\necho x >> ' + JSON.stringify(r12CountFile) + '\\nif [ -f ' + JSON.stringify(r12FailFlag) + ' ]; then touch ' + JSON.stringify(r12GateFlag) + '; exit 1; fi\\necho "Hermes Agent 1.0.8"\\n'
              );
              fs.chmodSync(r12VerCli, 0o755);
              const r12V1 = await resolveLocalRuntimeVersion(r12VerRt, r12Home, {{
                probeGate: async () => fs.existsSync(r12GateFlag)
              }});
              assert.equal(r12V1, '', 'R12 P3-3: update-interrupted nonzero --version returns empty');
              assert.equal(fs.readFileSync(r12CountFile, 'utf8').trim().split('\\n').length, 1, 'R13 P3-11: failing --version subprocess must actually run once');
              fs.unlinkSync(r12FailFlag);
              fs.unlinkSync(r12GateFlag);
              const r12V2 = await resolveLocalRuntimeVersion(r12VerRt, r12Home, {{ probeGate: async () => false }});
              assert.equal(r12V2, '1.0.8', 'R12 P3-3: update-interrupted nonzero failure must not poison 5s cache');
              assert.equal(fs.readFileSync(r12CountFile, 'utf8').trim().split('\\n').length, 2, 'R13 P3-11: healthy retry must execute subprocess second time');

              // R12 P3-4 & P3-5: nonzero exit with inherited stdout (exit 124), self-SIGTERM, and overflow are NOT timeouts;
              // actual deadline expiration IS a timeout.
              const r12Exit124Pid = path.join(r10Tmp, 'r12-124.pid');
              const r12Exit124Cli = path.join(r10Tmp, 'r12-124.sh');
              fs.writeFileSync(
                r12Exit124Cli,
                '#!/bin/sh\\n/usr/bin/python -I -c "import os, time, sys; open(sys.argv[1], chr(119)).write(str(os.getpid())); time.sleep(5)" ' + JSON.stringify(r12Exit124Pid) + ' &\\nsleep 0.05\\nexit 124\\n'
              );
              fs.chmodSync(r12Exit124Cli, 0o755);
              const t124 = Date.now();
              let err124 = null;
              try {{ await execBoundedProcess(r12Exit124Cli, [], {{ timeout: 4000, captureStdout: true }}); }} catch (e) {{ err124 = e; }}
              assert.ok(err124 && !isTimeoutError(err124), 'R12 P3-4: exit 124 with inherited stdout must not be classified as timeout');
              assert.ok(Date.now() - t124 < 1500, 'R12 P3-4: exit 124 must settle quickly without waiting out timeout');
              let errSig = null;
              try {{ await execBoundedProcess(asyncSigCli, [], {{ timeout: 4000, captureStdout: true }}); }} catch (e) {{ errSig = e; }}
              assert.ok(errSig && !isTimeoutError(errSig), 'R12 P3-5: self-SIGTERM must not be classified as timeout');
              const r12OverflowCli = path.join(r10Tmp, 'r12-overflow.sh');
              fs.writeFileSync(r12OverflowCli, '#!/bin/sh\\n/usr/bin/python -I -c "import sys; sys.stdout.write(chr(120) * 1048577)"\\n');
              fs.chmodSync(r12OverflowCli, 0o755);
              let errOv = null;
              try {{ await execBoundedProcess(r12OverflowCli, [], {{ timeout: 4000, captureStdout: true }}); }} catch (e) {{ errOv = e; }}
              assert.ok(errOv && errOv.code === 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER' && !isTimeoutError(errOv), 'R12 P3-5: maxBuffer overflow must not be classified as timeout');
              let errTo = null;
              try {{ await execBoundedProcess('/usr/bin/python', ['-c', 'import time; time.sleep(5)'], {{ timeout: 100, captureStdout: true }}); }} catch (e) {{ errTo = e; }}
              assert.ok(errTo && isTimeoutError(errTo), 'R12 P3-5: actual deadline expiration must be classified as timeout');

              // R12 P3-6: mid-word apostrophes, YAML escaped space, and shell-quoted empty token in scalar electron_flags.
              const cfgApos = readDesktopLaunchConfig("desktop:\\n  electron_flags: [--title=Bob's, --ozone-platform, x11]\\n");
              assert.deepEqual(cfgApos.electronFlags, ["--title=Bob's", '--ozone-platform=x11'], 'R12 P3-6: apostrophe inside plain flow item must not swallow following items');
              const cfgEscSpace = readDesktopLaunchConfig('desktop:\\n  electron_flags: ["--ozone-platform", "\\\\ ", "--ok"]\\n');
              assert.deepEqual(cfgEscSpace.electronFlags, ['--ok'], 'R12 P3-6: YAML escaped space must decode to whitespace and not become literal platform');
              const cfgScalarEmpty = readDesktopLaunchConfig('desktop:\\n  electron_flags: \\'--ozone-platform "" doc.txt\\'\\n');
              assert.deepEqual(cfgScalarEmpty.electronFlags, ['doc.txt'], 'R12 P3-6: scalar shell-quoted empty token must consume --ozone-platform cleanly');

              // R12 P3-10 & R13 P3-12: captureStderr preserves actual diagnostic stderr without SyntaxError.
              let errStderr = null;
              try {{
                await execBoundedProcess('/usr/bin/python', ['-c', 'import sys; print("malformed update.installs mapping", file=sys.stderr); sys.exit(1)'], {{ timeout: 4000, captureStdout: true, captureStderr: true }});
              }} catch (e) {{ errStderr = e; }}
              assert.ok(errStderr && !/SyntaxError/.test(errStderr.stderr || '') && /malformed update\\.installs mapping/.test(errStderr.message) && /malformed update\\.installs mapping/.test(errStderr.stderr || ''), 'R12 P3-10 / R13 P3-12: captureStderr must preserve real diagnostic stderr');

              // Round 13 behavioral regressions (P2-1..P2-7, P2-9, P3-2, P3-6, P3-7, P3-10, P3-13):
              const {{ shouldLatchBackendStartFailure }} = await import({str((el_tree / 'apps/desktop/electron/backend-start-failure.ts').resolve())!r});
              const {{ planLaunchSwitches }} = await import({str((el_tree / 'apps/desktop/electron/renderer-heap-flags.ts').resolve())!r});

              // R13 P2-1: multi-root check must NOT let an unlocked override delete the shared dead marker while canonical is held.
              resetHoldStateForTests();
              const r13P21Over = path.join(r10Tmp, 'r13-p21-over');
              const r13P21Canon = path.join(r10Tmp, 'r13-p21-canon');
              const r13P21Home = path.join(r10Tmp, 'r13-p21-home');
              for (const d of [r13P21Over, r13P21Canon]) {{
                fs.mkdirSync(path.join(d, '.git'), {{ recursive: true }});
                fs.mkdirSync(path.join(d, 'scripts/desktop-update'), {{ recursive: true }});
                fs.copyFileSync({str((source / 'scripts/desktop-update/posix.sh').resolve())!r}, path.join(d, 'scripts/desktop-update/posix.sh'));
                fs.copyFileSync({str((source / 'scripts/desktop-update/marker.sh').resolve())!r}, path.join(d, 'scripts/desktop-update/marker.sh'));
                fs.writeFileSync(path.join(d, '.git/hermes-update.lock'), '');
              }}
              fs.mkdirSync(r13P21Home, {{ recursive: true }});
              const r13SharedMarker = path.join(r13P21Home, '.hermes-update-in-progress');
              fs.writeFileSync(r13SharedMarker, '999999\\n1000\\n');
              const r13CanonLock = spawn('/usr/bin/python', ['-c', `
import fcntl, sys, time
f = open(sys.argv[1], 'w')
fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print('locked', flush=True)
time.sleep(30)
`, path.join(r13P21Canon, '.git/hermes-update.lock')], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise((resolve, reject) => {{
                r13CanonLock.stdout.once('data', () => resolve());
                r13CanonLock.once('exit', () => reject(new Error('r13CanonLock exited early')));
              }});
              try {{
                const p21Probe = markerGateProbe({{
                  hermesHome: r13P21Home,
                  isWindows: false,
                  log: () => {{}},
                  updateRoot: () => r13P21Over,
                  extraUpdateRoots: () => [r13P21Canon]
                }}, {{ ignoreOverrides: true, longLived: true }});
                assert.equal(await p21Probe(), true, 'R13 P2-1: held canonical must keep gate closed');
                assert.equal(fs.existsSync(r13SharedMarker), true, 'R13 P2-1: unlocked override must NOT unlink shared dead marker while canonical is held');
              }} finally {{
                r13CanonLock.kill('SIGKILL');
              }}

              // R13 P2-2: Start-anyway consent on markerless checkout A must NOT transfer to checkout B.
              resetHoldStateForTests();
              const r13P22Home = path.join(r10Tmp, 'r13-p22-home');
              fs.mkdirSync(r13P22Home, {{ recursive: true }});
              const r13LockA = spawn('/usr/bin/python', ['-c', `
import fcntl, sys, time
f = open(sys.argv[1], 'w')
fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print('locked', flush=True)
time.sleep(30)
`, path.join(r13P21Over, '.git/hermes-update.lock')], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise((resolve, reject) => {{
                r13LockA.stdout.once('data', () => resolve());
                r13LockA.once('exit', () => reject(new Error('r13LockA exited early')));
              }});
              let r13HoldA = null;
              const p22Startup = markerGateProbe({{
                hermesHome: r13P22Home,
                isWindows: false,
                log: () => {{}},
                updateRoot: () => r13P21Over,
                extraUpdateRoots: () => [r13P21Canon]
              }}, {{ ignoreOverrides: false, longLived: true, onHeld: st => {{ r13HoldA = st.holdId; }} }});
              try {{
                assert.equal(await p22Startup(), true, 'R13 P2-2: checkout A hold closes startup gate');
                assert.ok(r13HoldA, 'R13 P2-2: expected holdId for A');
                allowStartOverHold(r13HoldA);
                assert.equal(await p22Startup(), false, 'R13 P2-2: Start anyway opens startup gate for A');
              }} finally {{
                r13LockA.kill('SIGKILL');
                await new Promise(r => r13LockA.once('exit', r));
              }}
              const r13LockB = spawn('/usr/bin/python', ['-c', `
import fcntl, sys, time
f = open(sys.argv[1], 'w')
fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print('locked', flush=True)
time.sleep(30)
`, path.join(r13P21Canon, '.git/hermes-update.lock')], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise((resolve, reject) => {{
                r13LockB.stdout.once('data', () => resolve());
                r13LockB.once('exit', () => reject(new Error('r13LockB exited early')));
              }});
              try {{
                assert.equal(await p22Startup(), true, 'R13 P2-2: Start-anyway consent for A must NOT transfer to independent checkout B');
              }} finally {{
                r13LockB.kill('SIGKILL');
              }}

              // R13 P2-3: valid non-Git checkout (no .git, no scripts/desktop-update) with held .hermes-update.lock closes gate.
              resetHoldStateForTests();
              const r13NonGit = path.join(r10Tmp, 'r13-nongit');
              const r13NonGitHome = path.join(r10Tmp, 'r13-nongit-home');
              fs.mkdirSync(r13NonGit, {{ recursive: true }});
              fs.mkdirSync(r13NonGitHome, {{ recursive: true }});
              const r13NonGitLock = spawn('/usr/bin/python', ['-c', `
import fcntl, sys, time
f = open(sys.argv[1], 'w')
fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
print('locked', flush=True)
time.sleep(30)
`, path.join(r13NonGit, '.hermes-update.lock')], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise((resolve, reject) => {{
                r13NonGitLock.stdout.once('data', () => resolve());
                r13NonGitLock.once('exit', () => reject(new Error('r13NonGitLock exited early')));
              }});
              try {{
                const ngProbe = markerGateProbe({{
                  hermesHome: r13NonGitHome,
                  isWindows: false,
                  log: () => {{}},
                  updateRoot: () => r13NonGit
                }}, {{ ignoreOverrides: true, longLived: true }});
                assert.equal(await ngProbe(), true, 'R13 P2-3: held .hermes-update.lock on non-Git checkout must close gate');
              }} finally {{
                r13NonGitLock.kill('SIGKILL');
              }}

              // R13 P2-4: gatewayServiceRunner and readPreUpdateBackupEnabled pass resolved backend.root to post-resolve gate checks.
              let seenGwRoot = null;
              const gwRootRun = gatewayServiceRunner({{
                resolveBackend: async () => ({{ command: '/bin/true', args: [], root: '/custom/hermes' }}),
                cwd: () => r10Tmp, home: r10Tmp, parentEnv: () => ({{}}),
                isGateClosed: async root => {{ seenGwRoot = root ?? null; return root === '/custom/hermes'; }}
              }});
              await assert.rejects(() => gwRootRun(['service-status'], {{ label: 'test', timeoutMs: 1000 }}), /update is in progress/i);
              assert.equal(seenGwRoot, '/custom/hermes', 'R13 P2-4: gatewayServiceRunner must pass backend.root to post-resolve gate');
              let seenBackupRoot = null;
              await assert.rejects(
                () => readPreUpdateBackupEnabled(
                  Promise.resolve({{ command: '/bin/true', args: [], root: '/custom/hermes' }}),
                  r10Tmp,
                  async () => {{ throw new Error('must not spawn when custom root gate is closed'); }},
                  async root => {{ seenBackupRoot = root ?? null; return root === '/custom/hermes'; }}
                ),
                err => err instanceof UpdateInProgressProbeError
              );
              assert.equal(seenBackupRoot, '/custom/hermes', 'R13 P2-4: readPreUpdateBackupEnabled must pass backend.root to probeGate');

              // R13 P2-7: UpdateInProgressProbeError never latches backendStartFailure.
              assert.equal(shouldLatchBackendStartFailure({{ attemptedRemote: false, updateInProgress: true }}), false, 'R13 P2-7: updateInProgress must never latch boot failure');
              assert.equal(shouldLatchBackendStartFailure({{ attemptedRemote: false, updateInProgress: false }}), true, 'R13 P2-7: normal local failure still latches');

              // R13 P3-2: absent inspection + helper `live` for B + dead B on reread updates identity to B (not null/A).
              resetHoldStateForTests();
              const r13P32Home = path.join(r10Tmp, 'r13-p32-home');
              fs.mkdirSync(r13P32Home, {{ recursive: true }});
              const r13P32Seen = [];
              const r13P32Probe = liveMarkerProbe({{
                hermesHome: r13P32Home,
                checkoutLockMayBeHeld: () => true,
                onLiveMarker: m => r13P32Seen.push(m),
                reclaim: async () => {{
                  fs.writeFileSync(path.join(r13P32Home, '.hermes-update-in-progress'), '999999\\n2000\\nct:10\\nrun:run-B-dead\\n');
                  return {{ kind: 'live', pid: 4242 }};
                }}
              }});
              assert.equal(await r13P32Probe(), true, 'R13 P3-2: absent->live must close gate');
              assert.equal(r13P32Seen.at(-1)?.runId, 'run-B-dead', 'R13 P3-2: dead B on reread after absent->live must record B identity');

              // R13 P3-6 & P3-7: detached-session descendant holding stdout settles quickly as non-timeout;
              // SIGTERM-ignoring same-group descendant preserves original leader `{{code: 1, signal: null}}`.
              const r13SetsidCli = path.join(r10Tmp, 'r13-setsid.sh');
              fs.writeFileSync(r13SetsidCli, '#!/bin/sh\\nsetsid sleep 2 &\\nsleep 0.05\\nexit 124\\n');
              fs.chmodSync(r13SetsidCli, 0o755);
              const tSetsid = Date.now();
              let errSetsid = null;
              try {{ await execBoundedProcess(r13SetsidCli, [], {{ timeout: 1500, captureStdout: true }}); }} catch (e) {{ errSetsid = e; }}
              assert.ok(errSetsid && errSetsid.code === 124 && errSetsid.signal === null && !isTimeoutError(errSetsid), 'R13 P3-6: setsid descendant must not convert exit 124 into timeout');
              assert.ok(Date.now() - tSetsid < 700, 'R13 P3-6: setsid descendant exit 124 must settle rapidly');
              const r13IgnCli = path.join(r10Tmp, 'r13-ign.sh');
              fs.writeFileSync(r13IgnCli, '#!/bin/sh\\n/usr/bin/python -I -c "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(5)" &\\nsleep 0.05\\nexit 1\\n');
              fs.chmodSync(r13IgnCli, 0o755);
              let errIgn = null;
              try {{ await execBoundedProcess(r13IgnCli, [], {{ timeout: 3000, captureStdout: true }}); }} catch (e) {{ errIgn = e; }}
              assert.ok(errIgn && errIgn.code === 1 && errIgn.signal === null && !isTimeoutError(errIgn), 'R13 P3-7: cleanup SIGKILL must preserve original {{code: 1, signal: null}}');

              // R13 P3-10: split --js-flags in configured scalar electron_flags merges cleanly without adding fallback heap ceiling.
              const cfgSplitJs = readDesktopLaunchConfig("desktop:\\n  renderer_max_old_space_mb: 2048\\n  electron_flags: '--js-flags \\\"--expose-gc --max-old-space-size=8192\\\"'\\n");
              const plannedSplitJs = planLaunchSwitches(cfgSplitJs, []);
              assert.deepEqual(plannedSplitJs, [{{ name: 'js-flags', value: '--expose-gc --max-old-space-size=8192' }}], 'R13 P3-10: split --js-flags in config must merge without 2048 fallback');

              // R13 P2-4 / P2-5 / P2-6 / P2-9 / P3-13 & R14/R15 behavioral + structural regressions:
              const resolveFn = mainSrc.slice(mainSrc.indexOf('async function resolveHermesBackend('), mainSrc.indexOf('interface ResolvedHermesBackend'));
              assert.ok(resolveFn.includes('const probeGate = opts?.probeGate ?? isUpdateGateClosed'), 'R13 P3-13: resolveHermesBackend itself must default to strict isUpdateGateClosed');
              assert.ok(resolveFn.includes('bypassCache: true') && resolveFn.includes('gateForRoot: root => updateGateForRoot(root, probeGate)'), 'R15 P2-2/P2-3: resolveHermesBackend must bypass launcher cache and register discovered root before post-discovery gate');
              // R18 P2-1 / P3-5: BUNDLE_SWAP_RELAUNCH_FLAG must be imported in main.ts (prevents ReferenceError in attemptDeferredWrapperRelaunch).
              const bsImportBlock = mainSrc.slice(mainSrc.indexOf("}} from './bundle-swap'") - 450, mainSrc.indexOf("}} from './bundle-swap'") + 25);
              assert.ok(bsImportBlock.includes('BUNDLE_SWAP_RELAUNCH_FLAG,'), 'R18 P2-1: main.ts must import BUNDLE_SWAP_RELAUNCH_FLAG from ./bundle-swap');
              assert.ok(resolveFn.includes('resolveCliOverrideCheckoutRoots(hermesCommand, overrideCwd)') && resolveFn.includes('for (const root of staticCheckoutRoots) {{\\n          registerGateUpdateRoot(root)') && resolveFn.includes('unambiguousStaticRoot && isRegularCheckoutMainPy(unambiguousStaticRoot) ? unambiguousStaticRoot : undefined'), 'R16/R17/R18/R22/R23/R35: resolveHermesBackend must register all prioritized static checkout roots for HERMES_DESKTOP_HERMES using overrideCwd and only serve unambiguous validated checkouts');
              assert.ok(resolveFn.includes('launcherFingerprint: postFingerprint ?? undefined') && resolveFn.includes('if (preFingerprint !== null && postFingerprint !== preFingerprint)'), 'R16/R17 P2-4/P3-7: resolveHermesBackend must capture and compare launcherFingerprint');
              assert.ok(resolveFn.includes('await unwrapWindowsVenvHermesCommand(hermesCommand, backendArgs, probeGate)'), 'R17/R18 P3-4/P3-5: resolveHermesBackend must thread invocation probeGate into Windows venv unwrap');
              assert.ok(resolveFn.includes('isRootCompatible: async root =>') && resolveFn.includes('!(await isLocalCheckoutLegacyForPackagedAsync(') && resolveFn.includes('HERMES_DESKTOP_COMPAT_WRAPPER'), 'R17/R18/R20 P2-4/P2-9/P3-5: resolveHermesBackend must wire async wrapper-backed compatibility predicate');
              assert.ok(resolveFn.includes('Ignoring unresolved bare Hermes CLI override not found on PATH'), 'R18 P2-11/P3-5: resolveHermesBackend must refuse unresolved bare CLI overrides');
              assert.ok(resolveFn.includes('gateForRoot: root => updateGateForRoot(root, probeGate)'), 'R18 P2-8: resolveHermesBackend rung 4 must pass gateForRoot into resolveSourceInstallationBackend');
              const findOnPathFn = mainSrc.slice(mainSrc.indexOf('function findOnPath('), mainSrc.indexOf('function isCommandScript('));
              assert.ok(findOnPathFn.includes('const absoluteCommand = path.resolve(command)') && findOnPathFn.includes('path.resolve(entry,'), 'R17/R36: findOnPath must normalize relative paths and preserve raw absolute POSIX PATH entries');
              const unwrapVenvFn = mainSrc.slice(mainSrc.indexOf('async function unwrapWindowsVenvHermesCommand('), mainSrc.indexOf('function isHermesSourceRoot('));
              assert.ok(unwrapVenvFn.includes('probeGate?: ProbeUpdateGate') && unwrapVenvFn.includes('canImportHermesCli: (python, opts) =>') && unwrapVenvFn.includes('updateGateForRoot(opts.cwd, probeGate)'), 'R17/R18 P3-4/P3-5: unwrapWindowsVenvHermesCommand must thread invocation probeGate into canImportHermesCli');
              const extraRootsFn = mainSrc.slice(mainSrc.indexOf('function extraGateUpdateRoots('), mainSrc.indexOf('function updateGateForRoot('));
              assert.ok(extraRootsFn.includes('...discoveredGateUpdateRoots') && extraRootsFn.includes('HERMES_DESKTOP_CLI_CHECKOUT_ROOT') && /process\\.env\\.HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT\\s*&&/.test(extraRootsFn) && extraRootsFn.includes('...resolveCliOverrideCheckoutRoots()'), 'R15/R16/R17/R18 P2-3/P2-5/P3-5: extraGateUpdateRoots must include published, discovered, and CLI-override roots');
              // R18 P2-12: verify gatewayService, openInTerminal, exportSignins, and preUpdateBackup all recheck launcher identity after final gate.
              const regSvcBlock = mainSrc.slice(mainSrc.indexOf('registerLocalGatewayService({{'), mainSrc.indexOf('function remoteRouteFor('));
              assert.ok(regSvcBlock.includes('assertBackendStable: backend =>') && regSvcBlock.includes('assertBackendLauncherIdentityStable(backend, updateGateForRoot(backend.root, isUpdateGateClosed))'), 'R18 P2-12: registerLocalGatewayService must wire assertBackendStable');
              const openTermBlock = mainSrc.slice(mainSrc.indexOf("ipcMain.handle('hermes:window:openInTerminal'"), mainSrc.indexOf("ipcMain.handle('hermes:wake-indicator:get'"));
              const otGate2 = openTermBlock.lastIndexOf('if (await backendGate()) {{');
              assert.ok(otGate2 > 0 && openTermBlock.indexOf('await assertBackendLauncherIdentityStable(backend, backendGate)', otGate2) > otGate2, 'R18 P2-12: openInTerminal must assert launcher identity after final backendGate()');
              const expSigBlock = mainSrc.slice(mainSrc.indexOf('exportSignins: async profile =>'), mainSrc.indexOf('registerArchiveUndoShortcut()'));
              const esGate = expSigBlock.indexOf('if (await backendGate()) {{');
              assert.ok(esGate > 0 && expSigBlock.indexOf('await assertBackendLauncherIdentityStable(backend, backendGate)', esGate) > esGate, 'R18 P2-12: exportSignins must assert launcher identity after final backendGate()');
              const preUpBlock = mainSrc.slice(mainSrc.indexOf('readPreUpdateBackupEnabled('), mainSrc.indexOf('readPreUpdateBackupEnabled(') + 550);
              assert.ok(preUpBlock.includes('assertBackendLauncherIdentityStable('), 'R18 P2-12: readPreUpdateBackupEnabled must assert launcher identity after gate');
              const gateForRootFn = mainSrc.slice(mainSrc.indexOf('function updateGateForRoot('), mainSrc.indexOf('function hasUnresolvedCustomCheckout('));
              assert.ok(gateForRootFn.includes('registerGateUpdateRoot(resolved)') && gateForRootFn.includes('return baseGate()'), 'R14 P2-2/P2-6: updateGateForRoot must register discovered root into shared extraGateUpdateRoots set');
              const unresFn = mainSrc.slice(mainSrc.indexOf('function hasUnresolvedCustomCheckout('), mainSrc.indexOf('function updateGateDeps('));
              assert.ok(unresFn.includes('hasUnresolvedPublishedUserBinLauncher(knownRoots, IS_WINDOWS, HERMES_HOME)') && unresFn.includes('isLauncherStaticallyTiedToKnownRoots(') && !unresFn.includes('installedRuntimeGate.isSkipped()'), 'R16/R17/R19 P2-2/P3-7: hasUnresolvedCustomCheckout must distinguish verified convenience launchers from unresolved custom checkouts');
              const assertStableFn = mainSrc.slice(mainSrc.indexOf('async function assertBackendLauncherIdentityStable('), mainSrc.indexOf('async function ensureRuntime('));
              assert.ok(assertStableFn.includes('assertBackendLauncherIdentityStableImpl(backend,'), 'R17/R22 P3-7: assertBackendLauncherIdentityStable must delegate to exported production helper');
              const stratFn = mainSrc.slice(mainSrc.indexOf('async function resolveCheckoutUpdateStrategy('), mainSrc.indexOf('function resolveDesktopFeedBaseUrl('));
              assert.ok(stratFn.includes('extraUpdateRoots: extraGateUpdateRoots') && stratFn.includes('suppressDestructiveReclaim: hasUnresolvedCustomCheckout') && stratFn.includes('gateForRoot: r => updateGateForRoot(r, probeGate)'), 'R16/R19 P2-1/P2-5: resolveCheckoutUpdateStrategy must wire multi-root, gateForRoot, and unresolved-checkout reclamation policy');
              const reconFn = mainSrc.slice(mainSrc.indexOf('function runUpdateReconciliation('), mainSrc.indexOf('async function waitForUpdateToFinish('));
              assert.ok(reconFn.includes('if (updateReconciliationInFlight)') && reconFn.includes('return updateReconciliationInFlight.promise') && reconFn.includes('enableBootProgress()'), 'R15 P3-6: runUpdateReconciliation must join in-flight reconciliation');
              assert.ok(reconFn.includes('activeReconciliationParkedRun = readActiveParkedRun') && reconFn.includes('clearLauncherInstallRootCache()'), 'R15 P2-3/P3-2: runUpdateReconciliation must expose active parked run and clear launcher cache on clearance');
              const attemptDefFn = reconFn.slice(reconFn.indexOf('const attemptDeferredWrapperRelaunch ='), reconFn.indexOf('// Handle remembered or fresh Start-anyway overrides'));
              assert.ok(attemptDefFn.includes('coordinateDeferredWrapperRelaunch({{') && attemptDefFn.includes('predictDeferredWrapperTargetAsync(') && attemptDefFn.includes('Reopening local Hermes Desktop build') && attemptDefFn.includes('dialog.showMessageBox('), 'R17/R19/R22 P3-5/P3-7/P2-13: attemptDeferredWrapperRelaunch must wire coordinateDeferredWrapperRelaunch with async wrapper selection prediction and legacy fallback dialog');
              // R19/R20/R21/R22 P2-1/P2-2/P2-9/P3-5: async rung 4 legacy guard, physical serving-root identity committed via servingCheckoutTracker AFTER post-ensure validation & ownership assertions.
              assert.ok(resolveFn.includes('activeLegacyForPackaged') && resolveFn.includes('await isLocalCheckoutLegacyForPackagedAsync(') && !resolveFn.includes('servingCheckoutTracker.commit') && resolveFn.includes('lastOverrideRootUsable = Boolean(backend)'), 'R19/R20/R21/R22: resolveHermesBackend must run async compat check and stay pure without mutating servingCheckoutTracker');
              const updRootFn = mainSrc.slice(mainSrc.indexOf('function resolveUpdateRoot('), mainSrc.indexOf('function emitUpdateProgress('));
              assert.ok(updRootFn.includes('effectiveServingInstalledBackendRoot()') && !updRootFn.includes('isHermesSourceRoot(servingRoot)') && updRootFn.includes('lastOverrideRootUsable === false') && updRootFn.includes('HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT'), 'R21 P2-1: resolveUpdateRoot must return physical serving checkout without silent fallthrough');
              assert.ok(mainSrc.includes('servingCheckoutTracker.commitPrimary(\\n          primaryPhysicalIdentity,\\n          () => backendConnectionState.assertCurrentAttempt(connectionAttempt),\\n          setup.backend\\n        )'), 'R21/R22 P2-2: primary startup must validate post-ensure identity and assertCurrentAttempt inside servingCheckoutTracker.commitPrimary');
              assert.ok(mainSrc.includes('servingCheckoutTracker.commitPool(\\n        poolKey,\\n        poolBackendIdentity,\\n        () => assertPoolEntryStillOwned(poolKey, entry),\\n        poolBackend\\n      )'), 'R21/R22 P2-2: pool startup must validate post-ensure identity and assertPoolEntryStillOwned inside servingCheckoutTracker.commitPool');
              assert.ok(stratFn.includes('servingCheckoutRoot: effectiveServingInstalledBackendRoot') && stratFn.includes('servingCheckoutIdentity: effectiveServingInstalledBackendIdentity'), 'R21/R22 P2-1/P2-2: createCheckoutStrategy must receive servingCheckoutRoot and servingCheckoutIdentity');
              assert.ok(mainSrc.includes('configurePythonGatewayTicketClient(createGatewayTicketResolver(') && mainSrc.includes('beforeLaunch: async backend =>'), 'R19 P2-12: ticket client must wire beforeLaunch gate and identity validation');
              assert.ok(mainSrc.includes('relaunchIfNoSandboxCameTooLate(') && mainSrc.slice(mainSrc.indexOf('relaunchIfNoSandboxCameTooLate('), mainSrc.indexOf('relaunchIfNoSandboxCameTooLate(') + 360).includes('pendingSelfRelaunchEnv()'), 'R19 P2-14: early Linux sandbox relaunch must carry pendingSelfRelaunchEnv()');
              const waitFinishFn = mainSrc.slice(mainSrc.indexOf('async function waitForUpdateToFinish('), mainSrc.indexOf('function startupBypassesPrimaryLocalWait('));
              assert.ok(waitFinishFn.includes('runUpdateReconciliation({{ publishBootProgress: true }})'), 'R15 P3-6: waitForUpdateToFinish must join runUpdateReconciliation');
              const reconDefIdx = mainSrc.indexOf('function reconcileDeferredLocalUpdate(');
              const reconDefFn = mainSrc.slice(reconDefIdx, reconDefIdx + 600);
              assert.ok(reconDefFn.includes('runUpdateReconciliation({{ publishBootProgress: false }})'), 'R15 P3-6: reconcileDeferredLocalUpdate must join runUpdateReconciliation');
              assert.ok(mainSrc.includes('function startupBypassesPrimaryLocalWait('), 'R12 P2-6: startupBypassesPrimaryLocalWait must replace isSavedNonLocalStartupRoute');
              assert.ok(mainSrc.includes("const OPEN_UPDATES_ON_LAUNCH_ENV = 'HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH'"), 'R12 P2-7: open-updates relaunch handoff env must be wired');
              // R15 P2-9/P2-10 & R16 P3-4: ensureRuntime ordering, sync assertions, abort listener, and overlay dismissal.
              const ensureRtFn = mainSrc.slice(mainSrc.indexOf('async function ensureRuntime('), mainSrc.indexOf('function multipartBody('));
              const firstGateIdx = ensureRtFn.indexOf('updateGateForRoot(bootstrapRoot, isStartupUpdateGateClosed)()');
              const importIdx = ensureRtFn.indexOf("await import('./bootstrap-runner')");
              const secondGateIdx = ensureRtFn.indexOf('updateGateForRoot(bootstrapRoot, isStartupUpdateGateClosed)()', importIdx);
              const manifestIdx = ensureRtFn.indexOf("type: 'manifest'");
              const runBootIdx = ensureRtFn.indexOf('await runBootstrap(');
              assert.ok(firstGateIdx > 0 && importIdx > firstGateIdx && secondGateIdx > importIdx && manifestIdx > secondGateIdx && runBootIdx > manifestIdx, 'R15 P2-9/P2-10: ensureRuntime ordering must be gate1 -> import -> gate2 -> sync asserts -> manifest -> runBootstrap');
              const postSecondGate = ensureRtFn.slice(secondGateIdx, manifestIdx);
              assert.ok(postSecondGate.includes('localBackendLifecycle.assertCanStart()') && postSecondGate.includes('assertStillOwned()') && postSecondGate.includes('if (updateInFlight || isQuittingForHandoff)'), 'R15 P2-9: synchronous lifecycle, ownership, and update checks must immediately precede manifest & dispatch');
              assert.ok(postSecondGate.includes("localBackendLifecycle.signal.addEventListener('abort', onLifecycleAbort"), 'R16 P3-4: ensureRuntime must attach lifecycle abort listener before manifest & dispatch');
              assert.ok(ensureRtFn.includes('dismissBootstrapOverlayForUpdateWait()') && ensureRtFn.includes("type: 'dismissed'"), 'R15 P2-10: interrupted first-run bootstrap must dismiss overlay state');
              // R15/R16/R17 P2-8/P3-7: verify all three beforeEnsure callbacks check launcher identity AFTER backendGate() as well.
              const restartGwFn = mainSrc.slice(mainSrc.indexOf('async function restartLocalGatewayOwner('), mainSrc.indexOf('const restartStaleLocalGateway'));
              const rgGateIdx = restartGwFn.indexOf("if (await backendGate()) {{\\n          throw new UpdateInProgressProbeError(backend.root, 'strict-gateway-restart')");
              const rgPostFpIdx = restartGwFn.indexOf('await assertBackendLauncherIdentityStable(backend, backendGate)', rgGateIdx);
              assert.ok(!restartGwFn.includes('isStartupUpdateGateClosed') && restartGwFn.includes('isUpdateGateClosed') && restartGwFn.includes('probeGate: isUpdateGateClosed') && restartGwFn.includes('updateGateForRoot(backend.root, isUpdateGateClosed)') && rgGateIdx > 0 && rgPostFpIdx > rgGateIdx, 'R17 P2-8: restartLocalGatewayOwner must recheck launcher identity AFTER final backendGate()');
              const dialPoolFn = mainSrc.slice(mainSrc.indexOf('async function dialPoolBackend('), mainSrc.indexOf('const GATEWAY_RESTART_CLIENT_TIMEOUT_MS'));
              assert.ok(dialPoolFn.includes('await reconcileDeferredLocalUpdate()'), 'R12 P2-6: dialPoolBackend must await reconcileDeferredLocalUpdate');
              const dpGateIdx = dialPoolFn.indexOf('if (await backendGate()) {{\\n              throw new UpdateInProgressProbeError(poolBackendIdentity?.physicalRoot ?? backend.root)');
              const dpPostFpIdx = dialPoolFn.indexOf('await assertBackendLauncherIdentityStable(backend, backendGate)', dpGateIdx);
              assert.ok(dpGateIdx > 0 && dpPostFpIdx > dpGateIdx, 'R17 P2-8: dialPoolBackend beforeEnsure must recheck launcher identity AFTER final backendGate()');
              const poolOnAfter = dialPoolFn.slice(dialPoolFn.indexOf('onAfter:'), dialPoolFn.indexOf('waitForPoolUpdateClearance'));
              assert.ok(poolOnAfter.includes('localBackendLifecycle.assertCanStart()') && poolOnAfter.includes('profileDeletionGate.assertCanStart(profile)') && poolOnAfter.includes('assertPoolEntryStillOwned(poolKey, entry)'), 'R15 P3-6: dialPoolBackend onAfter must enforce lifecycle, profile deletion, and pool ownership');
              assert.ok(dialPoolFn.includes("err.source === 'gateway-update-paused' || err.source === 'strict-gateway-restart'") && dialPoolFn.includes('if (isBoundedFenceSource && !(await isStartupUpdateGateClosed()))') && dialPoolFn.includes('gatewayFenceRetries += 1') && dialPoolFn.includes('if (gatewayFenceRetries >= 2)') && dialPoolFn.includes('fenceError.updateFenceActive = true'), 'R17 P3-7: dialPoolBackend must increment gatewayFenceRetries and set updateFenceActive=true');
              const startHermesFn = mainSrc.slice(mainSrc.indexOf('async function startHermes('), mainSrc.indexOf('function wireCommonWindowHandlers('));
              const shGateIdx = startHermesFn.indexOf('if (await backendGate()) {{\\n                throw new UpdateInProgressProbeError(primaryPhysicalIdentity?.physicalRoot ?? setup.backend.root)');
              const shPostFpIdx = startHermesFn.indexOf('await assertBackendLauncherIdentityStable(setup.backend, backendGate)', shGateIdx);
              assert.ok(shGateIdx > 0 && shPostFpIdx > shGateIdx, 'R17 P2-8: startHermes beforeEnsure must recheck launcher identity AFTER final backendGate()');
              assert.ok(startHermesFn.includes("err.source === 'gateway-update-paused' || err.source === 'strict-gateway-restart'") && startHermesFn.includes('if (isBoundedFenceSource && !(await isStartupUpdateGateClosed()))') && startHermesFn.includes('gatewayFenceRetries += 1') && startHermesFn.includes('if (gatewayFenceRetries >= 2)') && startHermesFn.includes('fenceError.updateFenceActive = true'), 'R17 P3-7: startHermes must increment gatewayFenceRetries and set updateFenceActive=true');
              // R15 P3-2 & P3-6: verify NVIDIA EGL recovery and Windows stack-cookie GPU relaunch both carry pendingSelfRelaunchEnv.
              const nvidiaBlock = mainSrc.slice(mainSrc.indexOf('const nvidiaEglRecovery ='), mainSrc.indexOf('const NVIDIA_EGL_FALLBACK ='));
              assert.ok(nvidiaBlock.includes('extraEnv: pendingSelfRelaunchEnv()'), 'R15 P3-6: NVIDIA EGL recovery relaunch must pass pendingSelfRelaunchEnv');
              const stackCookieBlock = mainSrc.slice(mainSrc.indexOf('shouldRelaunchForRendererStackCookieCrashLoop(stackCookieCrashLoop)'), mainSrc.indexOf('shouldSurfaceErrorForRendererStackCookieCrashLoop(stackCookieCrashLoop)'));
              assert.ok(stackCookieBlock.includes('extraEnv: pendingSelfRelaunchEnv()'), 'R15 P3-2: Windows stack-cookie GPU relaunch must pass pendingSelfRelaunchEnv');

              // R14 P2-1: Multi-root dead marker must NEVER be deleted when both A and B are held
              // (even if A releases before any helper could run) OR when marker is initially absent.
              resetHoldStateForTests();
              const r14P21Home = path.join(r10Tmp, 'r14-p21-home');
              const r14RootA = path.join(r10Tmp, 'r14-rootA');
              const r14RootB = path.join(r10Tmp, 'r14-rootB');
              fs.mkdirSync(path.join(r14RootA, 'scripts/desktop-update'), {{ recursive: true }});
              fs.mkdirSync(path.join(r14RootB, 'scripts/desktop-update'), {{ recursive: true }});
              fs.mkdirSync(r14P21Home, {{ recursive: true }});
              const r14Marker = path.join(r14P21Home, '.hermes-update-in-progress');
              fs.writeFileSync(r14Marker, '999999\\n1000\\nct:1\\nrun:dead-r14\\n');
              const r14HelperLog = path.join(r10Tmp, 'r14-helper-calls.log');
              const r14PosixScript = '#!/bin/sh\\n# hermes-handoff-protocol: 2\\necho "$@" >> ' + JSON.stringify(r14HelperLog) + '\\nrm -f "$HERMES_HOME/.hermes-update-in-progress"\\necho reclaimed\\n';
              fs.writeFileSync(path.join(r14RootA, 'scripts/desktop-update/posix.sh'), r14PosixScript);
              fs.writeFileSync(path.join(r14RootB, 'scripts/desktop-update/posix.sh'), r14PosixScript);
              fs.chmodSync(path.join(r14RootA, 'scripts/desktop-update/posix.sh'), 0o755);
              fs.chmodSync(path.join(r14RootB, 'scripts/desktop-update/posix.sh'), 0o755);
              const r14LockA = path.join(r14RootA, '.hermes-update.lock');
              const r14LockB = path.join(r14RootB, '.hermes-update.lock');
              const r14HoldB = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; fh=open(sys.argv[1], "w"); fcntl.flock(fh.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', r14LockB], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise(res => r14HoldB.stdout.once('data', res));
              const r14HoldA = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; fh=open(sys.argv[1], "w"); fcntl.flock(fh.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', r14LockA], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise(res => r14HoldA.stdout.once('data', res));
              try {{
                const probeMulti = markerGateProbe({{
                  hermesHome: r14P21Home, isWindows: false, log: () => {{}},
                  updateRoot: () => r14RootA, extraUpdateRoots: () => [r14RootB]
                }}, {{ longLived: true }});
                assert.equal(await probeMulti(), true, 'R14 P2-1: A+B held must close gate');
                assert.equal(fs.existsSync(r14Marker), true, 'R14 P2-1: dead marker must NOT be deleted while A+B held');
                assert.equal(fs.existsSync(r14HelperLog), false, 'R14 P2-1: destructive marker.sh reclaim must NOT run while any root is held');
                // Release A while B stays held: dead marker must STILL survive and helper must NOT run.
                r14HoldA.kill('SIGKILL');
                await new Promise(res => r14HoldA.once('exit', res));
                assert.equal(await probeMulti(), true, 'R14 P2-1: B still held after A releases must keep gate closed');
                assert.equal(fs.existsSync(r14Marker), true, 'R14 P2-1: A releasing must NOT delete B shared dead marker');
                assert.equal(fs.existsSync(r14HelperLog), false, 'R14 P2-1: destructive helper must NOT run while B stays held');
                // R15 P2-1: Even when BOTH A and B are free in multi-root mode, destructive reclaim stays suppressed so no sibling race can delete the shared marker.
                r14HoldB.kill('SIGKILL');
                await new Promise(res => r14HoldB.once('exit', res));
                assert.equal(await probeMulti(), false, 'R15 P2-1: multi-root all-free dead marker opens non-destructively');
                assert.equal(fs.existsSync(r14Marker), true, 'R15 P2-1: multi-root open must not destructively unlink shared marker');
                assert.equal(fs.existsSync(r14HelperLog), false, 'R15 P2-1: multi-root must never dispatch single-root destructive marker.sh reclaim');
                // R15 P3-6: Genuine absent-marker multi-root test (marker unlinked first!).
                fs.unlinkSync(r14Marker);
                const r15AbsHoldB = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; fh=open(sys.argv[1], "w"); fcntl.flock(fh.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', r14LockB], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
                await new Promise(res => r15AbsHoldB.stdout.once('data', res));
                try {{
                  assert.equal(await probeMulti(), true, 'R15 P3-6: absent-marker multi-root with B held closes gate');
                  assert.equal(fs.existsSync(r14HelperLog), false, 'R15 P3-6: absent-marker multi-root never runs destructive helper');
                }} finally {{
                  r15AbsHoldB.kill('SIGKILL');
                  await new Promise(res => r15AbsHoldB.once('exit', res));
                }}
                assert.equal(await probeMulti(), false, 'R15 P3-6: absent-marker multi-root opens once B releases');
              }} finally {{
                try {{ r14HoldA.kill('SIGKILL'); }} catch {{}}
                try {{ r14HoldB.kill('SIGKILL'); }} catch {{}}
              }}

              // R14 P2-3 & P2-4: Non-Git unsupported checkout:
              // 1) dead marker free -> held -> free transitions cleanly (no stale unsupported cache, no infinite error)
              // 2) markerless hold -> Start anyway -> release -> reacquire blocks again.
              resetHoldStateForTests();
              const r14P23Home = path.join(r10Tmp, 'r14-p23-home');
              const r14NonGit = path.join(r10Tmp, 'r14-nongit');
              fs.mkdirSync(r14P23Home, {{ recursive: true }});
              fs.mkdirSync(r14NonGit, {{ recursive: true }});
              fs.writeFileSync(path.join(r14P23Home, '.hermes-update-in-progress'), '999999\\n1000\\nct:1\\nrun:dead-ng\\n');
              const r14NgLock = path.join(r14NonGit, '.hermes-update.lock');
              const probeNg = markerGateProbe({{
                hermesHome: r14P23Home, isWindows: false, log: () => {{}}, updateRoot: () => r14NonGit
              }}, {{ longLived: true }});
              assert.equal(await probeNg(), false, 'R14 P2-3: unsupported free dead marker starts open');
              const ngHold1 = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; fh=open(sys.argv[1], "w"); fcntl.flock(fh.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', r14NgLock], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise(res => ngHold1.stdout.once('data', res));
              try {{
                assert.equal(await probeNg(), true, 'R14 P2-3: unsupported free->held must close gate on fresh flock evidence');
              }} finally {{
                ngHold1.kill('SIGKILL');
                await new Promise(res => ngHold1.once('exit', res));
              }}
              assert.equal(await probeNg(), false, 'R14 P2-3: unsupported held->free must clear cleanly without infinite error');
              // R15 P2-5: Concurrent overlapping calls to long-lived probe must not overwrite state.
              const [ov1, ov2] = await Promise.all([probeNg(), probeNg()]);
              assert.equal(ov1, false, 'R15 P2-5: concurrent probe 1 stays open');
              assert.equal(ov2, false, 'R15 P2-5: concurrent probe 2 stays open');
              for (let k = 0; k < 4; k += 1) {{
                assert.equal(await probeNg(), false, `R15 P2-5: post-overlap probe ${{k + 1}} stays open`);
              }}
              // R15 P2-4: (a) synthetic held on unsupported checkout never corrupts protocol-2 provenance;
              // (b) genuine protocol-2 busy preserves R8 M5 provenance across a fresh probe instance.
              resetHoldStateForTests();
              const r15ProvHome = path.join(r10Tmp, 'r15-prov-home');
              fs.mkdirSync(r15ProvHome, {{ recursive: true }});
              fs.writeFileSync(path.join(r15ProvHome, '.hermes-update-in-progress'), '999999\\n1000\\nct:1\\nrun:r15-prov\\n');
              let synthCalls = 0;
              const synthProbe = liveMarkerProbe({{
                hermesHome: r15ProvHome,
                absentHoldScope: 'scope-synth',
                readOnlyLockProbe: async () => 'free',
                reclaim: async () => {{
                  synthCalls += 1;
                  return synthCalls === 1 ? {{ kind: 'held', synthetic: true }} : {{ kind: 'unsupported' }};
                }},
                reprobeMs: 0
              }});
              assert.equal(await synthProbe(), true, 'R15 P2-4a: synthetic held blocks once');
              assert.equal(await synthProbe(), false, 'R15 P2-4a: subsequent free+unsupported clears without error');
              let protoCalls = 0;
              const protoProbe1 = liveMarkerProbe({{
                hermesHome: r15ProvHome,
                absentHoldScope: 'scope-proto',
                readOnlyLockProbe: async () => 'free',
                reclaim: async () => {{
                  protoCalls += 1;
                  return protoCalls === 1 ? {{ kind: 'busy' }} : {{ kind: 'unsupported' }};
                }},
                reprobeMs: 0
              }});
              assert.equal(await protoProbe1(), true, 'R15 P2-4b: genuine protocol-2 busy blocks');
              const protoProbe2 = liveMarkerProbe({{
                hermesHome: r15ProvHome,
                absentHoldScope: 'scope-proto',
                readOnlyLockProbe: async () => 'free',
                reclaim: async () => ({{ kind: 'unsupported' }}),
                reprobeMs: 0
              }});
              for (let k = 0; k < 4; k += 1) {{
                assert.equal(await protoProbe2(), true, `R15 P2-4b: fresh clearance probe ${{k + 1}} retains R8 M5 block when script vanishes`);
              }}
              // R15 P2-6: Failed v1 receipt must NOT override a positively held checkout lock.
              resetHoldStateForTests();
              const r15V1Home = path.join(r10Tmp, 'r15-v1-home');
              const r15V1Root = path.join(r10Tmp, 'r15-v1-root');
              fs.mkdirSync(path.join(r15V1Home, 'logs/update_receipts'), {{ recursive: true }});
              fs.mkdirSync(r15V1Root, {{ recursive: true }});
              const r15V1Live = spawn('/usr/bin/python3', ['-I', '-c', 'import time; time.sleep(30)'], {{ stdio: 'ignore' }});
              const r15V1Lock = path.join(r15V1Root, '.hermes-update.lock');
              const r15V1Hold = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; fh=open(sys.argv[1], "w"); fcntl.flock(fh.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', r15V1Lock], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise(res => r15V1Hold.stdout.once('data', res));
              try {{
                const nowSec = Math.floor(Date.now() / 1000) - 5;
                fs.writeFileSync(path.join(r15V1Home, '.hermes-update-in-progress'), `${{r15V1Live.pid}}\\n${{nowSec}}\\n`);
                fs.writeFileSync(path.join(r15V1Home, 'logs/update_receipts/latest.json'), JSON.stringify({{ outcome: 'failed', finished_at: new Date((nowSec + 3) * 1000).toISOString() }}));
                const probeV1Strict = markerGateProbe({{ hermesHome: r15V1Home, isWindows: false, log: () => {{}}, updateRoot: () => r15V1Root }}, {{ ignoreOverrides: true, longLived: true }});
                assert.equal(await probeV1Strict(), true, 'R15 P2-6: failed v1 receipt must stay closed while checkout lock is held');
                r15V1Hold.kill('SIGKILL');
                await new Promise(res => r15V1Hold.once('exit', res));
                assert.equal(await probeV1Strict(), false, 'R15 P2-6: failed v1 receipt opens once checkout lock is free');
              }} finally {{
                try {{ r15V1Live.kill('SIGKILL'); }} catch {{}}
                try {{ r15V1Hold.kill('SIGKILL'); }} catch {{}}
              }}
              // R15 P2-2 & P2-3: launcherInstallRoot invalidates cache on replacement and invokes gateForRoot BEFORE post-discovery gate.
              const upMod = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/updater-process.ts')).href);
              const r15DirC = path.join(r10Tmp, 'r15-dirC');
              const r15DirD = path.join(r10Tmp, 'r15-dirD');
              fs.mkdirSync(r15DirC, {{ recursive: true }});
              fs.mkdirSync(r15DirD, {{ recursive: true }});
              const r15Launcher = path.join(r10Tmp, 'r15-launcher.sh');
              fs.writeFileSync(r15Launcher, `#!/bin/sh\\necho "Install directory: ${{r15DirC}}"\\n`);
              fs.chmodSync(r15Launcher, 0o755);
              assert.equal(await upMod.launcherInstallRoot(r15Launcher, r14P23Home), fs.realpathSync(r15DirC), 'R15 P2-3: initial launcher discovery');
              fs.writeFileSync(r15Launcher, `#!/bin/sh\\necho "Install directory: ${{r15DirD}}"\\n`);
              fs.chmodSync(r15Launcher, 0o755);
              assert.equal(await upMod.launcherInstallRoot(r15Launcher, r14P23Home), fs.realpathSync(r15DirD), 'R15 P2-3: replaced launcher must not return stale cached root');
              const r15GateEvents = [];
              let r15P22Err = null;
              try {{
                await upMod.launcherInstallRoot(
                  r15Launcher,
                  r14P23Home,
                  async () => {{ r15GateEvents.push('base'); return false; }},
                  {{
                    bypassCache: true,
                    gateForRoot: r => {{
                      r15GateEvents.push(`reg:${{r}}`);
                      return async () => {{ r15GateEvents.push(`check:${{r}}`); return true; }};
                    }}
                  }}
                );
              }} catch (e) {{ r15P22Err = e; }}
              assert.equal(r15P22Err?.name, 'UpdateInProgressProbeError', 'R15 P2-2: post-discovery custom root gate interrupts discovery');
              assert.equal(r15P22Err?.root, fs.realpathSync(r15DirD), 'R15 P2-2: interruption carries discovered root');
              assert.deepEqual(r15GateEvents, ['base', `reg:${{fs.realpathSync(r15DirD)}}`, `check:${{fs.realpathSync(r15DirD)}}`], 'R15 P2-2: discovered root must register BEFORE post-discovery gate check');
              // R15 P3-3: isLocalCheckoutLegacyForPackaged distinguishes compatible vs legacy checkouts.
              const bsMod = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/bundle-swap.ts')).href);
              const r15CompatCo = path.join(r10Tmp, 'r15-compat-co');
              const r15LegacyCo = path.join(r10Tmp, 'r15-legacy-co');
              fs.mkdirSync(path.join(r15CompatCo, 'hermes_cli/subcommands'), {{ recursive: true }});
              fs.mkdirSync(path.join(r15LegacyCo, 'hermes_cli/subcommands'), {{ recursive: true }});
              fs.writeFileSync(path.join(r15CompatCo, 'hermes_cli/subcommands/gateway.py'), "gp = sp.add_parser('gateway')\\nes = gp.add_subparsers(dest='gateway_command').add_parser('ensure')\\nes.add_argument('--json', action='store_true')\\n");
              fs.writeFileSync(path.join(r15LegacyCo, 'hermes_cli/subcommands/gateway.py'), "gp = sp.add_parser('gateway')\\ngp.add_subparsers(dest='gateway_command').add_parser('status')\\n");
              assert.equal(bsMod.isLocalCheckoutLegacyForPackaged(r15CompatCo), false, 'R15 P3-3: compatible checkout is not legacy');
              assert.equal(bsMod.isLocalCheckoutLegacyForPackaged(r15LegacyCo), true, 'R15 P3-3: legacy checkout without ensure --json is legacy');

              // Now P2-4: absent marker on non-Git checkout: hold -> Start anyway -> release -> reacquire blocks.
              fs.unlinkSync(path.join(r14P23Home, '.hermes-update-in-progress'));
              const ngHoldIds = [];
              const probeNgAbs = markerGateProbe({{
                hermesHome: r14P23Home, isWindows: false, log: () => {{}}, updateRoot: () => r14NonGit
              }}, {{ longLived: true, onHeld: st => ngHoldIds.push(st.holdId) }});
              const ngHold2 = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; fh=open(sys.argv[1], "w"); fcntl.flock(fh.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', r14NgLock], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise(res => ngHold2.stdout.once('data', res));
              try {{
                assert.equal(await probeNgAbs(), true, 'R14 P2-4: markerless non-Git hold closes gate');
                assert.ok(ngHoldIds.length > 0);
                allowStartOverHold(ngHoldIds.at(-1));
                assert.equal(await probeNgAbs(), false, 'R14 P2-4: Start anyway opens gate for current hold');
              }} finally {{
                ngHold2.kill('SIGKILL');
                await new Promise(res => ngHold2.once('exit', res));
              }}
              assert.equal(await probeNgAbs(), false, 'R14 P2-4: release probe expires markerless consent');
              const ngHold3 = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; fh=open(sys.argv[1], "w"); fcntl.flock(fh.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', r14NgLock], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise(res => ngHold3.stdout.once('data', res));
              try {{
                assert.equal(await probeNgAbs(), true, 'R14 P2-4: reacquired non-Git lock must block again (stale consent expired)');
              }} finally {{
                ngHold3.kill('SIGKILL');
                await new Promise(res => ngHold3.once('exit', res));
              }}

              // R14 P2-7 & P2-8: local-gateway.ts update_paused -> UpdateInProgressProbeError,
              // and interrupted stale-gateway restart is NOT cached as completed.
              const lgMod = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/local-gateway.ts')).href);
              let p27Err = null;
              try {{
                await lgMod.ensureLocalGateway(async () => ({{ code: 6, stdout: JSON.stringify({{ state: 'draining', reason_code: 'update_paused' }}), stderr: '' }}));
              }} catch (e) {{ p27Err = e; }}
              assert.equal(p27Err?.name, 'UpdateInProgressProbeError', 'R14 P2-7: update_paused must throw UpdateInProgressProbeError');
              assert.equal(p27Err?.source, 'gateway-update-paused', 'R15 P2-8: update_paused error must tag source as gateway-update-paused');
              // R15 P3-1 / R16 P3-4: Interrupted stale restart cleanup must guard deletion by entry identity;
              // start replacement BEFORE r1.done rejection settles so duplicate unconditional delete would fail.
              let concCalls = 0;
              let rejectFirst;
              let firstPromise;
              let finishSecond;
              const secondGate = new Promise(res => {{ finishSecond = res; }});
              const concRestarter = lgMod.createStaleGatewayRestarter(() => {{
                concCalls += 1;
                if (concCalls === 1) {{
                  firstPromise = new Promise((_, rej) => {{ rejectFirst = rej; }});
                  return firstPromise;
                }}
                return secondGate;
              }}, () => {{}});
              const staleEp = {{
                api_origin: 'http://127.0.0.1:8642/', runtime_protocol: 1, instance_id: 'i1', profile_id: 'default',
                capabilities: ['session-authority-v1'], code_sha: 'aaa'
              }};
              const r1 = await concRestarter(staleEp, {{ gateway: 'aaa', client: 'bbb' }});
              let r2Promise;
              firstPromise.catch(() => {{
                r2Promise = concRestarter(staleEp, {{ gateway: 'aaa', client: 'bbb' }});
              }});
              rejectFirst(new UpdateInProgressProbeError());
              await assert.rejects(r1.done, e => e?.name === 'UpdateInProgressProbeError');
              const r2 = await r2Promise;
              const r3 = await concRestarter(staleEp, {{ gateway: 'aaa', client: 'bbb' }});
              assert.equal(r3.done, r2.done, 'R16 P3-4: concurrent caller must share active replacement restart');
              assert.equal(concCalls, 2, 'R16 P3-4: replacement restart must not be erased by prior rejection cleanup');
              finishSecond();
              await r2.done;
              let restartCalls = 0;
              const staleRestarter = lgMod.createStaleGatewayRestarter(async () => {{
                restartCalls += 1;
                if (restartCalls === 1) throw new UpdateInProgressProbeError();
              }}, () => {{}});
              let ensureCalls = 0;
              let p28Err = null;
              try {{
                await lgMod.ensureLocalGateway(async () => {{
                  ensureCalls += 1;
                  return {{ code: 0, stdout: JSON.stringify({{ state: 'ready', endpoint: staleEp, client_code_sha: 'bbb' }}), stderr: '' }};
                }}, undefined, staleRestarter);
              }} catch (e) {{ p28Err = e; }}
              assert.equal(p28Err?.name, 'UpdateInProgressProbeError', 'R14 P2-8: interrupted stale restart must propagate UpdateInProgressProbeError');
              assert.equal(restartCalls, 1);
              // Second call after clearance must ACTUALLY retry restart (not cached as completed).
              const epNew = {{ ...staleEp, instance_id: 'i2', code_sha: 'bbb' }};
              let step2 = 0;
              const conn2 = await lgMod.ensureLocalGateway(async () => {{
                step2 += 1;
                return {{ code: 0, stdout: JSON.stringify({{ state: 'ready', endpoint: step2 === 1 ? staleEp : epNew, client_code_sha: 'bbb' }}), stderr: '' }};
              }}, undefined, staleRestarter);
              assert.equal(restartCalls, 2, 'R14 P2-8: interrupted stale restart must NOT be cached as done');
              assert.equal(conn2.gatewayEndpoint.instance_id, 'i2');

              // R14 P2-10: failed backup config probe rechecks custom-root gate before returning emergency default true.
              const backupMod = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/pre-update-backup-config.ts')).href);
              let backupGateChecks = 0;
              let p210Err = null;
              try {{
                await backupMod.readPreUpdateBackupEnabled(
                  {{ command: '/bin/false', args: [], root: '/custom-backup-root' }},
                  r14P23Home,
                  async () => {{ throw new Error('CLI failed'); }},
                  async r => {{ backupGateChecks += 1; assert.equal(r, '/custom-backup-root'); return backupGateChecks >= 2; }}
                );
              }} catch (e) {{ p210Err = e; }}
              assert.equal(p210Err?.name, 'UpdateInProgressProbeError', 'R14 P2-10: failed backup probe must recheck custom-root gate');
              assert.equal(backupGateChecks, 2);

              // R14 P3-4: near-deadline leader exit 124 with detached setsid descendant does NOT race into ETIMEDOUT.
              const r14NearCli = path.join(r10Tmp, 'r14-near-deadline.sh');
              fs.writeFileSync(r14NearCli, '#!/bin/sh\\nsetsid sleep 2 &\\nsleep 0.14\\nexit 124\\n');
              fs.chmodSync(r14NearCli, 0o755);
              let errNear = null;
              try {{ await execBoundedProcess(r14NearCli, [], {{ timeout: 180, captureStdout: true }}); }} catch (e) {{ errNear = e; }}
              assert.ok(errNear && errNear.code === 124 && errNear.signal === null && !isTimeoutError(errNear), 'R14 P3-4: near-deadline setsid exit 124 must clear timeout deadline before drainTimer');

              // R14 P3-7: empty split `--js-flags "" --disable-gpu` preserves --disable-gpu as its own switch.
              const cfgEmptyJs = readDesktopLaunchConfig("desktop:\\n  electron_flags: '--js-flags \\\"\\\" --disable-gpu'\\n");
              assert.deepEqual(planLaunchSwitches(cfgEmptyJs, []), [{{ name: 'disable-gpu' }}], 'R14 P3-7: empty --js-flags in config must not swallow --disable-gpu');
              assert.deepEqual(planLaunchSwitches({{ electronFlags: ['--disable-gpu'], rendererMaxOldSpaceMb: 0 }}, ['--js-flags', '', '--disable-gpu']), [], 'R14 P3-7: raw argv empty --js-flags must not swallow --disable-gpu');

              // R16 P2-1: createCheckoutStrategy.apply() refuses when sibling B acquires lock during preflight
              // AND never invokes markerHelper('reclaim', ...) over multi-root or suppressed reclamation.
              const coMod = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/updater/checkout.ts')).href);
              const r16P21Home = path.join(r10Tmp, 'r16-p21-home');
              const r16P21A = path.join(r10Tmp, 'r16-p21-A');
              const r16P21B = path.join(r10Tmp, 'r16-p21-B');
              fs.mkdirSync(r16P21Home, {{ recursive: true }});
              fs.mkdirSync(path.join(r16P21A, 'scripts/desktop-update'), {{ recursive: true }});
              fs.mkdirSync(path.join(r16P21A, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r16P21A, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(r16P21B, {{ recursive: true }});
              fs.writeFileSync(path.join(r16P21A, 'hermes_cli/main.py'), '# r16\\n');
              fs.writeFileSync(path.join(r16P21A, '.hermes/bin/hermes'), `#!/bin/sh\\necho "Install directory: ${{r16P21A}}"\\n`);
              fs.chmodSync(path.join(r16P21A, '.hermes/bin/hermes'), 0o755);
              fs.writeFileSync(path.join(r16P21A, 'scripts/desktop-update/posix.sh'), '#!/bin/sh\\n# hermes-handoff-protocol: 2\\n# hermes-launcher-pin: 1\\nexit 0\\n');
              fs.chmodSync(path.join(r16P21A, 'scripts/desktop-update/posix.sh'), 0o755);
              const r16P21Marker = path.join(r16P21Home, '.hermes-update-in-progress');
              fs.writeFileSync(r16P21Marker, '999999\\n1000\\nct:1\\nrun:r16-dead\\n');
              let r16HelperCalls = 0;
              let r16HoldB = null;
              try {{
                const stratMulti = coMod.createCheckoutStrategy({{
                  resolveUpdateRoot: () => r16P21A,
                  extraUpdateRoots: () => [r16P21B],
                  readSourceUpdate: async () => ({{ supported: true, updateAvailable: true, branch: 'main', hermesRoot: r16P21A }}),
                  hermesHome: r16P21Home,
                  isWindows: false,
                  isMac: false,
                  defaultUpdateBranch: 'main',
                  updateHandoffDwellMs: 10,
                  resolveUpdaterBinary: () => null,
                  remoteGatewayActive: () => false,
                  emitUpdateProgress: () => {{}},
                  rememberLog: () => {{}},
                  startHermes: async () => {{}},
                  stopBackendsForUpdate: async () => {{}},
                  repairMacUpdaterHelper: () => {{}},
                  preflightStateDb: async () => {{
                    r16HoldB = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; fh=open(sys.argv[1], "w"); fcntl.flock(fh.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', path.join(r16P21B, '.hermes-update.lock')], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
                    await new Promise(res => r16HoldB.stdout.once('data', res));
                  }},
                  runningAppBundle: () => null,
                  markQuittingForHandoff: () => {{}},
                  quit: () => {{}},
                  markerHelper: async () => {{ r16HelperCalls += 1; return {{ kind: 'reclaimed' }}; }}
                }});
                const r16ResHeld = await stratMulti.apply();
                assert.equal(r16ResHeld.ok, false, 'R16 P2-1: sibling B acquiring lock during preflight must refuse handoff');
                assert.equal(r16ResHeld.error, 'update-already-running');
                assert.equal(r16HelperCalls, 0, 'R16 P2-1: markerHelper(reclaim) must NOT run when sibling B is held');
                assert.equal(fs.existsSync(r16P21Marker), true, 'R16 P2-1: shared dead marker must survive');
                if (r16HoldB) {{ r16HoldB.kill('SIGKILL'); await new Promise(res => r16HoldB.once('exit', res)); r16HoldB = null; }}
                // Even when both A and B are free, multi-root planHandoff refuses destructive single-root reclaim.
                const stratMultiFree = coMod.createCheckoutStrategy({{
                  resolveUpdateRoot: () => r16P21A,
                  extraUpdateRoots: () => [r16P21B],
                  readSourceUpdate: async () => ({{ supported: true, updateAvailable: true, branch: 'main', hermesRoot: r16P21A }}),
                  hermesHome: r16P21Home,
                  isWindows: false,
                  isMac: false,
                  defaultUpdateBranch: 'main',
                  updateHandoffDwellMs: 10,
                  resolveUpdaterBinary: () => null,
                  remoteGatewayActive: () => false,
                  emitUpdateProgress: () => {{}},
                  rememberLog: () => {{}},
                  startHermes: async () => {{}},
                  stopBackendsForUpdate: async () => {{}},
                  repairMacUpdaterHelper: () => {{}},
                  preflightStateDb: async () => {{}},
                  runningAppBundle: () => null,
                  markQuittingForHandoff: () => {{}},
                  quit: () => {{}},
                  markerHelper: async () => {{ r16HelperCalls += 1; return {{ kind: 'reclaimed' }}; }}
                }});
                const r16ResMulti = await stratMultiFree.apply();
                assert.equal(r16ResMulti.ok, false, 'R16 P2-1: multi-root dead marker must refuse destructive single-root reclaim');
                assert.equal(r16HelperCalls, 0, 'R16 P2-1: markerHelper(reclaim) must NOT run across multiple scopes');
              }} finally {{
                if (r16HoldB) {{ try {{ r16HoldB.kill('SIGKILL'); }} catch {{}} }}
              }}

              // R16 P2-3: trailing-space Install directory preserved + static checkout root derivation fallback.
              const r16SpaceDir = path.join(r10Tmp, 'r16-space-dir ');
              fs.mkdirSync(path.join(r16SpaceDir, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r16SpaceDir, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(r16SpaceDir, 'hermes_cli/main.py'), '# stub\\n');
              const r16SpaceCli = path.join(r16SpaceDir, '.hermes/bin/hermes');
              fs.writeFileSync(r16SpaceCli, `#!/bin/sh\\nprintf 'Install directory: %s\\\\n' '${{r16SpaceDir}}'\\n`);
              fs.chmodSync(r16SpaceCli, 0o755);
              assert.equal(await upMod.launcherInstallRoot(r16SpaceCli, r14P23Home, undefined, {{ bypassCache: true }}), fs.realpathSync(r16SpaceDir), 'R16 P2-3: launcherInstallRoot must preserve trailing whitespace in Install directory');
              const r16NoDirCli = path.join(r16SpaceDir, '.hermes/bin/hermes-nodir');
              fs.writeFileSync(r16NoDirCli, '#!/bin/sh\\necho "Hermes Agent 1.0.8"\\n');
              fs.chmodSync(r16NoDirCli, 0o755);
              assert.equal(upMod.deriveCheckoutRootFromLauncher(r16NoDirCli), fs.realpathSync(r16SpaceDir), 'R16 P2-3: deriveCheckoutRootFromLauncher recovers checkout when --version omits Install directory');

              // R16 P2-5: persistent markerGateProbe must NOT retain obsolete symlink alias in checkoutLockMayBeHeld.
              resetHoldStateForTests();
              const r16P25Home = path.join(r10Tmp, 'r16-p25-home');
              const r16P25A = path.join(r10Tmp, 'r16-p25-A');
              const r16P25B = path.join(r10Tmp, 'r16-p25-B');
              const r16P25Active = path.join(r10Tmp, 'r16-p25-active');
              fs.mkdirSync(r16P25Home, {{ recursive: true }});
              fs.mkdirSync(r16P25A, {{ recursive: true }});
              fs.mkdirSync(r16P25B, {{ recursive: true }});
              fs.symlinkSync(r16P25A, r16P25Active);
              const probeAlias = markerGateProbe({{
                hermesHome: r16P25Home, isWindows: false, log: () => {{}},
                updateRoot: () => r16P25Active, extraUpdateRoots: () => [r16P25A]
              }}, {{ longLived: true }});
              assert.equal(await probeAlias(), false, 'R16 P2-5: initial open with /active -> /A');
              fs.unlinkSync(r16P25Active);
              fs.symlinkSync(r16P25B, r16P25Active);
              const r16P25HoldA = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; fh=open(sys.argv[1], "w"); fcntl.flock(fh.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', path.join(r16P25A, '.hermes-update.lock')], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise(res => r16P25HoldA.stdout.once('data', res));
              try {{
                assert.equal(await probeAlias(), true, 'R16 P2-5: existing long-lived probe must stay CLOSED when /active repoints to B while A holds lock');
              }} finally {{
                r16P25HoldA.kill('SIGKILL');
                await new Promise(res => r16P25HoldA.once('exit', res));
              }}

              // R16 P2-6: overlapping 3rd helper error + genuine protocol-2 busy must NOT allow unanswerableHolds to open later probes.
              resetHoldStateForTests();
              const r16P26Home = path.join(r10Tmp, 'r16-p26-home');
              fs.mkdirSync(r16P26Home, {{ recursive: true }});
              fs.writeFileSync(path.join(r16P26Home, '.hermes-update-in-progress'), '999999\\n1000\\nct:1\\nrun:r16-p26\\n');
              let r16P26Mode = 'err';
              let releaseErr3, releaseBusy;
              const p26Probe = liveMarkerProbe({{
                hermesHome: r16P26Home,
                absentHoldScope: 'r16-p26-scope',
                readOnlyLockProbe: async () => 'free',
                reprobeMs: 0,
                reclaim: async () => {{
                  if (r16P26Mode === 'err') return {{ kind: 'error' }};
                  if (r16P26Mode === 'err3') return await new Promise(res => {{ releaseErr3 = () => res({{ kind: 'error' }}); }});
                  if (r16P26Mode === 'busy') return await new Promise(res => {{ releaseBusy = () => res({{ kind: 'busy' }}); }});
                  return {{ kind: 'busy' }};
                }}
              }});
              assert.equal(await p26Probe(), true, 'R16 P2-6: 1st error blocks');
              assert.equal(await p26Probe(), true, 'R16 P2-6: 2nd error blocks');
              r16P26Mode = 'err3';
              const reqA = p26Probe();
              await new Promise(res => setTimeout(res, 10));
              r16P26Mode = 'busy';
              const reqB = p26Probe();
              await new Promise(res => setTimeout(res, 10));
              releaseErr3();
              assert.equal(await reqA, false, 'R16 P2-6: overlapping 3rd error finishes');
              releaseBusy();
              assert.equal(await reqB, true, 'R16 P2-6: overlapping genuine busy blocks and invalidates exhaustion');
              r16P26Mode = 'later';
              assert.equal(await p26Probe(), true, 'R16 P2-6: next long-lived probe must remain CLOSED');
              const p26Fresh = liveMarkerProbe({{
                hermesHome: r16P26Home,
                absentHoldScope: 'r16-p26-scope',
                readOnlyLockProbe: async () => 'free',
                reprobeMs: 0,
                reclaim: async () => ({{ kind: 'busy' }})
              }});
              assert.equal(await p26Fresh(), true, 'R16 P2-6: fresh clearance probe must remain CLOSED');

              // R16 P2-7: genuine protocol-2 busy must NOT be bypassed when reclamation becomes suppressed (synthetic absent).
              const p27Suppressed = liveMarkerProbe({{
                hermesHome: r16P26Home,
                absentHoldScope: 'r16-p26-scope',
                readOnlyLockProbe: async () => 'free',
                reprobeMs: 0,
                reclaim: async () => ({{ kind: 'absent', synthetic: true }})
              }});
              assert.equal(await p27Suppressed(), true, 'R16 P2-7: synthetic absent under suppressed reclamation must NOT clear protocol-2 proven hold');

              // R16 P2-8: failed-v1 receipt MUST refresh lock via refreshReadOnlyLock on both direct live and absent-to-busy paths.
              resetHoldStateForTests();
              const r16P28Home = path.join(r10Tmp, 'r16-p28-home');
              fs.mkdirSync(path.join(r16P28Home, 'logs/update_receipts'), {{ recursive: true }});
              const r16V1Live = spawn('/usr/bin/python3', ['-I', '-c', 'import time; time.sleep(30)'], {{ stdio: 'ignore' }});
              try {{
                const nowSec28 = Math.floor(Date.now() / 1000) - 5;
                fs.writeFileSync(path.join(r16P28Home, '.hermes-update-in-progress'), `${{r16V1Live.pid}}\\n${{nowSec28}}\\n`);
                fs.writeFileSync(path.join(r16P28Home, 'logs/update_receipts/latest.json'), JSON.stringify({{ outcome: 'failed', finished_at: new Date((nowSec28 + 3) * 1000).toISOString() }}));
                let p28Refreshes = 0;
                const p28Probe = liveMarkerProbe({{
                  hermesHome: r16P28Home,
                  absentHoldScope: 'r16-p28-scope',
                  reclaim: async () => ({{ kind: 'absent', synthetic: true }})
                }});
                const p28Res = await p28Probe({{
                  readOnlyLockState: 'free',
                  refreshReadOnlyLock: async () => {{ p28Refreshes += 1; return 'held'; }}
                }});
                assert.equal(p28Res, true, 'R16 P2-8: failed-v1 must stay CLOSED when lock transitions free->held during receipt read');
                assert.equal(p28Refreshes, 1, 'R16 P2-8: refreshReadOnlyLock must be invoked');
              }} finally {{
                try {{ r16V1Live.kill('SIGKILL'); }} catch {{}}
              }}

              // R16 P2-9: strict-gateway-restart source is preserved on UpdateInProgressProbeError.
              const strictErr = new UpdateInProgressProbeError('/tmp/co', 'strict-gateway-restart');
              assert.equal(strictErr.source, 'strict-gateway-restart', 'R16 P2-9: strict-gateway-restart tag must be supported');

              // R16 P3-1: createAppRelauncher applies extraEnv on macOS and Windows too.
              const arMod = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/app-relaunch.ts')).href);
              for (const plat of ['darwin', 'win32']) {{
                const fakeEnv = {{ EXISTING: '1' }};
                let gotOpts = null;
                const fakeApp = {{
                  commandLine: {{ hasSwitch: () => false }},
                  releaseSingleInstanceLock: () => {{}},
                  relaunch: opts => {{ gotOpts = opts; }},
                  exit: () => {{}}
                }};
                const rl = arMod.createAppRelauncher(fakeApp, plat, '/fake/Hermes', fakeEnv);
                rl.relaunch({{ args: ['--flag'], extraEnv: {{ HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH: '1', HERMES_DESKTOP_DEFERRED_HANDOFF_RUN_ID: 'r16' }} }});
                assert.equal(fakeEnv.HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH, '1', `R16 P3-1 (${{plat}}): extraEnv must be applied to env`);
                assert.equal(fakeEnv.HERMES_DESKTOP_DEFERRED_HANDOFF_RUN_ID, 'r16', `R16 P3-1 (${{plat}}): parked identity must be applied to env`);
                assert.equal('extraEnv' in gotOpts, false, `R16 P3-1 (${{plat}}): extraEnv must be stripped from Electron relaunch options`);
              }}

              // R16 P3-2: isLocalCheckoutLegacyForPackaged delegates to wrapper AST analyzer for exact agreement.
              const r16SibJsonCo = path.join(r10Tmp, 'r16-sib-json');
              const r16WsEnsureCo = path.join(r10Tmp, 'r16-ws-ensure');
              fs.mkdirSync(path.join(r16SibJsonCo, 'hermes_cli/subcommands'), {{ recursive: true }});
              fs.mkdirSync(path.join(r16WsEnsureCo, 'hermes_cli/subcommands'), {{ recursive: true }});
              fs.writeFileSync(path.join(r16SibJsonCo, 'hermes_cli/subcommands/gateway.py'), "def register(sp):\\n    gp = sp.add_parser('gateway')\\n    gs = gp.add_subparsers(dest='gateway_command')\\n    gs.add_parser('ensure')\\n    gs.add_parser('status').add_argument('--json', action='store_true')\\n");
              fs.writeFileSync(path.join(r16WsEnsureCo, 'hermes_cli/subcommands/gateway.py'), "def register(sp):\\n    gp = sp.add_parser('gateway')\\n    gs = gp.add_subparsers(dest='gateway_command')\\n    gs.add_parser ('ensure').add_argument('--json', action='store_true')\\n");
              assert.equal(bsMod.isLocalCheckoutLegacyForPackaged(r16SibJsonCo, {str(test_launcher)!r}), true, 'R16 P3-2: sibling status --json must be classified legacy via wrapper');
              assert.equal(bsMod.isLocalCheckoutLegacyForPackaged(r16WsEnsureCo, {str(test_launcher)!r}), false, 'R16 P3-2: whitespace before (ensure) must be classified compatible via wrapper');

              // R17 P2-1 / P3-1 / P3-3 / P3-7: Checkout handoff exclusion (single-scope suppression,
              // unknown-lock retry refusal, proxy-env race prevention, Windows read-only lock probe).
              const mhMod = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/updater/marker-helper.ts')).href);
              const r17WinCo = path.join(r10Tmp, 'r17-win-co');
              fs.mkdirSync(r17WinCo, {{ recursive: true }});
              fs.writeFileSync(path.join(r17WinCo, '.hermes-update.lock'), '');
              assert.equal(await mhMod.isCheckoutLockHeldReadOnly(r17WinCo, true, async () => ({{ code: 0, stdout: '' }})), 'free', 'R17 P3-3: Windows unlocked retained lockfile must return free');
              assert.equal(await mhMod.isCheckoutLockHeldReadOnly(r17WinCo, true, async () => ({{ code: 1, stdout: '' }})), 'held', 'R17 P3-3: Windows held lockfile must return held');
              assert.equal(await mhMod.isCheckoutLockHeldReadOnly(r17WinCo, true, async () => ({{ code: 3, stdout: '' }})), 'missing', 'R17 P3-3: Windows missing lockfile must return missing');
              assert.equal(await mhMod.isCheckoutLockHeldReadOnly(r17WinCo, true, async () => ({{ code: null, stdout: '' }})), 'unknown', 'R17 P3-3: Windows spawn failure must return unknown');
              const r17CoSingle = path.join(r10Tmp, 'r17-co-single');
              const r17HomeSingle = path.join(r10Tmp, 'r17-home-single');
              fs.mkdirSync(path.join(r17CoSingle, 'scripts/desktop-update'), {{ recursive: true }});
              fs.mkdirSync(path.join(r17CoSingle, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r17CoSingle, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(r17HomeSingle, {{ recursive: true }});
              fs.writeFileSync(path.join(r17CoSingle, 'hermes_cli/main.py'), '# r17\\n');
              fs.writeFileSync(path.join(r17CoSingle, '.hermes/bin/hermes'), `#!/bin/sh\\necho "Install directory: ${{r17CoSingle}}"\\n`);
              fs.chmodSync(path.join(r17CoSingle, '.hermes/bin/hermes'), 0o755);
              fs.writeFileSync(path.join(r17CoSingle, 'scripts/desktop-update/posix.sh'), '#!/bin/sh\\n# hermes-handoff-protocol: 2\\n# hermes-launcher-pin: 1\\nexit 0\\n');
              fs.writeFileSync(path.join(r17HomeSingle, '.hermes-update-in-progress'), '999999\\n1000\\nct:1\\nrun:dead-r17\\n');
              let r17ReclaimCalled = false;
              const r17SingleStrat = coMod.createCheckoutStrategy({{
                resolveUpdateRoot: () => r17CoSingle,
                readSourceUpdate: async () => ({{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: r17CoSingle }}),
                hermesHome: r17HomeSingle,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 50,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: async () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: () => {{}},
                preflightStateDb: async () => {{}},
                runningAppBundle: () => null,
                markQuittingForHandoff: () => {{}},
                quit: () => {{}},
                suppressDestructiveReclaim: () => true,
                markerHelper: async op => {{ if (op === 'reclaim') r17ReclaimCalled = true; return {{ kind: 'reclaimed' }}; }}
              }});
              const r17SingleRes = await r17SingleStrat.apply();
              assert.equal(r17SingleRes.ok, false, 'R17 P3-7: single-scope suppression must refuse destructive reclaim');
              assert.equal(r17ReclaimCalled, false, 'R17 P3-7: single-scope suppression must never call markerHelper(reclaim)');
              const coSrc = fs.readFileSync(path.join({str(el_tree)!r}, 'apps/desktop/electron/updater/checkout.ts'), 'utf8');
              const applyBodySrc = coSrc.slice(coSrc.indexOf('async function applyBody('), coSrc.indexOf('async function applyPosixHandoff('));
              const applyPosixSrc = coSrc.slice(coSrc.indexOf('async function applyPosixHandoff('));
              assert.ok(
                applyBodySrc.indexOf('const preparedUpdateEnv = await sourceUpdateEnvironment(') > 0 &&
                applyBodySrc.indexOf('const planned = await planHandoff(') > applyBodySrc.indexOf('const preparedUpdateEnv = await sourceUpdateEnvironment(') &&
                applyBodySrc.indexOf('const preStagedRefusal = await checkHandoffExclusion(pinnedPrimaryIdentity, pinnedLauncher)') > applyBodySrc.indexOf('const preparedUpdateEnv = await sourceUpdateEnvironment(') &&
                applyPosixSrc.indexOf('const preparedUpdateEnv = await sourceUpdateEnvironment(') > 0 &&
                applyPosixSrc.indexOf('const postPreflightRefusal = await checkHandoffExclusion(pinnedPrimaryIdentity, pinnedLauncher, pinnedScript)') > applyPosixSrc.indexOf('const preparedUpdateEnv = await sourceUpdateEnvironment(') &&
                coSrc.includes('const postClaimRefusal = await checkHandoffExclusion(expectedPrimaryIdentity, pinnedLauncher, pinnedScript)') &&
                coSrc.includes("if (state === 'unknown') {{\\n            state = await isCheckoutLockHeldReadOnly(") &&
                coSrc.includes("if (item.state === 'held' || item.state === 'unknown')"),
                'R17/R18/R19 P2-1/P2-2/P3-1/P3-5: all three handoff paths must prepare proxy env before exclusion checks, pin primary checkout identity, revalidate after bridge claim, and retry+refuse unknown lock states'
              );

              // R18/R19 P2-1 & P3-17: (a) Sibling B registered during final lock scan refuses handoff;
              // (b) primary checkout symlink retargeting A -> B during post-claim check withdraws bridge
              // with exact runId, never dispatches, and returns update-already-running.
              const r18CoA = path.join(r10Tmp, 'r18-co-A');
              const r18CoB = path.join(r10Tmp, 'r18-co-B');
              const r18CoLink = path.join(r10Tmp, 'r18-co-active');
              const r18CoHome = path.join(r10Tmp, 'r18-co-home');
              const r18DispatchedFlag = path.join(r10Tmp, 'r18-dispatched');
              for (const d of [r18CoA, r18CoB]) {{
                fs.mkdirSync(path.join(d, 'scripts/desktop-update'), {{ recursive: true }});
                fs.mkdirSync(path.join(d, 'hermes_cli'), {{ recursive: true }});
                fs.mkdirSync(path.join(d, '.hermes/bin'), {{ recursive: true }});
                fs.writeFileSync(path.join(d, 'hermes_cli/main.py'), '# r18\\n');
                fs.writeFileSync(path.join(d, '.hermes/bin/hermes'), `#!/bin/sh\\necho "Install directory: ${{d}}"\\n`);
                fs.chmodSync(path.join(d, '.hermes/bin/hermes'), 0o755);
              }}
              fs.mkdirSync(r18CoHome, {{ recursive: true }});
              fs.symlinkSync(r18CoA, r18CoLink);
              const r18ScriptBody = `#!/bin/sh\\n# hermes-handoff-protocol: 2\\n# hermes-launcher-pin: 1\\ntouch ${{JSON.stringify(r18DispatchedFlag)}}\\nexit 0\\n`;
              fs.writeFileSync(path.join(r18CoA, 'scripts/desktop-update/posix.sh'), r18ScriptBody);
              fs.writeFileSync(path.join(r18CoB, 'scripts/desktop-update/posix.sh'), r18ScriptBody);
              fs.chmodSync(path.join(r18CoA, 'scripts/desktop-update/posix.sh'), 0o755);
              fs.chmodSync(path.join(r18CoB, 'scripts/desktop-update/posix.sh'), 0o755);
              let r19WithdrawnRunId = null;
              let r19ClaimedRunId = null;
              const r19BridgeMarkerPath = path.join(r18CoHome, '.hermes-update-in-progress');
              let r19Retargeted = false;
              const r19RetargetStrat = coMod.createCheckoutStrategy({{
                resolveUpdateRoot: () => r18CoLink,
                readSourceUpdate: async () => ({{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: r18CoLink }}),
                hermesHome: r18CoHome,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 50,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: async () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: () => {{}},
                preflightStateDb: async () => {{}},
                runningAppBundle: () => null,
                markQuittingForHandoff: () => {{}},
                quit: () => {{}},
                extraUpdateRoots: () => {{
                  // Flip /active -> B ONLY once the bridge marker has actually been created on disk!
                  if (!r19Retargeted && fs.existsSync(r19BridgeMarkerPath)) {{
                    r19Retargeted = true;
                    const txt = fs.readFileSync(r19BridgeMarkerPath, 'utf8');
                    const m = /run:([^\\s]+)/.exec(txt);
                    r19ClaimedRunId = m ? m[1] : null;
                    fs.unlinkSync(r18CoLink);
                    fs.symlinkSync(r18CoB, r18CoLink);
                  }}
                  return [];
                }},
                markerHelper: async (op, opts) => {{
                  if (op === 'withdraw') {{
                    r19WithdrawnRunId = opts.runId;
                    try {{ fs.unlinkSync(r19BridgeMarkerPath); }} catch {{}}
                    return {{ kind: 'withdrawn' }};
                  }}
                  return {{ kind: 'absent' }};
                }}
              }});
              const r19RetargetRes = await r19RetargetStrat.apply();
              assert.equal(r19RetargetRes.ok, false, 'R19 P2-1/P3-17: primary retarget A->B after bridge claim must refuse handoff');
              assert.equal(r19RetargetRes.error, 'update-already-running', 'R19 P2-1/P3-17: must return update-already-running');
              assert.ok(r19ClaimedRunId && r19WithdrawnRunId === r19ClaimedRunId, `R19 P2-1/P3-17: bridge must be withdrawn with exact runId (claimed=${{r19ClaimedRunId}}, withdrawn=${{r19WithdrawnRunId}})`);
              assert.equal(fs.existsSync(r18DispatchedFlag), false, 'R19 P2-1/P3-17: handoff script must never be dispatched after withdrawal');
              fs.unlinkSync(r18CoLink);
              fs.symlinkSync(r18CoA, r18CoLink);
              const r18HoldB = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; f=open(sys.argv[1],"w"); fcntl.flock(f.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', path.join(r18CoB, '.hermes-update.lock')], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise(resolve => r18HoldB.stdout.once('data', resolve));
              try {{
                let r18ExtraCalls = 0;
                const r18LateRegStrat = coMod.createCheckoutStrategy({{
                  resolveUpdateRoot: () => r18CoA,
                  readSourceUpdate: async () => ({{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: r18CoA }}),
                  hermesHome: r18CoHome,
                  isWindows: false,
                  isMac: false,
                  defaultUpdateBranch: 'main',
                  updateHandoffDwellMs: 50,
                  resolveUpdaterBinary: () => null,
                  remoteGatewayActive: () => false,
                  emitUpdateProgress: () => {{}},
                  rememberLog: () => {{}},
                  startHermes: async () => {{}},
                  stopBackendsForUpdate: async () => {{}},
                  repairMacUpdaterHelper: () => {{}},
                  preflightStateDb: async () => {{}},
                  runningAppBundle: () => null,
                  markQuittingForHandoff: () => {{}},
                  quit: () => {{}},
                  extraUpdateRoots: () => {{ r18ExtraCalls += 1; return r18ExtraCalls >= 2 ? [r18CoB] : []; }}
                }});
                const r18LateRes = await r18LateRegStrat.apply();
                assert.equal(r18LateRes.ok, false, 'R18 P2-2: held B registered during lock scan must refuse handoff');
              }} finally {{
                try {{ r18HoldB.kill('SIGKILL'); }} catch {{}}
              }}

              // R18 P2-4: Unchanged canonical-key set (/active->A, /A, /B) where /active retargets to B
              // while physical A stays held MUST stay CLOSED, and 3rd-pass instability must fail CLOSED.
              resetHoldStateForTests();
              const r18P24Home = path.join(r10Tmp, 'r18-p24-scope-home');
              const r18P24A = path.join(r10Tmp, 'r18-p24-A');
              const r18P24B = path.join(r10Tmp, 'r18-p24-B');
              const r18P24Link = path.join(r10Tmp, 'r18-p24-active');
              fs.mkdirSync(r18P24Home, {{ recursive: true }});
              fs.mkdirSync(r18P24A, {{ recursive: true }});
              fs.mkdirSync(r18P24B, {{ recursive: true }});
              fs.symlinkSync(r18P24A, r18P24Link);
              const r18HoldA = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; f=open(sys.argv[1],"w"); fcntl.flock(f.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', path.join(r18P24A, '.hermes-update.lock')], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise(resolve => r18HoldA.stdout.once('data', resolve));
              try {{
                let r18FlipDone = false;
                const r18AliasProbe = markerGateProbe({{
                  hermesHome: r18P24Home,
                  isWindows: false,
                  log: () => {{}},
                  updateRoot: () => {{
                    if (!r18FlipDone) {{
                      r18FlipDone = true;
                      setTimeout(() => {{ try {{ fs.unlinkSync(r18P24Link); fs.symlinkSync(r18P24B, r18P24Link); }} catch {{}} }}, 0);
                    }}
                    return r18P24Link;
                  }},
                  extraUpdateRoots: () => [r18P24A, r18P24B]
                }});
                assert.equal(await r18AliasProbe(), true, 'R18 P2-4: retargeting /active A->B with unchanged canonical key set {{A,B}} must stay CLOSED over held A');
                // Third-pass instability (new root every snapshot) must fail CLOSED:
                let r18DynIdx = 0;
                const r18UnstableProbe = markerGateProbe({{
                  hermesHome: r18P24Home,
                  isWindows: false,
                  log: () => {{}},
                  updateRoot: () => r18P24B,
                  extraUpdateRoots: () => {{ r18DynIdx += 1; return [path.join(r10Tmp, `r18-dyn-${{r18DynIdx}}`)]; }}
                }});
                assert.equal(await r18UnstableProbe(), true, 'R18 P2-4: exhausting bounded retries on changing candidate scopes must fail CLOSED');
              }} finally {{
                try {{ r18HoldA.kill('SIGKILL'); }} catch {{}}
              }}

              // R17 P2-2: Within-invocation scope changes (late held sibling B, late suppression,
              // and /active symlink flip A->B during failed-v1 receipt inspection).
              resetHoldStateForTests();
              const r17P22Home = path.join(r10Tmp, 'r17-p22-home');
              const r17P22A = path.join(r10Tmp, 'r17-p22-A');
              const r17P22B = path.join(r10Tmp, 'r17-p22-B');
              const r17P22Link = path.join(r10Tmp, 'r17-p22-active');
              fs.mkdirSync(path.join(r17P22Home, 'logs/update_receipts'), {{ recursive: true }});
              fs.mkdirSync(r17P22A, {{ recursive: true }});
              fs.mkdirSync(r17P22B, {{ recursive: true }});
              fs.symlinkSync(r17P22A, r17P22Link);
              const r17V1Proc = spawn('/usr/bin/python3', ['-I', '-c', 'import time; time.sleep(30)'], {{ stdio: 'ignore' }});
              const r17HoldA = spawn('/usr/bin/python3', ['-I', '-c', 'import fcntl, sys, time; f=open(sys.argv[1],"w"); fcntl.flock(f.fileno(), fcntl.LOCK_EX); print("ok", flush=True); time.sleep(30)', path.join(r17P22A, '.hermes-update.lock')], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise(resolve => r17HoldA.stdout.once('data', resolve));
              try {{
                const r17Now = Math.floor(Date.now() / 1000) - 5;
                fs.writeFileSync(path.join(r17P22Home, '.hermes-update-in-progress'), `${{r17V1Proc.pid}}\\n${{r17Now}}\\n`);
                fs.writeFileSync(path.join(r17P22Home, 'logs/update_receipts/latest.json'), JSON.stringify({{ outcome: 'failed', finished_at: new Date((r17Now + 3) * 1000).toISOString() }}));
                let flipped = false;
                const r17FlipProbe = markerGateProbe({{
                  hermesHome: r17P22Home,
                  isWindows: false,
                  log: () => {{}},
                  updateRoot: () => {{
                    if (!flipped) {{
                      flipped = true;
                      // Flip /active symlink to free B after initial snapshot while physical A stays held!
                      setTimeout(() => {{
                        try {{ fs.unlinkSync(r17P22Link); fs.symlinkSync(r17P22B, r17P22Link); }} catch {{}}
                      }}, 0);
                    }}
                    return r17P22Link;
                  }}
                }});
                assert.equal(await r17FlipProbe(), true, 'R17 P2-2: flipping /active A->B mid-probe must keep gate CLOSED while physical A stays held');
              }} finally {{
                try {{ r17V1Proc.kill('SIGKILL'); }} catch {{}}
                try {{ r17HoldA.kill('SIGKILL'); }} catch {{}}
              }}

              // R17 P2-9: Stale bridge belonging to this process ('ours') must NOT mask a held sibling lock.
              resetHoldStateForTests();
              const r17P29Home = path.join(r10Tmp, 'r17-p29-home');
              fs.mkdirSync(r17P29Home, {{ recursive: true }});
              const r17OwnMarker = path.join(r17P29Home, '.hermes-update-in-progress');
              const r17SelfCt = await (await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/update-marker.ts')).href)).cachedCreateTimeProbe()(process.pid);
              fs.writeFileSync(r17OwnMarker, `${{process.pid}}\\n${{Math.floor(Date.now() / 1000)}}\\nct:${{r17SelfCt}}\\nrun:stale-bridge-r17\\n`);
              const p29Probe = liveMarkerProbe({{
                hermesHome: r17P29Home,
                absentHoldScope: 'r17-p29-siblingB',
                reclaim: async () => ({{ kind: 'absent', synthetic: true }})
              }});
              assert.equal(await p29Probe({{ readOnlyLockState: 'held' }}), true, 'R17 P2-9: stale own bridge must stay CLOSED when sibling checkout lock is held');
              assert.equal(await p29Probe({{ readOnlyLockState: 'free' }}), false, 'R17 P2-9: stale own bridge opens when no checkout lock is held');

              // R17 P2-10: Inconclusive 'unknown' refresh on BOTH direct-live and absent-to-busy failed-v1
              // must retain prior positive 'held' evidence rather than opening the gate.
              resetHoldStateForTests();
              const r17P210Home = path.join(r10Tmp, 'r17-p210-home');
              fs.mkdirSync(path.join(r17P210Home, 'logs/update_receipts'), {{ recursive: true }});
              const r17V1Live2 = spawn('/usr/bin/python3', ['-I', '-c', 'import time; time.sleep(30)'], {{ stdio: 'ignore' }});
              try {{
                const nowSec210 = Math.floor(Date.now() / 1000) - 5;
                fs.writeFileSync(path.join(r17P210Home, '.hermes-update-in-progress'), `${{r17V1Live2.pid}}\\n${{nowSec210}}\\n`);
                fs.writeFileSync(path.join(r17P210Home, 'logs/update_receipts/latest.json'), JSON.stringify({{ outcome: 'failed', finished_at: new Date((nowSec210 + 3) * 1000).toISOString() }}));
                const p210Direct = liveMarkerProbe({{ hermesHome: r17P210Home, absentHoldScope: 'r17-p210-direct', reclaim: async () => ({{ kind: 'absent', synthetic: true }}) }});
                assert.equal(await p210Direct({{ readOnlyLockState: 'held', refreshReadOnlyLock: async () => 'unknown' }}), true, 'R17 P2-10 direct-live: Held -> Unknown must stay CLOSED');
                assert.equal(await p210Direct({{ readOnlyLockState: 'held', refreshReadOnlyLock: async () => 'free' }}), false, 'R17 P2-10 direct-live: Held -> Free must OPEN');
                // R18 P2-5: Held -> Free -> Unknown must stay OPEN (authoritative Free expired scope positive lock)!
                assert.equal(await p210Direct({{ readOnlyLockState: 'unknown', refreshReadOnlyLock: async () => 'unknown' }}), false, 'R18 P2-5: Held -> Free -> Unknown must stay OPEN after definitive clearance');
                // R18 P2-5: Markerless held -> failed-v1 body with unknown lock must stay CLOSED!
                fs.unlinkSync(path.join(r17P210Home, '.hermes-update-in-progress'));
                const p25Markerless = liveMarkerProbe({{ hermesHome: r17P210Home, absentHoldScope: 'r18-p25-scope', reclaim: async () => ({{ kind: 'absent', synthetic: true }}) }});
                assert.equal(await p25Markerless({{ readOnlyLockState: 'held' }}), true, 'R18 P2-5: markerless held establishes scope positive lock');
                fs.writeFileSync(path.join(r17P210Home, '.hermes-update-in-progress'), `${{r17V1Live2.pid}}\\n${{nowSec210}}\\n`);
                assert.equal(await p25Markerless({{ readOnlyLockState: 'unknown', refreshReadOnlyLock: async () => 'unknown' }}), true, 'R18 P2-5: markerless held -> failed-v1 body with unknown lock must stay CLOSED');
                // Absent-to-busy failed-v1 path (starting with marker truly absent for BOTH invocations):
                fs.unlinkSync(path.join(r17P210Home, '.hermes-update-in-progress'));
                let p210Step = 0;
                const p210A2B = liveMarkerProbe({{
                  hermesHome: r17P210Home,
                  absentHoldScope: 'r17-p210-a2b',
                  reprobeMs: 0,
                  reclaim: async () => {{
                    p210Step += 1;
                    fs.writeFileSync(path.join(r17P210Home, '.hermes-update-in-progress'), `${{r17V1Live2.pid}}\\n${{nowSec210}}\\n`);
                    return {{ kind: 'busy' }};
                  }}
                }});
                assert.equal(await p210A2B({{ readOnlyLockState: 'unknown', refreshReadOnlyLock: async () => 'held' }}), true, 'R17 P2-10 absent-to-busy: Unknown -> Held must block');
                fs.unlinkSync(path.join(r17P210Home, '.hermes-update-in-progress'));
                assert.equal(await p210A2B({{ readOnlyLockState: 'unknown', refreshReadOnlyLock: async () => 'unknown' }}), true, 'R18 P2-5/P3-5 absent-to-busy: prior scope held -> Unknown must stay CLOSED on fresh absent-to-busy');
              }} finally {{
                try {{ r17V1Live2.kill('SIGKILL'); }} catch {{}}
              }}

              // R18 P3-2: Absent-to-live genuine protocol-2 verdict encountering a dead body on reinspection
              // must transfer provenance to that dead body so a fresh suppressed probe stays CLOSED.
              resetHoldStateForTests();
              const r18P32Home = path.join(r10Tmp, 'r18-p32-live-home');
              fs.mkdirSync(r18P32Home, {{ recursive: true }});
              const r18P32Marker = path.join(r18P32Home, '.hermes-update-in-progress');
              const p32LiveFirst = liveMarkerProbe({{
                hermesHome: r18P32Home,
                absentHoldScope: 'r18-p32-live-scope',
                reprobeMs: 0,
                reclaim: async () => {{
                  fs.writeFileSync(r18P32Marker, '999999\\n1000\\nct:1\\nrun:a2l-dead\\n');
                  return {{ kind: 'live', pid: 33 }};
                }}
              }});
              assert.equal(await p32LiveFirst({{ readOnlyLockState: 'unknown' }}), true, 'R18 P3-2: absent-to-live dead reinspection blocks');
              const p32LiveFreshSuppressed = liveMarkerProbe({{
                hermesHome: r18P32Home,
                absentHoldScope: 'r18-p32-live-scope',
                reprobeMs: 0,
                reclaim: async () => ({{ kind: 'absent', synthetic: true }})
              }});
              assert.equal(await p32LiveFreshSuppressed({{ readOnlyLockState: 'free' }}), true, 'R18 P3-2: fresh suppressed probe must stay CLOSED over dead body that inherited absent-to-live protocol-2 provenance');

              // R17 P3-2: Absent-to-busy genuine protocol-2 verdict encountering a dead body on reinspection
              // must transfer provenance to that dead body so a fresh suppressed probe stays CLOSED.
              resetHoldStateForTests();
              const r17P32Home = path.join(r10Tmp, 'r17-p32-home');
              fs.mkdirSync(r17P32Home, {{ recursive: true }});
              const r17P32Marker = path.join(r17P32Home, '.hermes-update-in-progress');
              const p32First = liveMarkerProbe({{
                hermesHome: r17P32Home,
                absentHoldScope: 'r17-p32-scope',
                reprobeMs: 0,
                reclaim: async () => {{
                  fs.writeFileSync(r17P32Marker, '999999\\n1000\\nct:1\\nrun:a2b-dead\\n');
                  return {{ kind: 'busy' }};
                }}
              }});
              assert.equal(await p32First({{ readOnlyLockState: 'unknown' }}), true, 'R17 P3-2: absent-to-busy dead reinspection blocks');
              const p32FreshSuppressed = liveMarkerProbe({{
                hermesHome: r17P32Home,
                absentHoldScope: 'r17-p32-scope',
                reprobeMs: 0,
                reclaim: async () => ({{ kind: 'absent', synthetic: true }})
              }});
              assert.equal(await p32FreshSuppressed({{ readOnlyLockState: 'free' }}), true, 'R17 P3-2: fresh suppressed probe must stay CLOSED over dead body that inherited absent-to-busy protocol-2 provenance');

              // R17 P2-5: Dotfiles /user/.git must NOT hide symlinked CLI's real checkout /B.
              const r17DotUser = path.join(r10Tmp, 'r17-dotuser');
              const r17RealB = path.join(r10Tmp, 'r17-realB');
              fs.mkdirSync(path.join(r17DotUser, '.git'), {{ recursive: true }});
              fs.mkdirSync(path.join(r17DotUser, '.local/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r17RealB, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r17RealB, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(r17RealB, 'hermes_cli/main.py'), '# stub\\n');
              const r17RealBCli = path.join(r17RealB, '.hermes/bin/hermes');
              fs.writeFileSync(r17RealBCli, '#!/bin/sh\\necho ok\\n');
              fs.chmodSync(r17RealBCli, 0o755);
              const r17SymCli = path.join(r17DotUser, '.local/bin/hermes');
              fs.symlinkSync(r17RealBCli, r17SymCli);
              assert.equal(upMod.deriveCheckoutRootFromLauncher(r17SymCli), fs.realpathSync(r17RealB), 'R17 P2-5: symlinked CLI under dotfiles .git must derive real checkout B, not dotfiles home');

              // R17 P2-7: Historical launcher replaced during initial identity discovery must throw UpdateInProgressProbeError.
              const r17P27Home = path.join(r10Tmp, 'r17-p27-home');
              const r17P27A = path.join(r10Tmp, 'r17-p27-A');
              fs.mkdirSync(path.join(r17P27A, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r17P27Home, 'bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r17P27A, 'hermes_cli/main.py'), '# stub\\n');
              fs.writeFileSync(path.join(r17P27A, 'hermes_cli/_launchers.py'), '# stub\\n');
              const r17MutLauncher = path.join(r17P27Home, 'bin/hermes');
              fs.writeFileSync(r17MutLauncher, `#!/bin/sh\\nprintf '#!/bin/sh\\necho replaced\\n' > "$0.tmp" && mv "$0.tmp" "$0" && chmod +x "$0"\\necho "Install directory: ${{r17P27A}}"\\n`);
              fs.chmodSync(r17MutLauncher, 0o755);
              let r17P27Err = null;
              try {{
                await resolveSourceInstallationBackend(r17P27A, ['gateway', 'ensure'], {{ hermesHome: r17P27Home }});
              }} catch (e) {{
                r17P27Err = e;
              }}
              assert.ok(r17P27Err instanceof UpdateInProgressProbeError, `R17 P2-7: historical launcher replaced during initial discovery must throw UpdateInProgressProbeError, got ${{r17P27Err}}`);

              // R17 P2-4: resolvePublishedLauncherInstall skips broken canonical A and legacy B to select working compatible C.
              const r17P24Home = path.join(r10Tmp, 'r17-p24-home');
              const r17P24CanonA = path.join(r17P24Home, 'hermes-agent');
              const r17P24WorkB = path.join(r10Tmp, 'r17-p24-B');
              fs.mkdirSync(path.join(r17P24CanonA, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r17P24WorkB, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r17P24WorkB, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r17P24Home, 'bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r17P24CanonA, 'hermes_cli/main.py'), '# broken A\\n');
              fs.writeFileSync(path.join(r17P24WorkB, 'hermes_cli/main.py'), '# working B\\n');
              const r17WorkBCli = path.join(r17P24WorkB, '.hermes/bin/hermes');
              fs.writeFileSync(r17WorkBCli, `#!/bin/sh\\necho 'Hermes Agent 1.0.8'\\necho 'Install directory: ${{r17P24WorkB}}'\\n`);
              fs.chmodSync(r17WorkBCli, 0o755);
              const savedHomeEnv = process.env.HOME;
              const r17FakeHome = path.join(r10Tmp, 'r17-p24-userhome');
              fs.mkdirSync(path.join(r17FakeHome, '.local/bin'), {{ recursive: true }});
              const r17Pub1 = path.join(r17FakeHome, '.local/bin/hermes');
              fs.writeFileSync(r17Pub1, `#!/bin/sh\\necho 'Hermes Agent 1.0.8'\\necho 'Install directory: ${{r17P24CanonA}}'\\n`);
              fs.chmodSync(r17Pub1, 0o755);
              const r17Pub2 = path.join(r17P24Home, 'bin/hermes');
              fs.writeFileSync(r17Pub2, `#!/bin/sh\\necho 'Hermes Agent 1.0.8'\\necho 'Install directory: ${{r17P24WorkB}}'\\n`);
              fs.chmodSync(r17Pub2, 0o755);
              process.env.HOME = r17FakeHome;
              try {{
                const p24Gate = createInstalledRuntimeGate({{}}, () => {{}});
                const p24Res = await resolvePublishedLauncherInstall(p24Gate, ['gateway', 'ensure'], {{
                  activeRoot: r17P24CanonA,
                  hermesHome: r17P24Home,
                  isWindows: false,
                  log: () => {{}}
                }});
                assert.ok(p24Res && p24Res.root === fs.realpathSync(r17P24WorkB), `R17 P2-4: must skip broken canonical A and select working B, got ${{p24Res?.root}}`);
                // R18 P2-9 / P3-5: Use real production isLocalCheckoutLegacyForPackaged predicate (sibling status --json)!
                fs.mkdirSync(path.join(r17P24WorkB, 'hermes_cli/subcommands'), {{ recursive: true }});
                fs.writeFileSync(path.join(r17P24WorkB, 'hermes_cli/subcommands/gateway.py'), "def register(sp):\\n    gp = sp.add_parser('gateway')\\n    gs = gp.add_subparsers(dest='gateway_command')\\n    gs.add_parser('ensure')\\n    gs.add_parser('status').add_argument('--json', action='store_true')\\n");
                const p24LegRes = await resolvePublishedLauncherInstall(p24Gate, ['gateway', 'ensure'], {{
                  activeRoot: r17P24CanonA,
                  hermesHome: r17P24Home,
                  isWindows: false,
                  log: () => {{}},
                  isRootCompatible: r => !bsMod.isLocalCheckoutLegacyForPackaged(r, {str(test_launcher)!r})
                }});
                assert.equal(p24LegRes, null, 'R18 P2-9/P3-5: real compatibility predicate must reject sibling status --json published candidate');
                // R18 P2-10: Usable published symlink omitting Install directory from --version must still resolve B!
                fs.rmSync(path.join(r17P24WorkB, 'hermes_cli/subcommands/gateway.py'));
                fs.writeFileSync(r17WorkBCli, "#!/bin/sh\\necho 'Hermes Agent 1.0.8'\\n");
                fs.chmodSync(r17WorkBCli, 0o755);
                fs.unlinkSync(r17Pub2);
                fs.symlinkSync(r17WorkBCli, r17Pub2);
                const p210Res = await resolvePublishedLauncherInstall(p24Gate, ['gateway', 'ensure'], {{
                  activeRoot: r17P24CanonA,
                  hermesHome: r17P24Home,
                  isWindows: false,
                  log: () => {{}}
                }});
                assert.ok(p210Res && p210Res.root === fs.realpathSync(r17P24WorkB), `R18 P2-10: usable published symlink omitting Install directory must still resolve B, got ${{p210Res?.root}}`);
              }} finally {{
                process.env.HOME = savedHomeEnv;
              }}

              // R18 P2-6: Real upstream shell forwarder (`#!/bin/sh\\nexec /B/.hermes/bin/hermes "$@"`)
              // derives B statically without executing it.
              const r18FwdDir = path.join(r10Tmp, 'r18-fwd');
              const r18FwdB = path.join(r10Tmp, 'r18-fwd-B');
              fs.mkdirSync(r18FwdDir, {{ recursive: true }});
              fs.mkdirSync(path.join(r18FwdB, '.hermes/bin'), {{ recursive: true }});
              const r18FwdFile = path.join(r18FwdDir, 'hermes');
              fs.writeFileSync(r18FwdFile, `#!/bin/sh\\nexec '${{r18FwdB}}/.hermes/bin/hermes' "$@"\\n`);
              fs.chmodSync(r18FwdFile, 0o755);
              assert.equal(upMod.deriveCheckoutRootFromLauncher(r18FwdFile), fs.realpathSync(r18FwdB), 'R18 P2-6: upstream shell forwarder must statically derive checkout B');

              // R18 P2-8 & P3-1: Staged launcher symlinked A -> held B is gated by B's physical root BEFORE probe;
              // nonzero health probe after mid-probe launcher replacement throws UpdateInProgressProbeError (not null).
              const r18P28A = path.join(r10Tmp, 'r18-p28-A');
              const r18P28B = path.join(r10Tmp, 'r18-p28-B');
              fs.mkdirSync(path.join(r18P28A, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r18P28A, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r18P28B, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r18P28A, 'hermes_cli/main.py'), '# stub\\n');
              const r18BCli = path.join(r18P28B, '.hermes/bin/hermes');
              fs.writeFileSync(r18BCli, '#!/bin/sh\\necho ok\\n');
              fs.chmodSync(r18BCli, 0o755);
              fs.symlinkSync(r18BCli, path.join(r18P28A, '.hermes/bin/hermes'));
              const r18SeenGateRoots = [];
              let r18P28Err = null;
              try {{
                await resolveSourceInstallationBackend(r18P28A, ['gateway', 'ensure'], {{
                  gateForRoot: r => {{
                    r18SeenGateRoots.push(r);
                    return async () => r === fs.realpathSync(r18P28B);
                  }}
                }});
              }} catch (e) {{
                r18P28Err = e;
              }}
              assert.ok(r18P28Err instanceof UpdateInProgressProbeError && r18SeenGateRoots.includes(fs.realpathSync(r18P28B)), 'R18 P2-8: symlinked staged launcher A->B must gate on physical target B before probing');
              // P3-1: Nonzero health probe with mid-probe launcher swap throws UpdateInProgressProbeError instead of returning null!
              fs.unlinkSync(path.join(r18P28A, '.hermes/bin/hermes'));
              const r18SwapCli = path.join(r18P28A, '.hermes/bin/hermes');
              fs.writeFileSync(r18SwapCli, `#!/bin/sh\\nprintf '#!/bin/sh\\necho ok\\n' > "$0.tmp" && mv "$0.tmp" "$0" && chmod +x "$0"\\nexit 1\\n`);
              fs.chmodSync(r18SwapCli, 0o755);
              let r18P31Err = null;
              try {{
                await resolveSourceInstallationBackend(r18P28A, ['gateway', 'ensure'], {{}});
              }} catch (e) {{
                r18P31Err = e;
              }}
              assert.ok(r18P31Err instanceof UpdateInProgressProbeError, `R18 P3-1: nonzero health exit after mid-probe launcher replacement must throw UpdateInProgressProbeError, got ${{r18P31Err}}`);

              // R18 P2-12: gatewayServiceRunner calls assertBackendStable AFTER final isGateClosed before runGatewayEnsure!
              const gsMod = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/gateway-service.ts')).href);
              let gsGateCalls = 0;
              let gsStableCalledAfterGate = false;
              const gsRunner = gsMod.gatewayServiceRunner({{
                resolveBackend: async args => ({{ kind: 'command', command: '/fake/hermes', args, root: '/fake', launcherPath: '/fake/hermes', launcherFingerprint: 'fp-A' }}),
                cwd: () => '/tmp',
                home: r10Tmp,
                parentEnv: () => process.env,
                isGateClosed: async () => {{ gsGateCalls += 1; return false; }},
                assertBackendStable: async () => {{
                  gsStableCalledAfterGate = gsGateCalls === 2;
                  throw new UpdateInProgressProbeError('/fake');
                }}
              }});
              let gsErr = null;
              try {{
                await gsRunner(['gateway', 'service-status'], {{ label: 'test', timeoutMs: 1000 }});
              }} catch (e) {{
                gsErr = e;
              }}
              assert.ok(gsStableCalledAfterGate && gsErr && /update is in progress/i.test(gsErr.message), `R18 P2-12: gatewayServiceRunner must check assertBackendStable after final gate and abort on change, got ${{gsErr}}`);

              // R18/R19 P3-3/P2-13/P3-18: predictDeferredWrapperTargetAsync & sync actually exercise
              // ETIMEDOUT on r18SlowWrap and return 'unknown' (never misclassifying uncertain timeouts as 'packaged').
              const r18SlowWrap = path.join(r10Tmp, 'r18-slow-wrap');
              fs.writeFileSync(r18SlowWrap, '#!/bin/sh\\nsleep 5\\n');
              fs.chmodSync(r18SlowWrap, 0o755);
              assert.equal(await bsMod.predictDeferredWrapperTargetAsync(r18SlowWrap, r18P28A, {{}}, {{ ...process.env, HERMES_HOME: r10Tmp }}, [], {{ timeoutMs: 150 }}), 'unknown', 'R19 P2-13/P3-18: async prediction timeout must return unknown');
              assert.equal(bsMod.predictDeferredWrapperTarget(r18SlowWrap, r18P28A, {{}}, {{ ...process.env, HERMES_HOME: r10Tmp }}, [], {{ timeoutMs: 150 }}), 'unknown', 'R19 P2-13/P3-18: sync prediction timeout must return unknown');
              assert.equal(await bsMod.predictDeferredWrapperTargetAsync({str(test_launcher)!r}, r18P28A, {{}}, {{ ...process.env, HERMES_HOME: r10Tmp }}), 'packaged', 'R19 P2-13/P3-18: async prediction must return packaged on healthy wrapper');

              // R19 P2-2: Verified single-checkout convenience launcher does NOT suppress reclaim,
              // whereas an opaque or foreign-checkout launcher DOES.
              const r19ConvHome = path.join(r10Tmp, 'r19-conv-home');
              const r19ConvA = path.join(r19ConvHome, 'hermes-agent');
              fs.mkdirSync(path.join(r19ConvA, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r19ConvHome, 'bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r19ConvA, '.hermes/bin/hermes'), '#!/bin/sh\\nexit 0\\n');
              fs.chmodSync(path.join(r19ConvA, '.hermes/bin/hermes'), 0o755);
              const r19ConvBin = path.join(r19ConvHome, 'bin/hermes');
              fs.writeFileSync(r19ConvBin, `#!/bin/sh\\nexec '${{path.join(r19ConvA, '.hermes/bin/hermes')}}' "$@"\\n`);
              fs.chmodSync(r19ConvBin, 0o755);
              assert.equal(upMod.isLauncherStaticallyTiedToKnownRoots(r19ConvBin, [r19ConvA]), true, 'R19 P2-2: canonical convenience forwarder must tie to known checkout');
              fs.writeFileSync(r19ConvBin, '#!/bin/sh\\nexec /usr/bin/env custom-mystery "$@"\\n');
              assert.equal(upMod.isLauncherStaticallyTiedToKnownRoots(r19ConvBin, [r19ConvA]), false, 'R19 P2-2: opaque user-bin launcher must remain unresolved');

              // R19 P2-3: Dead marker replaced by a live marker during synthetic read-only refresh keeps gate CLOSED.
              resetHoldStateForTests();
              const r19P23Home = path.join(r10Tmp, 'r19-p23-home');
              fs.mkdirSync(r19P23Home, {{ recursive: true }});
              const r19P23Marker = path.join(r19P23Home, '.hermes-update-in-progress');
              fs.writeFileSync(r19P23Marker, '99999999\\n1700000000\\n');
              const r19P23Probe = liveMarkerProbe({{
                hermesHome: r19P23Home,
                absentHoldScope: 'r19-p23-scope',
                reclaim: async () => {{
                  fs.writeFileSync(r19P23Marker, `${{process.ppid}}\\n${{Math.floor(Date.now() / 1000)}}\\n`);
                  return {{ kind: 'absent', synthetic: true }};
                }}
              }});
              assert.equal(await r19P23Probe({{ readOnlyLockState: 'free' }}), true, 'R19 P2-3: dead marker replaced by live marker during synthetic refresh must keep gate closed');

              // R19 P2-4: (a) Live v1 marker + held lock -> failed receipt + unknown stays CLOSED;
              // (b) absent marker + held lock -> absent marker + unknown with suppressed reclaim stays CLOSED;
              // (c) authoritative free clears both.
              resetHoldStateForTests();
              const r19P24Home = path.join(r10Tmp, 'r19-p24-home');
              fs.mkdirSync(path.join(r19P24Home, 'logs/update_receipts'), {{ recursive: true }});
              const r19P24Start = Math.floor(Date.now() / 1000) - 10;
              fs.writeFileSync(path.join(r19P24Home, '.hermes-update-in-progress'), `${{process.ppid}}\\n${{r19P24Start}}\\n`);
              const r19P24V1Probe = liveMarkerProbe({{
                hermesHome: r19P24Home,
                absentHoldScope: 'r19-p24-v1-scope',
                reclaim: async () => ({{ kind: 'busy', synthetic: true }}),
                reprobeMs: 0
              }});
              assert.equal(await r19P24V1Probe({{ readOnlyLockState: 'held' }}), true, 'R19 P2-4a: live v1 + held must close and record positive lock');
              fs.writeFileSync(path.join(r19P24Home, 'logs/update_receipts/latest.json'), JSON.stringify({{ kind: 'update', outcome: 'failed', finished_at: new Date((r19P24Start + 5) * 1000).toISOString() }}));
              assert.equal(await r19P24V1Probe({{ readOnlyLockState: 'unknown', refreshReadOnlyLock: async () => 'unknown' }}), true, 'R19 P2-4a: failed v1 + unknown after live+held must stay closed');
              assert.equal(await r19P24V1Probe({{ readOnlyLockState: 'free', refreshReadOnlyLock: async () => 'free' }}), false, 'R19 P2-4a: authoritative free must clear');

              resetHoldStateForTests();
              const r19P24AbsHome = path.join(r10Tmp, 'r19-p24-abs-home');
              fs.mkdirSync(r19P24AbsHome, {{ recursive: true }});
              const r19P24AbsProbe = liveMarkerProbe({{
                hermesHome: r19P24AbsHome,
                absentHoldScope: 'r19-p24-abs-scope',
                reclaim: async () => ({{ kind: 'busy', synthetic: true }}),
                reprobeMs: 0
              }});
              assert.equal(await r19P24AbsProbe({{ readOnlyLockState: 'held' }}), true, 'R19 P2-4b: absent + held must close');
              assert.equal(await r19P24AbsProbe({{ readOnlyLockState: 'unknown' }}), true, 'R19 P2-4b: absent + unknown with suppressed reclaim after held must stay closed');
              assert.equal(await r19P24AbsProbe({{ readOnlyLockState: 'free' }}), false, 'R19 P2-4b: authoritative free must clear');

              // R19 P2-6 & P2-7 & P2-8: Actual upstream multiline Python bootstrap launcher with literal '$'
              // in path parses cleanly; downstream symlink flip changes launcherStatFingerprint; unlocked
              // cross-checkout staged launcher A -> B is rejected by resolveSourceInstallationBackend(A).
              const r19DollarRoot = path.join(r10Tmp, 'r19-dir$1-checkout');
              fs.mkdirSync(path.join(r19DollarRoot, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(r19DollarRoot, 'hermes_cli/main.py'), '# main\\n');
              const r19MultiLauncher = path.join(r10Tmp, 'r19-multiline-hermes');
              const r19Sq = "'";
              const r19Q = r19Sq + String.fromCharCode(92) + r19Sq + r19Sq;
              fs.writeFileSync(r19MultiLauncher, "#!/bin/sh\\nexec '/usr/bin/python3' -I -c 'import os, re, sys\\nsys.path.insert(0, " + r19Q + r19DollarRoot + r19Q + ")\\n' " + '"$@"\\n');
              fs.chmodSync(r19MultiLauncher, 0o755);
              assert.equal(upMod.deriveCheckoutRootFromLauncher(r19MultiLauncher), fs.realpathSync(r19DollarRoot), 'R19 P2-6: multiline upstream bootstrap launcher with literal $ must derive checkout root');

              const r19FpB = path.join(r10Tmp, 'r19-fp-B');
              const r19FpC = path.join(r10Tmp, 'r19-fp-C');
              const r19FpCur = path.join(r10Tmp, 'r19-fp-current');
              const r19FpFwd = path.join(r10Tmp, 'r19-fp-fwd');
              fs.mkdirSync(path.join(r19FpB, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r19FpC, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r19FpB, '.hermes/bin/hermes'), '#!/bin/sh\\necho B\\n');
              fs.writeFileSync(path.join(r19FpC, '.hermes/bin/hermes'), '#!/bin/sh\\necho C\\n');
              fs.symlinkSync(r19FpB, r19FpCur);
              fs.writeFileSync(r19FpFwd, `#!/bin/sh\\nexec '${{path.join(r19FpCur, '.hermes/bin/hermes')}}' "$@"\\n`);
              fs.chmodSync(r19FpFwd, 0o755);
              const fpBeforeFlip = upMod.launcherStatFingerprint(r19FpFwd);
              fs.unlinkSync(r19FpCur);
              fs.symlinkSync(r19FpC, r19FpCur);
              const fpAfterFlip = upMod.launcherStatFingerprint(r19FpFwd);
              assert.notEqual(fpBeforeFlip, fpAfterFlip, 'R19 P2-7: launcherStatFingerprint must detect downstream symlink flip even with unchanged outer forwarder');

              const r19XCheckA = path.join(r10Tmp, 'r19-xcheck-A');
              const r19XCheckB = path.join(r10Tmp, 'r19-xcheck-B');
              fs.mkdirSync(path.join(r19XCheckA, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r19XCheckA, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r19XCheckB, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r19XCheckA, 'hermes_cli/main.py'), '# A\\n');
              fs.writeFileSync(path.join(r19XCheckB, '.hermes/bin/hermes'), '#!/bin/sh\\necho "Hermes Agent 1.0.8"\\n');
              fs.chmodSync(path.join(r19XCheckB, '.hermes/bin/hermes'), 0o755);
              fs.writeFileSync(path.join(r19XCheckA, '.hermes/bin/hermes'), `#!/bin/sh\\nexec '${{path.join(r19XCheckB, '.hermes/bin/hermes')}}' "$@"\\n`);
              fs.chmodSync(path.join(r19XCheckA, '.hermes/bin/hermes'), 0o755);
              const r19XRes = await resolveSourceInstallationBackend(r19XCheckA, ['gateway', 'ensure'], {{ probeGate: async () => false, gateForRoot: () => async () => false }});
              assert.equal(r19XRes, null, 'R19 P2-8: unlocked cross-checkout staged launcher A->B must be rejected instead of pairing A root with B binary');

              // R19 P2-12: createGatewayTicketResolver validates beforeLaunch before --print-runtime-command and aborts when gate closes.
              const lgpMod = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/local-gateway-python.ts')).href);
              let r19TicketBeforeCalls = 0;
              const r19TicketMint = lgpMod.createGatewayTicketResolver(
                async () => ({{ kind: 'command', command: path.join(r19FpB, '.hermes/bin/hermes'), root: r19FpB }}),
                () => r19FpB,
                {{ beforeLaunch: async () => {{ r19TicketBeforeCalls += 1; throw new UpdateInProgressProbeError(r19FpB); }} }}
              );
              let r19TicketErr = null;
              try {{
                await r19TicketMint({{ profile_id: r10Tmp, instance_id: 'i', runtime_protocol: 1 }}, 'interactive');
              }} catch (e) {{
                r19TicketErr = e;
              }}
              assert.ok(r19TicketBeforeCalls === 1 && r19TicketErr instanceof UpdateInProgressProbeError, `R19 P2-12: ticket resolver must run beforeLaunch gate before --print-runtime-command, got ${{r19TicketErr}}`);

              // R19 P2-14: relaunchIfNoSandboxCameTooLate forwards extraEnv (pendingSelfRelaunchEnv).
              const lsrMod = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/linux-sandbox-relaunch.ts')).href);
              let r19SandboxOpts = null;
              lsrMod.relaunchIfNoSandboxCameTooLate(
                {{
                  commandLine: {{ hasSwitch: name => name === 'no-sandbox' }},
                  relaunch: opts => {{ r19SandboxOpts = opts; }},
                  exit: () => {{}}
                }},
                () => {{}},
                {{ HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH: '1' }}
              );
              assert.equal(r19SandboxOpts?.extraEnv?.HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH, '1', 'R19 P2-14: early Linux sandbox relaunch must forward extraEnv');

              // R19 P3-15: newestNativeBundleBinary recognizes lowercase linux-unpacked/hermes.
              const r19LowerRoot = path.join(r10Tmp, 'r19-lower-root');
              const r19LowerBin = path.join(r19LowerRoot, 'apps/desktop/release/linux-unpacked/hermes');
              fs.mkdirSync(path.dirname(r19LowerBin), {{ recursive: true }});
              fs.writeFileSync(r19LowerBin, '#!/bin/sh\\nexit 0\\n');
              fs.chmodSync(r19LowerBin, 0o755);
              assert.equal(bsMod.newestNativeBundleBinary(r19LowerRoot), r19LowerBin, 'R19 P3-15: newestNativeBundleBinary must recognize lowercase hermes executable');

              // ── Round 20 behavioral regressions (P2-1..P2-15, P3-1, P3-3..P3-5) ──
              const coMod20 = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/updater/checkout.ts')).href);
              const uhwMod20 = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/update-hold-wiring.ts')).href);
              const brMod20 = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/backend-resolution.ts')).href);

              // R20 P2-1: Checkout pinning starts BEFORE check({{ force: true }}): flipping /active A->B
              // inside readSourceUpdate refuses dispatch instead of running B with A's branch.
              const r20P1Dir = path.join(r10Tmp, 'r20-p2-1');
              const r20P1A = path.join(r20P1Dir, 'A');
              const r20P1B = path.join(r20P1Dir, 'B');
              const r20P1Active = path.join(r20P1Dir, 'active');
              const r20P1Home = path.join(r20P1Dir, 'home');
              for (const d of [r20P1A, r20P1B]) {{
                fs.mkdirSync(path.join(d, 'scripts/desktop-update'), {{ recursive: true }});
                fs.mkdirSync(path.join(d, 'hermes_cli'), {{ recursive: true }});
                fs.mkdirSync(path.join(d, '.hermes/bin'), {{ recursive: true }});
                fs.writeFileSync(path.join(d, 'hermes_cli/main.py'), '# r20\\n');
                fs.writeFileSync(path.join(d, '.hermes/bin/hermes'), `#!/bin/sh\\necho "Install directory: ${{d}}"\\n`);
                fs.chmodSync(path.join(d, '.hermes/bin/hermes'), 0o755);
                fs.writeFileSync(path.join(d, 'scripts/desktop-update/posix.sh'), '#!/bin/bash\\n# hermes-handoff-protocol: 2\\n# hermes-launcher-pin: 1\\nexit 0\\n');
                fs.chmodSync(path.join(d, 'scripts/desktop-update/posix.sh'), 0o755);
              }}
              fs.mkdirSync(r20P1Home, {{ recursive: true }});
              fs.symlinkSync(r20P1A, r20P1Active);
              let r20P1ReadRoot = null;
              let r20P1PreflightCalled = false;
              const r20P1Strat = coMod20.createCheckoutStrategy({{
                resolveUpdateRoot: () => r20P1Active,
                readSourceUpdate: async (rootArg) => {{
                  r20P1ReadRoot = rootArg;
                  fs.unlinkSync(r20P1Active);
                  fs.symlinkSync(r20P1B, r20P1Active);
                  return {{ supported: true, updateAvailable: true, behind: 1, branch: 'branch-for-A', hermesRoot: rootArg }};
                }},
                hermesHome: r20P1Home,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 10,
                handoffClaimTimeoutMs: 50,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: async () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: () => {{}},
                preflightStateDb: async () => {{ r20P1PreflightCalled = true; }},
                runningAppBundle: () => null,
                markQuittingForHandoff: () => {{}},
                quit: () => {{}},
                probeGate: async () => false
              }});
              const r20P1Res = await r20P1Strat.apply();
              assert.equal(r20P1ReadRoot, fs.realpathSync(r20P1A), 'R20 P2-1: forced check must receive pinned physical A root');
              assert.equal(r20P1Res.ok, false, 'R20 P2-1: symlink flip during forced check must refuse dispatch');
              assert.equal(r20P1Res.error, 'update-already-running', 'R20 P2-1: refusal error code must be update-already-running');
              assert.equal(r20P1PreflightCalled, false, 'R20 P2-1: must refuse before preflight/dispatch on flipped root');

              // R20 P2-2: Post-claim withdrawal must call A's helper (never replacement B's) and actually remove the bridge marker.
              fs.unlinkSync(r20P1Active);
              fs.symlinkSync(r20P1A, r20P1Active);
              const r20P2Home = path.join(r20P1Dir, 'home-p2');
              fs.mkdirSync(r20P2Home, {{ recursive: true }});
              const r20P2Marker = path.join(r20P2Home, '.hermes-update-in-progress');
              let r20P2Flipped = false;
              const r20P2WithdrawRoots = [];
              let r20P2PreflightRoot = null;
              const r20P2Strat = coMod20.createCheckoutStrategy({{
                resolveUpdateRoot: () => r20P1Active,
                readSourceUpdate: async (rootArg) => ({{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: rootArg }}),
                hermesHome: r20P2Home,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 10,
                handoffClaimTimeoutMs: 50,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: async () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: () => {{}},
                preflightStateDb: async (_h, _l, pinnedRootArg) => {{ r20P2PreflightRoot = pinnedRootArg; }},
                runningAppBundle: () => null,
                markQuittingForHandoff: () => {{}},
                quit: () => {{}},
                probeGate: async () => {{
                  if (!r20P2Flipped && fs.existsSync(r20P2Marker)) {{
                    r20P2Flipped = true;
                    fs.unlinkSync(r20P1Active);
                    fs.symlinkSync(r20P1B, r20P1Active);
                  }}
                  return false;
                }},
                markerHelper: async (op, opts) => {{
                  if (op === 'withdraw') {{
                    r20P2WithdrawRoots.push(opts.updateRoot);
                    if (opts.updateRoot === fs.realpathSync(r20P1A)) {{
                      fs.rmSync(r20P2Marker, {{ force: true }});
                      return {{ kind: 'withdrawn' }};
                    }}
                    return {{ kind: 'unsupported' }};
                  }}
                  return {{ kind: 'absent' }};
                }}
              }});
              const r20P2Res = await r20P2Strat.apply();
              assert.equal(r20P2Res.ok, false, 'R20 P2-2: post-claim flip must refuse dispatch');
              assert.equal(r20P2PreflightRoot, fs.realpathSync(r20P1A), 'R20 P2-1: preflightStateDb must receive pinned physical A root');
              assert.deepEqual(r20P2WithdrawRoots, [fs.realpathSync(r20P1A)], 'R20 P2-2: post-claim withdraw must invoke pinned A helper, not replacement B');
              assert.equal(fs.existsSync(r20P2Marker), false, 'R20 P2-2: bridge marker must actually be removed by A helper');

              // R20 P2-3: Default-home convenience launcher ~/.hermes/bin/hermes -> ~/.hermes/hermes-agent/.hermes/bin/hermes
              // must NOT derive $HOME as an installation root.
              const r20P3FakeUserHome = path.join(r10Tmp, 'r20-p3-userhome');
              const r20P3DotHermes = path.join(r20P3FakeUserHome, '.hermes');
              const r20P3Checkout = path.join(r20P3DotHermes, 'hermes-agent');
              fs.mkdirSync(path.join(r20P3Checkout, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P3DotHermes, 'bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r20P3Checkout, '.hermes/bin/hermes'), '#!/bin/sh\\nexit 0\\n');
              fs.chmodSync(path.join(r20P3Checkout, '.hermes/bin/hermes'), 0o755);
              const r20P3Conv = path.join(r20P3DotHermes, 'bin/hermes');
              fs.symlinkSync(path.join(r20P3Checkout, '.hermes/bin/hermes'), r20P3Conv);
              const prevP3Home = process.env.HOME;
              process.env.HOME = r20P3FakeUserHome;
              try {{
                assert.deepEqual(upMod.deriveCheckoutRootsFromLauncher(r20P3Conv, r20P3DotHermes), [fs.realpathSync(r20P3Checkout)], 'R20 P2-3: ~/.hermes/bin/hermes must derive only canonical checkout, never $HOME');
                assert.equal(upMod.isLauncherStaticallyTiedToKnownRoots(r20P3Conv, [r20P3Checkout], r20P3DotHermes), true, 'R20 P2-3: ~/.hermes/bin/hermes convenience launcher must tie cleanly to canonical checkout');
                assert.equal(upMod.hasUnresolvedPublishedUserBinLauncher([r20P3Checkout], false, r20P3DotHermes), false, 'R20 P2-3: ~/.hermes/bin/hermes convenience launcher must not suppress dead-marker recovery');
              }} finally {{
                if (prevP3Home === undefined) {{ delete process.env.HOME; }} else {{ process.env.HOME = prevP3Home; }}
              }}

              // R20 P2-4: Mixed dynamic + literal shell launcher must NOT return true for static tie.
              const r20P4Launcher = path.join(r10Tmp, 'r20-p4-mixed');
              fs.writeFileSync(r20P4Launcher, `#!/bin/sh\\nif test -n "$OTHER"; then\\n    exec "$OTHER/.hermes/bin/hermes" "$@"\\nfi\\nexec '${{path.join(r20P3Checkout, '.hermes/bin/hermes')}}' "$@"\\n`);
              fs.chmodSync(r20P4Launcher, 0o755);
              assert.equal(upMod.isLauncherStaticallyTiedToKnownRoots(r20P4Launcher, [r20P3Checkout], r20P3DotHermes), false, 'R20 P2-4: mixed dynamic+literal shell launcher must never authorize destructive reclaim');
              const r20P4AndLauncher = path.join(r10Tmp, 'r20-p4-and');
              fs.writeFileSync(r20P4AndLauncher, `#!/bin/sh\\ntest -n "$OTHER" && exec '${{path.join(r20P1B, '.hermes/bin/hermes')}}' "$@"\\nexec '${{path.join(r20P3Checkout, '.hermes/bin/hermes')}}' "$@"\\n`);
              fs.chmodSync(r20P4AndLauncher, 0o755);
              assert.equal(upMod.isLauncherStaticallyTiedToKnownRoots(r20P4AndLauncher, [r20P3Checkout], r20P3DotHermes), false, 'R20 P2-4: && branch to foreign root must not tie to A');
              assert.ok(upMod.deriveCheckoutRootsFromLauncher(r20P4AndLauncher, r20P3DotHermes).includes(fs.realpathSync(r20P1B)), 'R20 P2-4: && branch target must still be extracted for read-only lock gating');

              // R20 P2-5: Dead marker A replaced by live marker B during synthetic 'busy' refresh must publish B's identity, never A's.
              resetHoldStateForTests();
              const r20P5Home = path.join(r10Tmp, 'r20-p5-home');
              fs.mkdirSync(r20P5Home, {{ recursive: true }});
              const r20P5Marker = path.join(r20P5Home, '.hermes-update-in-progress');
              const r20P5Now = Math.floor(Date.now() / 1000);
              fs.writeFileSync(r20P5Marker, '99999999\\n1700000000\\nct:1\\nrun:run-dead-A\\n');
              const r20P5Observed = [];
              const r20P5Probe = liveMarkerProbe({{
                hermesHome: r20P5Home,
                absentHoldScope: 'r20-p5-scope',
                onLiveMarker: info => r20P5Observed.push(info),
                reclaim: async () => {{
                  fs.writeFileSync(r20P5Marker, `${{process.ppid}}\\n${{r20P5Now}}\\nv1\\nrun:run-live-B\\n`);
                  return {{ kind: 'busy', synthetic: true }};
                }}
              }});
              assert.equal(await r20P5Probe({{ readOnlyLockState: 'free' }}), true, 'R20 P2-5: dead A -> live B during synthetic busy must keep gate closed');
              assert.ok(r20P5Observed.length > 0 && r20P5Observed[r20P5Observed.length - 1].runId === 'run-live-B', `R20 P2-5: must publish replacement live B identity (not dead A), got ${{JSON.stringify(r20P5Observed)}}`);

              // R20 P2-6 / R22 P3-4: Production markerGateProbe refreshReadOnlyLock records positive lock
              // evidence (initial 'unknown', refresh 'held') and keeps gate closed across subsequent
              // forced 'unknown'/'unknown' refresh until an authoritative 'free' observation clears it.
              const {{ hasScopePositiveLock, absentHoldIdForScope: r21AbsentHoldId, requestHoldRecheck: r22RequestRecheck }} = await import({str((el_tree / 'apps/desktop/electron/update-marker-gate.ts').resolve())!r});
              resetHoldStateForTests();
              const r20P6Dir = path.join(r10Tmp, 'r20-p6');
              const r20P6Home = path.join(r20P6Dir, 'home');
              const r20P6A = path.join(r20P6Dir, 'A');
              fs.mkdirSync(r20P6Home, {{ recursive: true }});
              fs.mkdirSync(r20P6A, {{ recursive: true }});
              fs.writeFileSync(path.join(r20P6Home, '.hermes-update-in-progress'), '99999999\\n1700000000\\nct:1\\nrun:r20-p6-dead\\n');
              let r20P6Phase = 1;
              let r20P6Calls = 0;
              const r20P6Probe = markerGateProbe({{
                hermesHome: r20P6Home,
                isWindows: false,
                log: () => {{}},
                updateRoot: () => r20P6A,
                suppressDestructiveReclaim: () => true,
                checkoutLockMayBeHeld: () => true,
                readOnlyLockProbe: async () => {{
                  r20P6Calls += 1;
                  if (r20P6Phase === 1) return r20P6Calls === 1 ? 'unknown' : 'held';
                  if (r20P6Phase === 2) return 'unknown';
                  return 'free';
                }}
              }}, {{ longLived: true }});
              assert.equal(await r20P6Probe(), true, 'R20 P2-6: production refreshReadOnlyLock observing held after initial unknown must close and record positive lock');
              assert.ok(r20P6Calls >= 2, 'R20 P2-6: phase 1 must execute both initial scan and refreshReadOnlyLock');
              assert.equal(
                hasScopePositiveLock(r20P6Home, mhMod.canonicalCheckoutLockKey(fs.realpathSync(r20P6A), false)),
                true,
                'R20 P2-6: production refreshReadOnlyLock must record scope positive lock memory'
              );
              r20P6Phase = 2;
              r22RequestRecheck();
              const r20P6BeforePhase2 = r20P6Calls;
              assert.equal(await r20P6Probe(), true, 'R20 P2-6: subsequent forced unknown+unknown refresh must remain closed via recorded positive lock');
              assert.ok(r20P6Calls >= r20P6BeforePhase2 + 2, 'R20 P2-6: phase 2 must run both initial scan and refreshReadOnlyLock');
              r20P6Phase = 3;
              assert.equal(await r20P6Probe(), false, 'R20 P2-6: authoritative free must clear positive lock and open gate');

              // R20 P2-7: Fingerprint captured BEFORE gate A await; retarget A->B inside gate A never executes B.
              const r20P7Dir = path.join(r10Tmp, 'r20-p7');
              const r20P7Home = path.join(r20P7Dir, 'home');
              const r20P7A = path.join(r20P7Dir, 'A');
              const r20P7B = path.join(r20P7Dir, 'B');
              const r20P7BExecFlag = path.join(r20P7Dir, 'b-executed');
              fs.mkdirSync(path.join(r20P7Home, 'bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P7A, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P7A, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P7B, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P7B, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r20P7A, 'hermes_cli/main.py'), '# A\\n');
              fs.writeFileSync(path.join(r20P7B, 'hermes_cli/main.py'), '# B\\n');
              fs.writeFileSync(path.join(r20P7A, '.hermes/bin/hermes'), `#!/bin/sh\\necho "Install directory: ${{r20P7A}}"\\n`);
              fs.chmodSync(path.join(r20P7A, '.hermes/bin/hermes'), 0o755);
              fs.writeFileSync(path.join(r20P7B, '.hermes/bin/hermes'), `#!/bin/sh\\ntouch '${{r20P7BExecFlag}}'\\necho "Install directory: ${{r20P7B}}"\\n`);
              fs.chmodSync(path.join(r20P7B, '.hermes/bin/hermes'), 0o755);
              const r20P7Pub = path.join(r20P7Home, 'bin/hermes');
              fs.symlinkSync(path.join(r20P7A, '.hermes/bin/hermes'), r20P7Pub);
              const prevP7Home = process.env.HOME;
              process.env.HOME = r20P7Dir;
              try {{
                await assert.rejects(
                  () => upMod.discoverUserLauncherInstallAsync(false, r20P7Home, async () => false, rootArg => async () => {{
                    if (rootArg === fs.realpathSync(r20P7A) && fs.readlinkSync(r20P7Pub).includes('/A/')) {{
                      fs.unlinkSync(r20P7Pub);
                      fs.symlinkSync(path.join(r20P7B, '.hermes/bin/hermes'), r20P7Pub);
                    }}
                    return false;
                  }}),
                  err => err instanceof UpdateInProgressProbeError,
                  'R20 P2-7: retarget during gate A must throw UpdateInProgressProbeError'
                );
              }} finally {{
                if (prevP7Home === undefined) {{ delete process.env.HOME; }} else {{ process.env.HOME = prevP7Home; }}
              }}
              assert.equal(fs.existsSync(r20P7BExecFlag), false, 'R20 P2-7: replacement launcher B must NEVER execute after retarget during gate A');

              // R20 P2-8 / R22 P3-4: Production assertBackendLauncherIdentityStable wired into
              // readPreUpdateBackupEnabled rejects staged launcher swap inside gate BEFORE backup runs.
              const {{ assertBackendLauncherIdentityStable, createServingCheckoutTracker }} = await import({str((el_tree / 'apps/desktop/electron/source-backend.ts').resolve())!r});
              const r20P8Staged = path.join(r20P7A, '.hermes/bin/hermes');
              let r20P8RunSpyCalls = 0;
              const r20P8Id = await upMod.resolveInstallationLauncherIdentityAsync(r20P7A, false, r20P7Home, async () => false, () => async () => false);
              assert.ok(r20P8Id.launcher === r20P8Staged && r20P8Id.fingerprint && r20P8Id.launcherCwd, 'R20 P2-8: initial identity must carry fingerprint and launcherCwd');
              const r20P8RegisteredRoots = [];
              await assert.rejects(
                () => readPreUpdateBackupEnabled(
                  Promise.resolve({{ kind: 'command', command: r20P8Staged, args: ['config', 'get', 'updates.pre_update_backup', '--json'], env: {{}}, root: r20P7A, physicalRoot: fs.realpathSync(r20P7A), launcherPath: r20P8Staged, launcherFingerprint: r20P8Id.fingerprint, launcherCwd: r20P8Id.launcherCwd }}),
                  r20P7Home,
                  async () => {{ r20P8RunSpyCalls += 1; return {{ stdout: 'true' }}; }},
                  async () => {{
                    fs.writeFileSync(r20P8Staged, `#!/bin/sh\\ntouch '${{r20P7BExecFlag}}'\\nexit 0\\n`);
                    return false;
                  }},
                  b => assertBackendLauncherIdentityStable(b, {{
                    hermesHome: r20P7Home,
                    probeGate: async () => false,
                    gateForRoot: (_r, base) => base,
                    registerRoot: r => r20P8RegisteredRoots.push(r),
                    log: () => {{}}
                  }})
                ),
                err => err instanceof UpdateInProgressProbeError,
                'R20 P2-8 / R22 P3-4: production assertBackendLauncherIdentityStable must throw UpdateInProgressProbeError before backup runs'
              );
              assert.equal(r20P8RunSpyCalls, 0, 'R22 P3-4: backup command must NOT execute after launcher retarget');
              assert.equal(fs.existsSync(r20P7BExecFlag), false, 'R20 P2-8: retargeted launcher must not execute');

              // R20 P2-9 & P2-10: Cross-checkout staged launcher targeting root-level B/hermes (symlink and forwarder)
              // AND B/.hermes/bin/hermes are rejected in shared resolveInstallationLauncherIdentityAsync when B is unlocked,
              // and throw UpdateInProgressProbeError(B) when B is locked.
              const r20P9Dir = path.join(r10Tmp, 'r20-p9');
              const r20P9A = path.join(r20P9Dir, 'A');
              const r20P9B = path.join(r20P9Dir, 'B');
              fs.mkdirSync(path.join(r20P9A, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P9A, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P9B, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P9B, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r20P9A, 'hermes_cli/main.py'), '# A\\n');
              fs.writeFileSync(path.join(r20P9B, 'hermes_cli/main.py'), '# B\\n');
              const r20P9BRootBin = path.join(r20P9B, 'hermes');
              fs.writeFileSync(r20P9BRootBin, '#!/usr/bin/env python3\\nfrom hermes_cli.main import main\\nmain()\\n');
              fs.chmodSync(r20P9BRootBin, 0o755);
              const r20P9AStaged = path.join(r20P9A, '.hermes/bin/hermes');
              fs.symlinkSync(r20P9BRootBin, r20P9AStaged);
              assert.ok(upMod.directCheckoutRootsFromLauncher(r20P9AStaged, r20P7Home, fs.realpathSync(r20P9A)).roots.includes(fs.realpathSync(r20P9B)), 'R20 P2-9: symlink A/.hermes/bin/hermes -> B/hermes must include direct root B');
              assert.equal((await upMod.resolveInstallationLauncherIdentityAsync(r20P9A, false, r20P7Home, async () => false, () => async () => false)).launcher, null, 'R20 P2-9/P2-10: shared identity resolver must reject A/.hermes/bin/hermes -> B/hermes');
              await assert.rejects(
                () => upMod.resolveInstallationLauncherIdentityAsync(r20P9A, false, r20P7Home, async () => false, r => async () => r === fs.realpathSync(r20P9B)),
                err => err instanceof UpdateInProgressProbeError && err.root === fs.realpathSync(r20P9B),
                'R20 P2-9/P2-10: locked B behind A/.hermes/bin/hermes -> B/hermes must throw UpdateInProgressProbeError(B)'
              );
              fs.unlinkSync(r20P9AStaged);
              fs.writeFileSync(r20P9AStaged, `#!/bin/sh\\nexec '${{r20P9BRootBin}}' "$@"\\n`);
              fs.chmodSync(r20P9AStaged, 0o755);
              assert.ok(upMod.directCheckoutRootsFromLauncher(r20P9AStaged, r20P7Home, fs.realpathSync(r20P9A)).roots.includes(fs.realpathSync(r20P9B)), 'R20 P2-9: forwarder A/.hermes/bin/hermes -> B/hermes must include direct root B');
              assert.equal((await upMod.resolveInstallationLauncherIdentityAsync(r20P9A, false, r20P7Home, async () => false, () => async () => false)).launcher, null, 'R20 P2-9/P2-10: shared identity resolver must reject shell forwarder to B/hermes');
              fs.writeFileSync(path.join(r20P9B, '.hermes/bin/hermes'), '#!/bin/sh\\necho ok\\n');
              fs.chmodSync(path.join(r20P9B, '.hermes/bin/hermes'), 0o755);
              fs.writeFileSync(r20P9AStaged, `#!/bin/sh\\nexec '${{path.join(r20P9B, '.hermes/bin/hermes')}}' "$@"\\n`);
              assert.equal((await upMod.resolveInstallationLauncherIdentityAsync(r20P9A, false, r20P7Home, async () => false, () => async () => false)).launcher, null, 'R20 P2-10: shared identity resolver must reject staged-to-staged cross-checkout A->B');

              // R20 P2-12: Electron resolvePublishedLauncherInstall continues past timed-out staged health on A to healthy B.
              const r20P12Dir = path.join(r10Tmp, 'r20-p12');
              const r20P12Home = path.join(r20P12Dir, 'home');
              const r20P12A = path.join(r20P12Dir, 'A');
              const r20P12B = path.join(r20P12Dir, 'B');
              fs.mkdirSync(path.join(r20P12Dir, '.local/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P12Home, 'bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P12A, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P12A, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P12B, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P12B, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r20P12A, 'hermes_cli/main.py'), '# A\\n');
              fs.writeFileSync(path.join(r20P12B, 'hermes_cli/main.py'), '# B\\n');
              fs.writeFileSync(path.join(r20P12A, '.hermes/bin/hermes'), '#!/bin/sh\\nsleep 5\\n');
              fs.chmodSync(path.join(r20P12A, '.hermes/bin/hermes'), 0o755);
              fs.writeFileSync(path.join(r20P12B, '.hermes/bin/hermes'), `#!/bin/sh\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{r20P12B}}"\\n`);
              fs.chmodSync(path.join(r20P12B, '.hermes/bin/hermes'), 0o755);
              const r20P12PubA = path.join(r20P12Dir, '.local/bin/hermes');
              const r20P12PubB = path.join(r20P12Home, 'bin/hermes');
              fs.writeFileSync(r20P12PubA, `#!/bin/sh\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{r20P12A}}"\\n`);
              fs.chmodSync(r20P12PubA, 0o755);
              fs.writeFileSync(r20P12PubB, `#!/bin/sh\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{r20P12B}}"\\n`);
              fs.chmodSync(r20P12PubB, 0o755);
              const prevProbeMs = process.env.HERMES_PROBE_TIMEOUT_MS;
              const prevP12Home = process.env.HOME;
              process.env.HERMES_PROBE_TIMEOUT_MS = '120';
              process.env.HOME = r20P12Dir;
              try {{
                const r20P12Gate = brMod20.createInstalledRuntimeGate({{}}, () => {{}});
                const r20P12Selected = await brMod20.resolvePublishedLauncherInstall(r20P12Gate, ['gateway', 'ensure'], {{
                  activeRoot: path.join(r20P12Dir, 'canonical'),
                  hermesHome: r20P12Home,
                  isWindows: false,
                  log: () => {{}},
                  probeGate: async () => false,
                  gateForRoot: () => async () => false
                }});
                assert.equal(r20P12Selected?.root, fs.realpathSync(r20P12B), `R20 P2-12: timed-out staged health on A must continue to healthy B, got ${{r20P12Selected?.root}}`);
                fs.unlinkSync(r20P12PubB);
                const r20P12Fallback = await brMod20.resolvePublishedLauncherInstall(r20P12Gate, ['gateway', 'ensure'], {{
                  activeRoot: path.join(r20P12Dir, 'canonical'),
                  hermesHome: r20P12Home,
                  isWindows: false,
                  log: () => {{}},
                  probeGate: async () => false,
                  gateForRoot: () => async () => false
                }});
                assert.equal(r20P12Fallback?.root, fs.realpathSync(r20P12A), 'R20 P2-12: single timed-out staged candidate A must still be retained as fallback');
              }} finally {{
                if (prevProbeMs === undefined) {{ delete process.env.HERMES_PROBE_TIMEOUT_MS; }}
                else {{ process.env.HERMES_PROBE_TIMEOUT_MS = prevProbeMs; }}
                if (prevP12Home === undefined) {{ delete process.env.HOME; }}
                else {{ process.env.HOME = prevP12Home; }}
              }}

              // R20 P2-15 / R21 P3-8: Synchronous spawn E2BIG in predictDeferredWrapperTargetAsync returns 'unknown' without throwing ReferenceError
              // (arg length computed from host PAGE_SIZE * 32 + 4096 so 16KiB/64KiB AArch64 hosts also hit E2BIG).
              const r21E2BigLen = {os.sysconf("SC_PAGE_SIZE") * 32 + 4096};
              const r20P15Res = await bsMod.predictDeferredWrapperTargetAsync({str(test_launcher)!r}, r18P28A, {{}}, {{ ...process.env, HERMES_HOME: r10Tmp }}, ['x'.repeat(r21E2BigLen)], {{ timeoutMs: 200 }});
              assert.equal(r20P15Res, 'unknown', 'R20 P2-15: synchronous E2BIG spawn failure must resolve cleanly to unknown');

              // R20 P3-1 / R21 P3-1 / R22 P3-5: Leader exits normally on SIGTERM while descendant ignores SIGTERM ->
              // descendant must STILL be SIGKILLed across prediction, async compat, AND launcherRuntimePython!
              // Uses zombie-aware nodePidAlive hoisted above so slow container PID 1 reaping never falsely fails.
              const r21KillTest = async (label, runFn) => {{
                const descPidFile = path.join(r10Tmp, `r21-p31-${{label}}-pid`);
                const script = path.join(r10Tmp, `r21-p31-${{label}}.sh`);
                fs.writeFileSync(script, `#!/bin/sh\\n(trap '' TERM; exec sleep 10) &\\necho $! > '${{descPidFile}}'\\nwait\\n`);
                fs.chmodSync(script, 0o755);
                const t0 = Date.now();
                await runFn(script);
                assert.ok(Date.now() - t0 < 1500, `R21 P3-1 (${{label}}): must settle promptly at deadline`);
                assert.ok(fs.existsSync(descPidFile), `R21 P3-1 (${{label}}): descendant pid file must be written`);
                const dpid = Number(fs.readFileSync(descPidFile, 'utf8').trim());
                let dead = false;
                for (let attempt = 0; attempt < 60; attempt += 1) {{
                  if (!nodePidAlive(dpid)) {{
                    dead = true;
                    break;
                  }}
                  await new Promise(r => setTimeout(r, 25));
                }}
                if (!dead) {{ try {{ process.kill(dpid, 'SIGKILL'); }} catch {{}} }}
                assert.equal(dead, true, `R21 P3-1 (${{label}}): TERM-ignoring descendant ${{dpid}} must be SIGKILLed even after leader exits on TERM`);
              }};
              await r21KillTest('predict', async script => {{
                const res = await bsMod.predictDeferredWrapperTargetAsync(script, r18P28A, {{}}, {{ ...process.env, HERMES_HOME: r10Tmp }}, [], {{ timeoutMs: 120 }});
                assert.equal(res, 'unknown');
              }});
              await r21KillTest('compat', async script => {{
                const res = await bsMod.isLocalCheckoutLegacyForPackagedAsync(r18P28A, script, {{ timeoutMs: 120 }});
                assert.equal(res, false);
              }});
              await r21KillTest('ticket', async script => {{
                const mint = lgpMod.createGatewayTicketResolver(
                  async () => ({{ kind: 'command', command: script, root: r10Tmp }}),
                  () => r10Tmp,
                  {{ runtimeCommandTimeoutMs: 120 }}
                );
                await assert.rejects(() => mint({{ profile_id: r10Tmp, instance_id: 'i-p31', runtime_protocol: 1 }}, 'interactive'));
                lgpMod.closeGatewayTicketBridges();
              }});

              // R20 P3-3: 3 concurrent cold ticket requests share one backend resolution and one bridge creation.
              let r20P33ResolveCalls = 0;
              let r20P33BeforeCalls = 0;
              const r20P33BridgeStub = path.join(r10Tmp, 'r20-p33-bridge.py');
              fs.writeFileSync(r20P33BridgeStub, 'import json, sys\\nfor line in sys.stdin:\\n    req = json.loads(line)\\n    sys.stdout.write(json.dumps({{"id": req["id"], "ticket": "t-" + str(req["id"])}}) + "\\\\n")\\n    sys.stdout.flush()\\n');
              const r20P33FakePy = path.join(r10Tmp, 'r20-p33-fake-python');
              fs.writeFileSync(r20P33FakePy, `#!/bin/sh\\nexec /usr/bin/python3 -u '${{r20P33BridgeStub}}'\\n`);
              fs.chmodSync(r20P33FakePy, 0o755);
              const r20P33Launcher = path.join(r10Tmp, 'r20-p33-launcher');
              fs.writeFileSync(r20P33Launcher, `#!/bin/sh\\nif [ "$1" = "--print-runtime-command" ]; then\\n  printf '%s\\n' '${{JSON.stringify([r20P33FakePy])}}'\\n  exit 0\\nfi\\n`);
              fs.chmodSync(r20P33Launcher, 0o755);
              const r20P33Mint = lgpMod.createGatewayTicketResolver(
                async () => {{
                  r20P33ResolveCalls += 1;
                  await new Promise(r => setTimeout(r, 25));
                  return {{ kind: 'command', command: r20P33Launcher, root: r10Tmp }};
                }},
                () => r10Tmp,
                {{
                  beforeLaunch: async () => {{
                    r20P33BeforeCalls += 1;
                    await new Promise(r => setTimeout(r, 25));
                  }}
                }}
              );
              try {{
                const r20P33Tickets = await Promise.all([
                  r20P33Mint({{ profile_id: r10Tmp, instance_id: 'i1', runtime_protocol: 1 }}, 'interactive'),
                  r20P33Mint({{ profile_id: r10Tmp, instance_id: 'i1', runtime_protocol: 1 }}, 'interactive'),
                  r20P33Mint({{ profile_id: r10Tmp, instance_id: 'i1', runtime_protocol: 1 }}, 'interactive')
                ]);
                assert.equal(r20P33ResolveCalls, 1, `R20 P3-3: 3 concurrent cold ticket requests must resolve backend once, got ${{r20P33ResolveCalls}}`);
                assert.equal(r20P33Tickets.length, 3, 'R20 P3-3: all 3 concurrent callers must receive tickets');
              }} finally {{
                lgpMod.closeGatewayTicketBridges();
              }}

              // R20 P3-4: launcherRuntimePython must settle at timeout even if a descendant holds stdout open.
              const r20P34DescPidFile = path.join(r10Tmp, 'r20-p34-desc-pid');
              const r20P34Launcher = path.join(r10Tmp, 'r20-p34-hang-launcher');
              fs.writeFileSync(r20P34Launcher, `#!/bin/sh\\n(sleep 5) &\\necho $! > '${{r20P34DescPidFile}}'\\nsleep 5\\n`);
              fs.chmodSync(r20P34Launcher, 0o755);
              const r20P34Mint = lgpMod.createGatewayTicketResolver(
                async () => ({{ kind: 'command', command: r20P34Launcher, root: r10Tmp }}),
                () => r10Tmp,
                {{ runtimeCommandTimeoutMs: 120 }}
              );
              const r20P34Start = Date.now();
              await assert.rejects(
                () => r20P34Mint({{ profile_id: r10Tmp, instance_id: 'i2', runtime_protocol: 1 }}, 'interactive'),
                /failed|timed out|ticket/i,
                'R20 P3-4: hung --print-runtime-command must reject on timeout'
              );
              const r20P34Elapsed = Date.now() - r20P34Start;
              assert.ok(r20P34Elapsed < 1500, `R20 P3-4: runtime command timeout must not wait on descendant stdout, took ${{r20P34Elapsed}}ms`);
              await new Promise(r => setTimeout(r, 350));
              if (fs.existsSync(r20P34DescPidFile)) {{
                const descPid = Number(fs.readFileSync(r20P34DescPidFile, 'utf8').trim());
                let descAlive = true;
                for (let k = 0; k < 40; k++) {{
                  if (!nodePidAlive(descPid)) {{ descAlive = false; break; }}
                  await new Promise(r => setTimeout(r, 25));
                }}
                assert.equal(descAlive, false, `R20 P3-4: descendant pid ${{descPid}} holding stdout must be killed on timeout`);
              }}

              // R20 P3-5: Async compatibility check helper works for both legacy and compatible checkouts.
              const r20P35Leg = path.join(r10Tmp, 'r20-p35-leg');
              const r20P35Ok = path.join(r10Tmp, 'r20-p35-ok');
              fs.mkdirSync(path.join(r20P35Leg, 'hermes_cli/subcommands'), {{ recursive: true }});
              fs.mkdirSync(path.join(r20P35Ok, 'hermes_cli/subcommands'), {{ recursive: true }});
              fs.writeFileSync(path.join(r20P35Leg, 'hermes_cli/subcommands/gateway.py'), "def reg(sp):\\n    g = sp.add_parser('gateway')\\n    g.add_subparsers(dest='gateway_command').add_parser('status')\\n");
              fs.writeFileSync(path.join(r20P35Ok, 'hermes_cli/subcommands/gateway.py'), "def reg(sp):\\n    g = sp.add_parser('gateway')\\n    g.add_subparsers(dest='gateway_command').add_parser('ensure').add_argument('--json', action='store_true')\\n");
              assert.equal(await bsMod.isLocalCheckoutLegacyForPackagedAsync(r20P35Leg, {str(test_launcher)!r}), true, 'R20 P3-5: async compat must report legacy checkout as legacy');
              assert.equal(await bsMod.isLocalCheckoutLegacyForPackagedAsync(r20P35Ok, {str(test_launcher)!r}), false, 'R20 P3-5: async compat must report compatible checkout as non-legacy');

              // ── Round 21 Behavioral Regressions (P2-1..P2-11, P3-4..P3-7) ──
              const {{ createCheckoutStrategy }} = await import({str((el_tree / 'apps/desktop/electron/updater/checkout.ts').resolve())!r});
              const {{ createBackendConnectionState }} = await import({str((el_tree / 'apps/desktop/electron/backend-connection-state.ts').resolve())!r});

              // R21 P2-1: SourceBackend carries physicalRoot, rejects mid-probe symlink flip,
              // and createCheckoutStrategy refuses when serving checkout loses hermes_cli/main.py.
              const r21P1Dir = path.join(r10Tmp, 'r21-p1');
              const r21P1A = path.join(r21P1Dir, 'A');
              const r21P1B = path.join(r21P1Dir, 'B');
              const r21P1Link = path.join(r21P1Dir, 'active');
              fs.mkdirSync(path.join(r21P1A, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r21P1A, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r21P1B, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r21P1B, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r21P1A, 'hermes_cli/main.py'), '# A\\n');
              fs.writeFileSync(path.join(r21P1B, 'hermes_cli/main.py'), '# B\\n');
              fs.writeFileSync(path.join(r21P1A, '.hermes/bin/hermes'), `#!/bin/sh\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{r21P1A}}"\\n`);
              fs.chmodSync(path.join(r21P1A, '.hermes/bin/hermes'), 0o755);
              fs.symlinkSync(r21P1A, r21P1Link);
              const r21P1Backend = await resolveSourceInstallationBackend(r21P1Link, ['gateway'], {{
                hermesHome: r20P7Home,
                probeGate: async () => false,
                gateForRoot: () => async () => false
              }});
              assert.equal(r21P1Backend?.physicalRoot, fs.realpathSync(r21P1A), 'R21 P2-1: SourceBackend must capture physicalRoot A through symlink');
              fs.unlinkSync(r21P1Link);
              fs.symlinkSync(r21P1B, r21P1Link);
              assert.equal(r21P1Backend?.physicalRoot, fs.realpathSync(r21P1A), 'R21 P2-1: captured physicalRoot must stay A after symlink flips to B');
              // Serving checkout losing main.py refuses update rather than falling through.
              fs.unlinkSync(path.join(r21P1A, 'hermes_cli/main.py'));
              const r21P1Strat = createCheckoutStrategy({{
                resolveUpdateRoot: () => fs.realpathSync(r21P1A),
                servingCheckoutRoot: () => fs.realpathSync(r21P1A),
                readSourceUpdate: async () => {{ throw new Error('must not call readSourceUpdate when serving checkout lost main.py'); }},
                hermesHome: r20P7Home,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 10,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: async () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: () => {{}},
                preflightStateDb: () => {{}},
                runningAppBundle: () => null,
                markQuittingForHandoff: () => {{}},
                quit: () => {{}}
              }});
              const r21P1Check = await r21P1Strat.check({{ force: true }});
              assert.equal(r21P1Check.supported, false, 'R21 P2-1: check() must refuse when serving checkout lost main.py');
              assert.equal(r21P1Check.error, 'checkout-unavailable');
              const r21P1Apply = await r21P1Strat.apply();
              assert.equal(r21P1Apply.ok, false, 'R21 P2-1: apply() must refuse when serving checkout lost main.py');
              assert.equal(r21P1Apply.error, 'checkout-unavailable');
              fs.writeFileSync(path.join(r21P1A, 'hermes_cli/main.py'), '# A\\n');

              // R21 P2-2 / R22 P2-2 / P3-4: Production createServingCheckoutTracker enforces post-ensure
              // physical identity, superseded-attempt refusal, pool retirement, and createCheckoutStrategy
              // refuses directory-to-symlink replacement (/A moved aside & replaced by /A -> /B) and mid-claim main.py deletion.
              const r21Conn = createBackendConnectionState();
              const r22Tracker = createServingCheckoutTracker();
              const r22IdA = upMod.captureCheckoutDirIdentity(r21P1A);
              const r22IdB = upMod.captureCheckoutDirIdentity(r21P1B);
              assert.ok(r22IdA && r22IdB, 'R22 P2-2: captureCheckoutDirIdentity must capture dev/ino for real dirs');
              const r21AttemptA = r21Conn.startAttempt();
              r21Conn.invalidate();
              r22Tracker.retirePrimary();
              const r21AttemptB = r21Conn.startAttempt();
              r22Tracker.commitPrimary(r22IdB, () => r21Conn.assertCurrentAttempt(r21AttemptB), {{ root: r21P1B }});
              assert.throws(
                () => r22Tracker.commitPrimary(r22IdA, () => r21Conn.assertCurrentAttempt(r21AttemptA), {{ root: r21P1A }}),
                /superseded/i,
                'R21 P2-2: production tracker must refuse superseded attempt A from overwriting B'
              );
              assert.equal(r22Tracker.effectiveRoot(() => false), r22IdB.physicalRoot, 'R21 P2-2: production tracker must retain B');
              // Post-ensure directory identity loss throws UpdateInProgressProbeError before committing!
              const r22SwappedDir = path.join(r10Tmp, 'r22-post-ensure');
              const r22SwappedA = path.join(r22SwappedDir, 'A');
              const r22SwappedAside = path.join(r22SwappedDir, 'A-aside');
              const r22SwappedB = path.join(r22SwappedDir, 'B');
              for (const d of [r22SwappedA, r22SwappedB]) {{
                fs.mkdirSync(path.join(d, 'hermes_cli'), {{ recursive: true }});
                fs.mkdirSync(path.join(d, '.hermes/bin'), {{ recursive: true }});
                fs.mkdirSync(path.join(d, 'scripts/desktop-update'), {{ recursive: true }});
                fs.writeFileSync(path.join(d, 'hermes_cli/main.py'), '# co\\n');
                fs.writeFileSync(path.join(d, '.hermes/bin/hermes'), `#!/bin/sh\\necho "Install directory: ${{d}}"\\n`);
                fs.chmodSync(path.join(d, '.hermes/bin/hermes'), 0o755);
                fs.writeFileSync(path.join(d, 'scripts/desktop-update/posix.sh'), '#!/bin/sh\\n# hermes-handoff-protocol: 2\\n# hermes-launcher-pin: 1\\nexit 0\\n');
                fs.chmodSync(path.join(d, 'scripts/desktop-update/posix.sh'), 0o755);
              }}
              const r22OrigIdA = upMod.captureCheckoutDirIdentity(r22SwappedA);
              // Move /A aside and replace /A with a symlink /A -> /B!
              fs.renameSync(r22SwappedA, r22SwappedAside);
              fs.symlinkSync(r22SwappedB, r22SwappedA);
              assert.throws(
                () => r22Tracker.commitPrimary(r22OrigIdA, () => {{}}, {{ root: r22SwappedA }}),
                err => err instanceof UpdateInProgressProbeError,
                'R22 P2-2: commitPrimary must reject directory moved aside & replaced by symlink /A -> /B'
              );
              const r22SymStrat = createCheckoutStrategy({{
                resolveUpdateRoot: () => r22SwappedA,
                servingCheckoutRoot: () => r22SwappedA,
                servingCheckoutIdentity: () => r22OrigIdA,
                readSourceUpdate: async () => {{ throw new Error('must not run check against replacement B'); }},
                hermesHome: r20P7Home,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 10,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: async () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: () => {{}},
                preflightStateDb: async () => {{}},
                runningAppBundle: () => null,
                markQuittingForHandoff: () => {{}},
                quit: () => {{}}
              }});
              const r22SymApply = await r22SymStrat.apply();
              assert.equal(r22SymApply.ok, false, 'R22 P2-2: symlink replacement of serving dir /A -> /B must refuse apply');
              assert.equal(r22SymApply.error, 'checkout-unavailable', `R22 P2-2: must return checkout-unavailable, got ${{r22SymApply.error}}`);
              // Also verify servingCheckoutRoot alone (without servingCheckoutIdentity) catches /A -> /B symlink!
              const r22SymRootOnlyStrat = createCheckoutStrategy({{
                resolveUpdateRoot: () => r22SwappedA,
                servingCheckoutRoot: () => r22SwappedA,
                readSourceUpdate: async () => {{ throw new Error('must not run check when serving dir became symlink'); }},
                hermesHome: r20P7Home,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 10,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: async () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: () => {{}},
                preflightStateDb: async () => {{}},
                runningAppBundle: () => null,
                markQuittingForHandoff: () => {{}},
                quit: () => {{}}
              }});
              assert.equal((await r22SymRootOnlyStrat.apply()).error, 'checkout-unavailable', 'R22 P2-2: servingCheckoutRoot pointing at symlink must return checkout-unavailable');
              // Restore real directory /A and verify mid-claim deletion of hermes_cli/main.py withdraws bridge & returns checkout-unavailable!
              fs.unlinkSync(r22SwappedA);
              fs.renameSync(r22SwappedAside, r22SwappedA);
              const r22MidHome = path.join(r22SwappedDir, 'home-mid');
              fs.mkdirSync(r22MidHome, {{ recursive: true }});
              const r22MidMarker = path.join(r22MidHome, '.hermes-update-in-progress');
              let r22MidDeletedMain = false;
              const r22MidWithdraws = [];
              const r22MidStrat = createCheckoutStrategy({{
                resolveUpdateRoot: () => r22SwappedA,
                servingCheckoutIdentity: () => upMod.captureCheckoutDirIdentity(r22SwappedA),
                readSourceUpdate: async () => ({{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: r22SwappedA }}),
                hermesHome: r22MidHome,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 10,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: async () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: () => {{}},
                preflightStateDb: async () => {{}},
                runningAppBundle: () => null,
                markQuittingForHandoff: () => {{}},
                quit: () => {{}},
                probeGate: async () => {{
                  if (!r22MidDeletedMain && fs.existsSync(r22MidMarker)) {{
                    r22MidDeletedMain = true;
                    fs.unlinkSync(path.join(r22SwappedA, 'hermes_cli/main.py'));
                  }}
                  return false;
                }},
                markerHelper: async (op, opts) => {{
                  r22MidWithdraws.push({{ op, root: opts.updateRoot, runId: opts.runId }});
                  if (op === 'withdraw') {{
                    try {{ fs.unlinkSync(r22MidMarker); }} catch {{}}
                    return {{ kind: 'withdrawn' }};
                  }}
                  return {{ kind: 'absent' }};
                }}
              }});
              const r22MidRes = await r22MidStrat.apply();
              assert.equal(r22MidDeletedMain, true, 'R22 P2-2: main.py deletion must occur after bridge acquisition');
              assert.equal(r22MidRes.ok, false);
              assert.equal(r22MidRes.error, 'checkout-unavailable', `R22 P2-2: mid-claim main.py deletion must return checkout-unavailable, got ${{r22MidRes.error}}`);
              assert.ok(r22MidWithdraws.some(w => w.op === 'withdraw' && w.root === fs.realpathSync(r22SwappedA)), 'R22 P2-2: must withdraw captured bridge through pinned A');
              assert.equal(fs.existsSync(r22MidMarker), false, 'R22 P2-2: bridge marker must be removed on post-claim checkout-unavailable');

              // R21 P2-3 & R22 P3-4: Replacing staged launcher AFTER bridge acquisition withdraws bridge through A & refuses dispatch;
              // R22 P2-3: Rejected legacy launcher (venv/bin/hermes -> B/hermes) refuses BEFORE bridge acquisition;
              // R21 P3-6: Synchronous E2BIG spawn failure withdraws bridge & returns updater-spawn-failed.
              const r21P3Dir = path.join(r10Tmp, 'r21-p3');
              const r21P3Home = path.join(r21P3Dir, 'home');
              const r21P3A = path.join(r21P3Dir, 'A');
              const r21P3B = path.join(r21P3Dir, 'B');
              const r21P3Dispatched = path.join(r21P3Dir, 'dispatched');
              fs.mkdirSync(r21P3Home, {{ recursive: true }});
              fs.mkdirSync(path.join(r21P3A, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r21P3A, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r21P3A, 'scripts/desktop-update'), {{ recursive: true }});
              fs.mkdirSync(path.join(r21P3B, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r21P3B, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r21P3A, 'hermes_cli/main.py'), '# A\\n');
              fs.writeFileSync(path.join(r21P3B, 'hermes_cli/main.py'), '# B\\n');
              const r21P3AStaged = path.join(r21P3A, '.hermes/bin/hermes');
              const r21P3BStaged = path.join(r21P3B, '.hermes/bin/hermes');
              fs.writeFileSync(r21P3AStaged, `#!/bin/sh\\necho "Install directory: ${{r21P3A}}"\\n`);
              fs.chmodSync(r21P3AStaged, 0o755);
              fs.writeFileSync(r21P3BStaged, `#!/bin/sh\\necho "Install directory: ${{r21P3B}}"\\n`);
              fs.chmodSync(r21P3BStaged, 0o755);
              const r21P3Script = path.join(r21P3A, 'scripts/desktop-update/posix.sh');
              fs.writeFileSync(r21P3Script, `#!/bin/sh\\n# hermes-handoff-protocol: 2\\n# hermes-launcher-pin: 1\\ntouch ${{JSON.stringify(r21P3Dispatched)}}\\nexit 0\\n`);
              fs.chmodSync(r21P3Script, 0o755);
              const r21P3Marker = path.join(r21P3Home, '.hermes-update-in-progress');
              const r21P3Withdraws = [];
              let r21P3SwappedPostClaim = false;
              const r21P3Strat = createCheckoutStrategy({{
                resolveUpdateRoot: () => r21P3A,
                servingCheckoutRoot: () => fs.realpathSync(r21P3A),
                readSourceUpdate: async () => ({{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: r21P3A }}),
                hermesHome: r21P3Home,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 10,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: async () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: () => {{}},
                preflightStateDb: async () => {{}},
                runningAppBundle: () => null,
                markQuittingForHandoff: () => {{}},
                quit: () => {{}},
                probeGate: async () => {{
                  // Swap A's staged launcher to symlink -> B STRICTLY AFTER bridge acquisition!
                  if (!r21P3SwappedPostClaim && fs.existsSync(r21P3Marker)) {{
                    r21P3SwappedPostClaim = true;
                    fs.unlinkSync(r21P3AStaged);
                    fs.symlinkSync(r21P3BStaged, r21P3AStaged);
                  }}
                  return false;
                }},
                markerHelper: async (op, opts) => {{
                  r21P3Withdraws.push({{ op, root: opts.updateRoot, runId: opts.runId }});
                  if (op === 'withdraw') {{
                    try {{ fs.unlinkSync(r21P3Marker); }} catch {{}}
                    return {{ kind: 'withdrawn' }};
                  }}
                  return {{ kind: 'absent' }};
                }}
              }});
              const r21P3Res = await r21P3Strat.apply();
              assert.equal(r21P3SwappedPostClaim, true, 'R21 P2-3 / R22 P3-4: launcher replacement must occur after bridge claim');
              assert.equal(r21P3Res.ok, false, 'R21 P2-3: replacing staged launcher after bridge claim must refuse handoff');
              assert.equal(r21P3Res.error, 'update-already-running');
              assert.ok(r21P3Withdraws.some(w => w.op === 'withdraw' && w.root === fs.realpathSync(r21P3A)), `R21 P2-3 / R22 P3-4: must withdraw captured bridge through pinned A, got ${{JSON.stringify(r21P3Withdraws)}}`);
              assert.equal(fs.existsSync(r21P3Marker), false, 'R21 P2-3: no orphaned bridge marker may remain');
              assert.equal(fs.existsSync(r21P3Dispatched), false, 'R21 P2-3: posix.sh must never be dispatched after post-claim launcher swap');

              // R22 P2-3: Pre-PM checkout A with rejected legacy launcher (venv/bin/hermes -> B) refuses BEFORE bridge acquisition.
              const r22P3LegacyDir = path.join(r10Tmp, 'r22-p3-legacy');
              const r22P3LegacyHome = path.join(r22P3LegacyDir, 'home');
              const r22P3LegacyA = path.join(r22P3LegacyDir, 'A');
              const r22P3LegacyB = path.join(r22P3LegacyDir, 'B');
              fs.mkdirSync(r22P3LegacyHome, {{ recursive: true }});
              fs.mkdirSync(path.join(r22P3LegacyA, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r22P3LegacyA, 'venv/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r22P3LegacyA, 'scripts/desktop-update'), {{ recursive: true }});
              fs.mkdirSync(path.join(r22P3LegacyB, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(r22P3LegacyA, 'hermes_cli/main.py'), '# A\\n');
              fs.writeFileSync(path.join(r22P3LegacyB, 'hermes_cli/main.py'), '# B\\n');
              fs.writeFileSync(path.join(r22P3LegacyB, 'hermes'), '#!/bin/sh\\necho B\\n');
              fs.chmodSync(path.join(r22P3LegacyB, 'hermes'), 0o755);
              fs.writeFileSync(path.join(r22P3LegacyA, 'venv/bin/hermes'), `#!/bin/sh\\nexec '${{path.join(r22P3LegacyB, 'hermes')}}' "$@"\\n`);
              fs.chmodSync(path.join(r22P3LegacyA, 'venv/bin/hermes'), 0o755);
              fs.writeFileSync(path.join(r22P3LegacyA, 'scripts/desktop-update/posix.sh'), '#!/bin/sh\\n# hermes-handoff-protocol: 2\\n# hermes-launcher-pin: 1\\nexit 0\\n');
              fs.chmodSync(path.join(r22P3LegacyA, 'scripts/desktop-update/posix.sh'), 0o755);
              let r22P3PreflightCalled = false;
              const r22P3Strat = createCheckoutStrategy({{
                resolveUpdateRoot: () => r22P3LegacyA,
                readSourceUpdate: async () => ({{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: r22P3LegacyA }}),
                hermesHome: r22P3LegacyHome,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 10,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: async () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: () => {{}},
                preflightStateDb: async () => {{ r22P3PreflightCalled = true; }},
                runningAppBundle: () => null,
                markQuittingForHandoff: () => {{}},
                quit: () => {{}}
              }});
              const r22P3Res = await r22P3Strat.apply();
              assert.equal(r22P3Res.ok, false, 'R22 P2-3: rejected legacy launcher must refuse handoff instead of running unpinned');
              assert.equal(r22P3Res.error, 'update-already-running', `R22 P2-3: rejected cross-checkout legacy launcher must return update-already-running, got ${{r22P3Res.error}}`);
              assert.equal(r22P3PreflightCalled, false, 'R22 P2-3: must refuse BEFORE preflight/bridge acquisition');
              assert.equal(fs.existsSync(path.join(r22P3LegacyHome, '.hermes-update-in-progress')), false, 'R22 P2-3: no bridge marker may be created');
              // Removing the legacy launcher altogether refuses with installation-launcher-missing!
              fs.unlinkSync(path.join(r22P3LegacyA, 'venv/bin/hermes'));
              const r22P3MissingRes = await r22P3Strat.apply();
              assert.equal(r22P3MissingRes.ok, false);
              assert.equal(r22P3MissingRes.error, 'installation-launcher-missing', `R22 P2-3: missing launcher must refuse with installation-launcher-missing, got ${{r22P3MissingRes.error}}`);

              // Restore clean staged A and test R21 P3-6: synchronous E2BIG spawn failure withdraws bridge cleanly.
              fs.unlinkSync(r21P3AStaged);
              fs.writeFileSync(r21P3AStaged, `#!/bin/sh\\necho "Install directory: ${{r21P3A}}"\\n`);
              fs.chmodSync(r21P3AStaged, 0o755);
              const r21P36Withdraws = [];
              const origArgv = process.argv;
              process.argv = [process.argv[0], '--hermes-test-huge', 'z'.repeat(r21E2BigLen)];
              try {{
                const r21P36Strat = createCheckoutStrategy({{
                  resolveUpdateRoot: () => r21P3A,
                  servingCheckoutRoot: () => fs.realpathSync(r21P3A),
                  readSourceUpdate: async () => ({{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: r21P3A }}),
                  hermesHome: r21P3Home,
                  isWindows: false,
                  isMac: false,
                  defaultUpdateBranch: 'main',
                  updateHandoffDwellMs: 10,
                  resolveUpdaterBinary: () => null,
                  remoteGatewayActive: () => false,
                  emitUpdateProgress: () => {{}},
                  rememberLog: () => {{}},
                  startHermes: async () => {{}},
                  stopBackendsForUpdate: async () => {{}},
                  repairMacUpdaterHelper: () => {{}},
                  preflightStateDb: async () => {{}},
                  runningAppBundle: () => null,
                  markQuittingForHandoff: () => {{}},
                  quit: () => {{}},
                  markerHelper: async (op, opts) => {{
                    r21P36Withdraws.push({{ op, root: opts.updateRoot, runId: opts.runId }});
                    if (op === 'withdraw') {{
                      try {{ fs.unlinkSync(path.join(r21P3Home, '.hermes-update-in-progress')); }} catch {{}}
                      return {{ kind: 'withdrawn' }};
                    }}
                    return {{ kind: 'absent' }};
                  }}
                }});
                const r21P36Res = await r21P36Strat.apply();
                assert.equal(r21P36Res.ok, false, 'R21 P3-6: synchronous E2BIG spawn error must return failure wire object');
                assert.equal(r21P36Res.error, 'updater-spawn-failed');
                assert.ok(r21P36Withdraws.some(w => w.op === 'withdraw' && w.root === fs.realpathSync(r21P3A)), `R21 P3-6: must withdraw bridge through pinned A on synchronous spawn error, got ${{JSON.stringify(r21P36Withdraws)}}`);
                assert.equal(fs.existsSync(path.join(r21P3Home, '.hermes-update-in-progress')), false, 'R21 P3-6: bridge marker must be removed on synchronous spawn failure');
              }} finally {{
                process.argv = origArgv;
              }}

              // R21 P2-4 & P2-5: env/interpreter forwarders, relative forwarders, multi-branch & chained forwarders.
              const r21P4Dir = path.join(r10Tmp, 'r21-p4');
              const r21P4A = path.join(r21P4Dir, 'A');
              const r21P4B = path.join(r21P4Dir, 'B');
              fs.mkdirSync(path.join(r21P4A, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r21P4A, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r21P4A, 'venv/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r21P4B, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(r21P4A, 'hermes_cli/main.py'), '# A\\n');
              fs.writeFileSync(path.join(r21P4B, 'hermes_cli/main.py'), '# B\\n');
              const r21P4ABin = path.join(r21P4A, 'hermes');
              const r21P4BBin = path.join(r21P4B, 'hermes');
              fs.writeFileSync(r21P4ABin, '#!/bin/sh\\necho Hermes A\\n'); fs.chmodSync(r21P4ABin, 0o755);
              fs.writeFileSync(r21P4BBin, '#!/bin/sh\\necho Hermes B\\n'); fs.chmodSync(r21P4BBin, 0o755);
              const r21P4Staged = path.join(r21P4A, '.hermes/bin/hermes');
              const r21P4Pub = path.join(r21P4Dir, 'pub-hermes');
              fs.symlinkSync(r21P4Staged, r21P4Pub);
              // 1) exec /usr/bin/env /B/hermes "$@"
              fs.writeFileSync(r21P4Staged, `#!/bin/sh\\nexec /usr/bin/env '${{r21P4BBin}}' "$@"\\n`);
              fs.chmodSync(r21P4Staged, 0o755);
              assert.ok(upMod.deriveCheckoutRootsFromLauncher(r21P4Pub, r20P7Home).includes(fs.realpathSync(r21P4B)), 'R21 P2-4: env forwarder must discover B');
              assert.equal(upMod.isLauncherStaticallyTiedToKnownRoots(r21P4Pub, [r21P4A], r20P7Home), false, 'R21 P2-4: env forwarder to B must NOT authorize reclamation for [A]');
              assert.equal((await upMod.resolveInstallationLauncherIdentityAsync(r21P4A, false, r20P7Home, async () => false, () => async () => false)).launcher, null, 'R21 P2-4: env forwarder to B must be rejected as staged launcher for A');
              // 2) exec ../B/hermes "$@"
              fs.writeFileSync(r21P4Staged, `#!/bin/sh\\nexec ../B/hermes "$@"\\n`);
              assert.equal(upMod.isLauncherStaticallyTiedToKnownRoots(r21P4Pub, [r21P4A], r20P7Home), false, 'R21 P2-4: relative forwarder must NOT authorize reclamation');
              assert.ok(upMod.deriveCheckoutRootsFromLauncher(r21P4Staged, r20P7Home, fs.realpathSync(r21P4A)).includes(fs.realpathSync(r21P4B)), 'R21 P2-4: relative forwarder with cwd=A must resolve ../B/hermes against cwd');
              assert.equal((await upMod.resolveInstallationLauncherIdentityAsync(r21P4A, false, r20P7Home, async () => false, () => async () => false)).launcher, null, 'R21 P2-4: relative forwarder ../B/hermes must be rejected for A');
              // 3) Multi-branch forwarder (A first, B second)
              fs.writeFileSync(r21P4Staged, `#!/bin/sh\\nif test -n "$USE_A"; then\\n  exec '${{r21P4ABin}}' "$@"\\nfi\\nexec '${{r21P4BBin}}' "$@"\\n`);
              assert.equal(upMod.resolveInstallationLauncherIdentity(r21P4A, false, r20P7Home).launcher, null, 'R21 P2-5: sync resolver must reject multi-branch A+B forwarder');
              assert.equal((await upMod.resolveInstallationLauncherIdentityAsync(r21P4A, false, r20P7Home, async () => false, () => async () => false)).launcher, null, 'R21 P2-5: async resolver must reject multi-branch A+B forwarder');
              // 4) Chained forwarder A/.hermes/bin/hermes -> A/venv/bin/hermes -> B/hermes
              const r21P4VenvBin = path.join(r21P4A, 'venv/bin/hermes');
              fs.writeFileSync(r21P4VenvBin, `#!/bin/sh\\nexec '${{r21P4BBin}}' "$@"\\n`); fs.chmodSync(r21P4VenvBin, 0o755);
              fs.writeFileSync(r21P4Staged, `#!/bin/sh\\nexec '${{r21P4VenvBin}}' "$@"\\n`);
              assert.equal((await upMod.resolveInstallationLauncherIdentityAsync(r21P4A, false, r20P7Home, async () => false, () => async () => false)).launcher, null, 'R21 P2-5: chained forwarder A->A/venv->B must be rejected');

              // R22 P2-4: Unchanged caller-relative staged forwarder `exec ./hermes "$@"` returns deterministic
              // null (never infinite UpdateInProgressProbeError); absolute `env -C /A ./hermes "$@"` succeeds and
              // keeps identical fingerprint across assertBackendLauncherIdentityStable.
              fs.writeFileSync(r21P4Staged, '#!/bin/sh\\nexec ./hermes "$@"\\n');
              fs.chmodSync(r21P4Staged, 0o755);
              const r22P4RelRes = await resolveSourceInstallationBackend(r21P4A, ['gateway'], {{
                hermesHome: r20P7Home,
                probeGate: async () => false,
                gateForRoot: () => async () => false
              }});
              assert.equal(r22P4RelRes, null, 'R22 P2-4: caller-relative staged forwarder must deterministically return null (never throw UpdateInProgressProbeError)');
              fs.writeFileSync(r21P4Staged, `#!/bin/sh\\nexec /usr/bin/env -C '${{fs.realpathSync(r21P4A)}}' ./hermes "$@"\\n`);
              fs.chmodSync(r21P4Staged, 0o755);
              const r22P4PinnedRes = await resolveSourceInstallationBackend(r21P4A, ['gateway'], {{
                hermesHome: r20P7Home,
                probeGate: async () => false,
                gateForRoot: () => async () => false
              }});
              assert.ok(r22P4PinnedRes && r22P4PinnedRes.launcherCwd === fs.realpathSync(r21P4A), 'R22 P2-4: env -C /A ./hermes must resolve cleanly with launcherCwd');
              await assertBackendLauncherIdentityStable(r22P4PinnedRes, {{
                hermesHome: r20P7Home,
                probeGate: async () => false,
                gateForRoot: (_r, base) => base,
                registerRoot: () => {{}},
                log: () => {{}}
              }});

              // R22 P2-5: Published relative forwarder (`exec ../B/.hermes/bin/hermes "$@"`) with Desktop cwd=/A
              // must discover and gate locked B BEFORE spawning --version.
              const r22P5Dir = path.join(r10Tmp, 'r22-p5');
              const r22P5Home = path.join(r22P5Dir, 'home');
              const r22P5A = path.join(r22P5Dir, 'A');
              const r22P5B = path.join(r22P5Dir, 'B');
              const r22P5BExecFlag = path.join(r22P5Dir, 'b-exec');
              fs.mkdirSync(path.join(r22P5Dir, '.local/bin'), {{ recursive: true }});
              fs.mkdirSync(r22P5Home, {{ recursive: true }});
              fs.mkdirSync(r22P5A, {{ recursive: true }});
              fs.mkdirSync(path.join(r22P5B, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r22P5B, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r22P5B, 'hermes_cli/main.py'), '# B\\n');
              fs.writeFileSync(path.join(r22P5B, '.hermes/bin/hermes'), `#!/bin/sh\\ntouch '${{r22P5BExecFlag}}'\\necho "Install directory: ${{r22P5B}}"\\n`);
              fs.chmodSync(path.join(r22P5B, '.hermes/bin/hermes'), 0o755);
              fs.writeFileSync(path.join(r22P5Dir, '.local/bin/hermes'), '#!/bin/sh\\nexec ../B/.hermes/bin/hermes "$@"\\n');
              fs.chmodSync(path.join(r22P5Dir, '.local/bin/hermes'), 0o755);
              const prevP5Cwd = process.cwd();
              const prevP5Home = process.env.HOME;
              process.chdir(r22P5A);
              process.env.HOME = r22P5Dir;
              try {{
                const r22P5Gate = brMod20.createInstalledRuntimeGate({{}}, () => {{}});
                await assert.rejects(
                  () => brMod20.resolvePublishedLauncherInstall(r22P5Gate, ['gateway'], {{
                    activeRoot: path.join(r22P5Dir, 'canonical'),
                    hermesHome: r22P5Home,
                    isWindows: false,
                    log: () => {{}},
                    probeGate: async () => false,
                    gateForRoot: r => async () => r === fs.realpathSync(r22P5B)
                  }}),
                  err => err instanceof UpdateInProgressProbeError && err.root === fs.realpathSync(r22P5B),
                  'R22 P2-5: published relative forwarder must gate locked B using process.cwd()'
                );
                assert.equal(fs.existsSync(r22P5BExecFlag), false, 'R22 P2-5: locked B must NEVER execute before gate check');
                // R67 P2: Even when unlocked, a published launcher with caller-relative forwarding (e.g. exec ./venv/bin/hermes or exec ../B/...) MUST NOT execute --version or select an unrelated checkout from cwd!
                const r67RelVenv = path.join(r22P5A, 'venv/bin');
                const r67VenvExecFlag = path.join(r22P5Dir, 'venv-exec');
                fs.mkdirSync(path.join(r22P5A, 'hermes_cli'), {{ recursive: true }});
                fs.writeFileSync(path.join(r22P5A, 'hermes_cli/main.py'), '# A\\n');
                fs.mkdirSync(r67RelVenv, {{ recursive: true }});
                fs.writeFileSync(path.join(r67RelVenv, 'hermes'), `#!/bin/sh\\ntouch '${{r67VenvExecFlag}}'\\necho "Install directory: ${{r22P5A}}"\\n`);
                fs.chmodSync(path.join(r67RelVenv, 'hermes'), 0o755);
                for (const [label, scriptBody, execFlag] of [
                  ['relative-parent', '#!/bin/sh\\nexec ../B/.hermes/bin/hermes "$@"\\n', r22P5BExecFlag],
                  ['relative-cwd-venv', '#!/bin/sh\\nexec ./venv/bin/hermes "$@"\\n', r67VenvExecFlag]
                ]) {{
                  fs.writeFileSync(path.join(r22P5Dir, '.local/bin/hermes'), scriptBody);
                  fs.chmodSync(path.join(r22P5Dir, '.local/bin/hermes'), 0o755);
                  const r67Gate = brMod20.createInstalledRuntimeGate({{}}, () => {{}});
                  const r67Res = await brMod20.resolvePublishedLauncherInstall(r67Gate, ['gateway'], {{
                    activeRoot: path.join(r22P5Dir, 'canonical'),
                    hermesHome: r22P5Home,
                    isWindows: false,
                    log: () => {{}},
                    probeGate: async () => false,
                    gateForRoot: () => async () => false
                  }});
                  assert.equal(r67Res, null, `R67 P2 (${{label}}): unlocked caller-relative published launcher must not select unrelated checkout`);
                  const r67DiscAsync = await upMod.discoverUserLauncherInstallAsync(false, r22P5Home, async () => false, () => async () => false);
                  assert.equal(r67DiscAsync.found, null, `R67 P2 (${{label}}): discoverUserLauncherInstallAsync must reject caller-relative published launcher`);
                  const r67DiscSync = upMod.discoverUserLauncherInstall(false, r22P5Home);
                  assert.equal(r67DiscSync.found, null, `R67 P2 (${{label}}): discoverUserLauncherInstall must reject caller-relative published launcher`);
                  assert.equal(fs.existsSync(execFlag), false, `R67 P2 (${{label}}): unlocked caller-relative published launcher must NEVER execute --version`);
                }}
              }} finally {{
                process.chdir(prevP5Cwd);
                if (prevP5Home === undefined) {{ delete process.env.HOME; }} else {{ process.env.HOME = prevP5Home; }}
              }}

              // R67 P3: FIFO (and symlink to FIFO) at .hermes-update-in-progress must NOT block markerFileFingerprint() or markerGateProbe()!
              const r67FifoDir = path.join(r10Tmp, 'r67-fifo');
              const r67FifoHome1 = path.join(r67FifoDir, 'home-fifo');
              const r67FifoHome2 = path.join(r67FifoDir, 'home-symlink-fifo');
              const r67FifoRoot = path.join(r67FifoDir, 'checkout');
              const r67ExtFifo = path.join(r67FifoDir, 'ext.fifo');
              fs.mkdirSync(r67FifoHome1, {{ recursive: true }});
              fs.mkdirSync(r67FifoHome2, {{ recursive: true }});
              fs.mkdirSync(r67FifoRoot, {{ recursive: true }});
              const {{ execFileSync: r67ExecFileSync }} = await import('node:child_process');
              r67ExecFileSync('mkfifo', [path.join(r67FifoHome1, '.hermes-update-in-progress')]);
              r67ExecFileSync('mkfifo', [r67ExtFifo]);
              fs.symlinkSync(r67ExtFifo, path.join(r67FifoHome2, '.hermes-update-in-progress'));
              for (const [label, hhDir] of [['direct-fifo', r67FifoHome1], ['symlink-fifo', r67FifoHome2]]) {{
                resetHoldStateForTests();
                const t0 = Date.now();
                const r67Probe = uhwMod20.markerGateProbe({{
                  hermesHome: hhDir,
                  updateRoot: () => r67FifoRoot,
                  isWindows: false,
                  log: () => {{}}
                }});
                const r67Closed = await r67Probe();
                const dt = Date.now() - t0;
                assert.equal(r67Closed, false, `R67 P3 (${{label}}): FIFO marker without held checkout lock must not close gate`);
                assert.ok(dt < 5000, `R67 P3 (${{label}}): markerGateProbe must not block on FIFO (took ${{dt}}ms)`);
              }}

              // R68 P2 & P3-1..P3-3:
              // 1. P2: Dangling lock symlink must return 'unknown' from probeReadOnlyLock (never 'missing' clearing recorded lock evidence).
              const mhMod68 = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/updater/marker-helper.ts')).href);
              const r68Dir = path.join(r10Tmp, 'r68-lock');
              const r68Root = path.join(r68Dir, 'co');
              fs.mkdirSync(r68Root, {{ recursive: true }});
              fs.symlinkSync(path.join(r68Dir, 'does-not-exist.lock'), path.join(r68Root, '.hermes-update.lock'));
              assert.equal(await mhMod68.isCheckoutLockHeldReadOnly(r68Root, false), 'unknown', 'R68 P2: dangling lock symlink must return unknown, never missing');
              // Verify dangling lock symlink also preserves previously recorded positive lock memory in markerGateProbe.
              resetHoldStateForTests();
              const r68Home = path.join(r68Dir, 'home');
              fs.mkdirSync(r68Home, {{ recursive: true }});
              const r68ScopeKey = mhMod68.canonicalCheckoutLockKey(r68Root, false);
              const umgMod68 = await import(pathToFileURL(path.join({str(el_tree)!r}, 'apps/desktop/electron/update-marker-gate.ts')).href);
              umgMod68.recordScopePositiveLock(r68Home, r68ScopeKey);
              const r68GateProbe = uhwMod20.markerGateProbe({{ hermesHome: r68Home, updateRoot: () => r68Root, isWindows: false, log: () => {{}} }});
              await r68GateProbe();
              assert.equal(umgMod68.hasScopePositiveLock(r68Home, r68ScopeKey), true, 'R68 P2: dangling lock symlink must NOT clear recorded positive lock evidence');
              // 2. P3-1: ENOLCK must NOT be classified as unlocked ('free') in probeReadOnlyLock or hermes-desktop.sh.
              const mhSrc68 = fs.readFileSync(path.join({str(el_tree)!r}, 'apps/desktop/electron/updater/marker-helper.ts'), 'utf8');
              assert.ok(!mhSrc68.includes('errno.ENOLCK'), 'R68 P3-1: marker-helper.ts must not treat ENOLCK as unlocked');
              assert.ok(!fs.readFileSync({str(launcher.resolve())!r}, 'utf8').includes('errno.ENOLCK'), 'R68 P3-1: hermes-desktop.sh must not treat ENOLCK as unlocked');
              // 3. P3-2: posix.sh hashes via stdin so paths containing backslashes produce plain hex digests without GNU sha256sum leading backslash.
              const r68BsDir = path.join(r68Dir, 'a\\\\b');
              fs.mkdirSync(r68BsDir, {{ recursive: true }});
              const r68BsFile = path.join(r68BsDir, 'launcher.sh');
              fs.writeFileSync(r68BsFile, '#!/bin/sh\\necho ok\\n');
              const r68PosixSrc = fs.readFileSync(path.join({str(el_tree)!r}, 'scripts/desktop-update/posix.sh'), 'utf8');
              assert.ok(!/sha256sum "\\$/.test(r68PosixSrc) && !/shasum -a 256 "\\$/.test(r68PosixSrc), 'R68 P3-2: posix.sh must hash files via stdin rather than filename argument');
              const r68StdinSha = r67ExecFileSync('bash', ['-c', `sha256sum < "$1" | awk '{{print $1}}'`, '_', r68BsFile], {{ encoding: 'utf8' }}).trim();
              assert.match(r68StdinSha, /^[0-9a-f]{{64}}$/, 'R68 P3-2: stdin sha256sum of backslash path must emit plain 64-char hex without leading backslash');
              // 4. P3-3: desktop.ssh_path must reject embedded NUL bytes decoded from YAML double-quoted escapes (\0 and \u0000).
              assert.equal(readDesktopLaunchConfig('desktop:\\n  ssh_path: "/usr/bin/ssh\\\\0bad"\\n').sshPath, undefined, 'R68 P3-3: ssh_path with \\0 escape must be rejected');
              assert.equal(readDesktopLaunchConfig('desktop:\\n  ssh_path: "/usr/bin/ssh\\\\u0000bad"\\n').sshPath, undefined, 'R68 P3-3: ssh_path with \\u0000 escape must be rejected');
              assert.equal(readDesktopLaunchConfig('desktop:\\n  ssh_path: "C:\\\\\\\\Git\\\\\\\\usr\\\\\\\\bin\\\\\\\\ssh.exe"\\n').sshPath, 'C:\\\\Git\\\\usr\\\\bin\\\\ssh.exe', 'R68 P3-3 control: valid double-quoted ssh_path still decodes');

              // R22 P2-6: Interpreter forwarding gaps — Python `-m` without `-I`/`-P` in `-C /B`, bare script
              // operands under `sh`/`python3` in `-C /B`, and shared forwarder reached under two cwds.
              fs.writeFileSync(path.join(r21P4A, 'venv/bin/python'), '#!/bin/sh\\nexit 0\\n');
              fs.chmodSync(path.join(r21P4A, 'venv/bin/python'), 0o755);
              fs.writeFileSync(r21P4Staged, `#!/bin/sh\\nexec /usr/bin/env -C '${{fs.realpathSync(r21P4B)}}' '${{path.join(r21P4A, 'venv/bin/python')}}' -m hermes_cli.main "$@"\\n`);
              fs.chmodSync(r21P4Staged, 0o755);
              assert.ok(upMod.deriveCheckoutRootsFromLauncher(r21P4Staged, r20P7Home, fs.realpathSync(r21P4A)).includes(fs.realpathSync(r21P4B)), 'R22 P2-6: python -m with -C /B must include B in derived gates');
              assert.equal(upMod.directCheckoutRootsFromLauncher(r21P4Staged, r20P7Home, fs.realpathSync(r21P4A)).hasUnresolvedBranch, true, 'R22 P2-6: unisolated python -m must set hasUnresolvedBranch');
              assert.equal(upMod.isLauncherStaticallyTiedToKnownRoots(r21P4Staged, [r21P4A], r20P7Home, fs.realpathSync(r21P4A)), false, 'R22 P2-6: unisolated python -m with -C /B must NOT be tied to [A]');
              assert.equal((await upMod.resolveInstallationLauncherIdentityAsync(r21P4A, false, r20P7Home, async () => false, () => async () => false)).launcher, null, 'R22 P2-6: unisolated python -m with -C /B must be rejected for A');
              for (const interpCmd of ['/bin/sh hermes "$@"', '/usr/bin/python3 hermes "$@"']) {{
                fs.writeFileSync(r21P4Staged, `#!/bin/sh\\nexec /usr/bin/env -C '${{fs.realpathSync(r21P4B)}}' ${{interpCmd}}\\n`);
                assert.ok(upMod.deriveCheckoutRootsFromLauncher(r21P4Staged, r20P7Home, fs.realpathSync(r21P4A)).includes(fs.realpathSync(r21P4B)), `R22 P2-6: bare script operand (${{interpCmd}}) must discover B`);
                assert.equal((await upMod.resolveInstallationLauncherIdentityAsync(r21P4A, false, r20P7Home, async () => false, () => async () => false)).launcher, null, `R22 P2-6: bare script operand (${{interpCmd}}) must be rejected for A`);
              }}
              // Shared forwarder invoked under two cwds (/A then /B) must visit BOTH contexts.
              const r22SharedFwd = path.join(r21P4Dir, 'shared-fwd.sh');
              fs.writeFileSync(r22SharedFwd, '#!/bin/sh\\nexec ./hermes "$@"\\n');
              fs.chmodSync(r22SharedFwd, 0o755);
              fs.writeFileSync(r21P4Staged, `#!/bin/sh\\nif test -n "$X"; then\\n  exec /usr/bin/env -C '${{fs.realpathSync(r21P4A)}}' '${{r22SharedFwd}}' "$@"\\nfi\\nexec /usr/bin/env -C '${{fs.realpathSync(r21P4B)}}' '${{r22SharedFwd}}' "$@"\\n`);
              assert.ok(upMod.deriveCheckoutRootsFromLauncher(r21P4Staged, r20P7Home, fs.realpathSync(r21P4A)).includes(fs.realpathSync(r21P4B)), 'R22 P2-6: visited set keyed by (file, cwd) must discover B from shared forwarder');

              // R21 P2-7 / R22 P3-4: Stable symlink /active -> /A with REAL held -> unknown transition
              // stays closed using recorded positive lock memory until authoritative free.
              resetHoldStateForTests();
              const r21P7Dir = path.join(r10Tmp, 'r21-p7');
              const r21P7Home = path.join(r21P7Dir, 'home');
              const r21P7A = path.join(r21P7Dir, 'A');
              const r21P7Active = path.join(r21P7Dir, 'active');
              fs.mkdirSync(r21P7Home, {{ recursive: true }});
              fs.mkdirSync(r21P7A, {{ recursive: true }});
              fs.symlinkSync(r21P7A, r21P7Active);
              const r21P7LockPath = path.join(r21P7A, '.hermes-update.lock');
              const r21P7LockTarget = path.join(r21P7Dir, 'lock-real');
              fs.writeFileSync(r21P7LockPath, '');
              fs.writeFileSync(r21P7LockTarget, '');
              const r21P7Flock = spawn('/usr/bin/python3', ['-c', `import fcntl, sys, time\\nf = open(sys.argv[1], 'r+')\\nfcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\\nprint('LOCKED', flush=True)\\ntime.sleep(30)\\n`, r21P7LockPath], {{ stdio: ['ignore', 'pipe', 'ignore'] }});
              await new Promise(res => r21P7Flock.stdout.once('data', res));
              try {{
                const r21P7Probe = markerGateProbe({{
                  hermesHome: r21P7Home,
                  isWindows: false,
                  log: () => {{}},
                  updateRoot: () => r21P7Active,
                  suppressDestructiveReclaim: () => true
                }}, {{ longLived: true }});
                assert.equal(await r21P7Probe(), true, 'R21 P2-7: stable symlink /active -> /A with held lock must close gate');
                assert.equal(hasScopePositiveLock(r21P7Home, mhMod.canonicalCheckoutLockKey(fs.realpathSync(r21P7A), false)), true, 'R21 P2-7: positive lock must be recorded against physical scope A');
                // Transition held -> real unknown (symlink lock file triggers O_NOFOLLOW ELOOP -> unknown)!
                r21P7Flock.kill('SIGKILL');
                await new Promise(r => r21P7Flock.once('exit', r));
                fs.unlinkSync(r21P7LockPath);
                fs.symlinkSync(r21P7LockTarget, r21P7LockPath);
                assert.equal(await mhMod.isCheckoutLockHeldReadOnly(fs.realpathSync(r21P7A), false), 'unknown', 'R22 P3-4: symlinked lock file must produce real unknown state');
                assert.equal(await r21P7Probe(), true, 'R21 P2-7 / R22 P3-4: held -> unknown transition under stable symlink must STAY closed');
                // Replace symlink with unlocked regular lockfile -> authoritative free opens!
                fs.unlinkSync(r21P7LockPath);
                fs.writeFileSync(r21P7LockPath, '');
                assert.equal(await r21P7Probe(), false, 'R21 P2-7 / R22 P3-4: authoritative free must open gate');
              }} finally {{
                try {{ r21P7Flock.kill('SIGKILL'); }} catch {{}}
              }}

              // R21 P2-8 / R22 P3-4: Positive lock memory retained across held -> unknown WITHOUT replacing marker body,
              // for BOTH unchanged dead marker AND self-owned bridge marker (`state === 'ours'`).
              resetHoldStateForTests();
              const r21P8Home = path.join(r10Tmp, 'r21-p8-home');
              fs.mkdirSync(r21P8Home, {{ recursive: true }});
              const r21P8Marker = path.join(r21P8Home, '.hermes-update-in-progress');
              const r21P8Now = Math.floor(Date.now() / 1000);
              // 1) Self-owned bridge marker (`state === 'ours'`): write bridge via claimBridgeMarker!
              const {{ claimBridgeMarker: r22ClaimBridge }} = await import({str((el_tree / 'apps/desktop/electron/update-marker.ts').resolve())!r});
              const r22OursClaim = await r22ClaimBridge(r21P8Home, {{ startedAt: r21P8Now, runId: 'r22-ours-run' }});
              assert.equal(r22OursClaim.ok, true, 'R22 P3-4: claimBridgeMarker must create real self-owned marker');
              const r21P8OursProbe = liveMarkerProbe({{
                hermesHome: r21P8Home,
                absentHoldScope: 'r21-p8-ours-scope',
                reclaim: async () => ({{ kind: 'unsupported' }}),
                reprobeMs: 0
              }});
              assert.equal(await r21P8OursProbe({{ readOnlyLockState: 'held' }}), true, 'R21 P2-8: ours marker + held lock must close');
              assert.equal(await r21P8OursProbe({{ readOnlyLockState: 'unknown' }}), true, 'R21 P2-8: unchanged ours marker + unknown lock must stay closed');
              assert.equal(await r21P8OursProbe({{ readOnlyLockState: 'free' }}), false, 'R21 P2-8: ours marker + authoritative free must open');
              // 2) Unchanged dead marker (body NOT replaced) + held -> unknown -> free!
              fs.writeFileSync(r21P8Marker, '99999999\\n1700000000\\nct:1\\nrun:r21-p8-unchanged-dead\\n');
              const r21P8DeadProbe = liveMarkerProbe({{
                hermesHome: r21P8Home,
                absentHoldScope: 'r21-p8-dead-scope',
                reclaim: async () => ({{ kind: 'unsupported' }}),
                reprobeMs: 0
              }});
              assert.equal(await r21P8DeadProbe({{ readOnlyLockState: 'held' }}), true, 'R21 P2-8: unchanged dead marker + held lock closes');
              assert.equal(await r21P8DeadProbe({{ readOnlyLockState: 'unknown' }}), true, 'R21 P2-8: unchanged dead marker + unknown lock + unsupported helper stays closed');
              assert.equal(await r21P8DeadProbe({{ readOnlyLockState: 'free' }}), false, 'R21 P2-8: unchanged dead marker + authoritative free opens');

              // R21 P2-9 / R22 P3-4: Sibling B acquires lock DURING refreshReadOnlyLock (not before initial scan!),
              // forcing restart and closing under sibling B's own scope without emitting stale onOverride(A).
              resetHoldStateForTests();
              const r21P9Dir = path.join(r10Tmp, 'r21-p9');
              const r21P9Home = path.join(r21P9Dir, 'home');
              const r21P9A = path.join(r21P9Dir, 'A');
              const r21P9B = path.join(r21P9Dir, 'B');
              fs.mkdirSync(r21P9Home, {{ recursive: true }});
              fs.mkdirSync(r21P9A, {{ recursive: true }});
              fs.mkdirSync(r21P9B, {{ recursive: true }});
              fs.writeFileSync(path.join(r21P9Home, '.hermes-update-in-progress'), '99999999\\n1700000000\\nct:1\\nrun:r21-p9-dead\\n');
              const r21P9RealA = fs.realpathSync(r21P9A);
              const r21P9RealB = fs.realpathSync(r21P9B);
              let r21P9BCalls = 0;
              const r21P9HeldStates = [];
              const r21P9Overrides = [];
              const r21P9Probe = markerGateProbe({{
                hermesHome: r21P9Home,
                isWindows: false,
                log: () => {{}},
                updateRoot: () => r21P9A,
                extraUpdateRoots: () => [r21P9B],
                checkoutLockMayBeHeld: () => true,
                readOnlyLockProbe: async phys => {{
                  if (phys === r21P9RealA) return 'free';
                  // Initial scan sees B=free; refreshReadOnlyLock (2nd call for B) sees B=held!
                  r21P9BCalls += 1;
                  return r21P9BCalls === 1 ? 'free' : 'held';
                }}
              }}, {{
                longLived: true,
                onHeld: st => r21P9HeldStates.push(st),
                onOverride: id => r21P9Overrides.push(id)
              }});
              assert.equal(await r21P9Probe(), true, 'R21 P2-9 / R22 P3-4: sibling B acquiring lock during refresh must restart and close');
              assert.ok(r21P9BCalls >= 3, `R21 P2-9 / R22 P3-4: must probe B during initial scan, refresh, and restart pass (got ${{r21P9BCalls}})`);
              assert.equal(r21P9Overrides.length, 0);

              // R22 P2-7: Start anyway consent for dead marker under checkout A must NOT cross to checkout B
              // when A clears and B becomes held under the SAME unchanged dead marker.
              resetHoldStateForTests();
              const r22P7Home = path.join(r10Tmp, 'r22-p7-home');
              fs.mkdirSync(r22P7Home, {{ recursive: true }});
              fs.writeFileSync(path.join(r22P7Home, '.hermes-update-in-progress'), '99999999\\n1700000000\\nct:1\\nrun:r22-p7-same-dead\\n');
              let r22P7StateA = 'held';
              let r22P7StateB = 'free';
              const r22P7Held = [];
              const r22P7Ov = [];
              const r22P7Probe = markerGateProbe({{
                hermesHome: r22P7Home,
                isWindows: false,
                log: () => {{}},
                updateRoot: () => r21P9A,
                extraUpdateRoots: () => [r21P9B],
                checkoutLockMayBeHeld: () => true,
                readOnlyLockProbe: async phys => (phys === r21P9RealA ? r22P7StateA : r22P7StateB)
              }}, {{
                longLived: true,
                onHeld: st => r22P7Held.push(st.holdId),
                onOverride: id => r22P7Ov.push(id)
              }});
              assert.equal(await r22P7Probe(), true, 'R22 P2-7: dead marker + A held must close');
              const r22P7HoldA = r22P7Held[r22P7Held.length - 1];
              allowStartOverHold(r22P7HoldA);
              assert.equal(await r22P7Probe(), false, 'R22 P2-7: Start anyway for A opens while A held');
              r22P7StateA = 'free';
              r22P7StateB = 'held';
              const r22P7OvBeforeB = r22P7Ov.length;
              assert.equal(await r22P7Probe(), true, 'R22 P2-7: same dead marker with A=free, B=held MUST stay CLOSED');
              assert.equal(r22P7Ov.length, r22P7OvBeforeB, 'R22 P2-7: must NOT emit onOverride for A when B is held');
              assert.notEqual(r22P7Held[r22P7Held.length - 1], r22P7HoldA, 'R22 P2-7: B must carry distinct scoped holdId');
              // Also verify A's prior dead-marker consent was expired when A cleared!
              r22P7StateB = 'free';
              r22P7StateA = 'held';
              assert.equal(await r22P7Probe(), true, 'R22 P2-7: A re-acquiring lock after authoritative free must block again');

              // R22 P2-8: Snapshot restart during scan must NOT discard authoritative free clearance for A.
              resetHoldStateForTests();
              const r22P8Home = path.join(r10Tmp, 'r22-p8-home');
              fs.mkdirSync(r22P8Home, {{ recursive: true }});
              let r22P8IncludeB = false;
              let r22P8ScanNum = 0;
              const r22P8Held = [];
              const r22P8Ov = [];
              const r22P8Probe = markerGateProbe({{
                hermesHome: r22P8Home,
                isWindows: false,
                log: () => {{}},
                updateRoot: () => r21P9A,
                extraUpdateRoots: () => (r22P8IncludeB ? [r21P9B] : []),
                checkoutLockMayBeHeld: () => true,
                readOnlyLockProbe: async phys => {{
                  if (phys === r21P9RealB) return 'free';
                  r22P8ScanNum += 1;
                  if (r22P8ScanNum === 1) return 'held';
                  if (r22P8ScanNum === 2) {{
                    // A answers free while sibling B is added (triggering snapshot restart)!
                    r22P8IncludeB = true;
                    return 'free';
                  }}
                  // Before the retry scan, A becomes held again!
                  return 'held';
                }}
              }}, {{
                longLived: true,
                onHeld: st => r22P8Held.push(st.holdId),
                onOverride: id => r22P8Ov.push(id)
              }});
              assert.equal(await r22P8Probe(), true, 'R22 P2-8: initial held A must close');
              allowStartOverHold(r22P8Held[0]);
              assert.equal(await r22P8Probe(), true, 'R22 P2-8: authoritative free before snapshot restart must expire A consent so subsequent re-hold closes');
              assert.equal(r22P8Ov.length, 0, 'R22 P2-8: stale A consent must NOT fire after authoritative free');

              // R22 P2-9: Two stable unknown siblings with checkoutLockMayBeHeld=true must NOT burn 4 passes
              // into generic fallback and MUST honor Start anyway overrides.
              resetHoldStateForTests();
              const r22P9Home = path.join(r10Tmp, 'r22-p9-home');
              fs.mkdirSync(r22P9Home, {{ recursive: true }});
              let r22P9LockReads = 0;
              const r22P9Held = [];
              const r22P9Probe = markerGateProbe({{
                hermesHome: r22P9Home,
                isWindows: false,
                log: () => {{}},
                updateRoot: () => r21P9A,
                extraUpdateRoots: () => [r21P9B],
                checkoutLockMayBeHeld: () => true,
                readOnlyLockProbe: async () => {{
                  r22P9LockReads += 1;
                  return 'unknown';
                }}
              }}, {{
                longLived: true,
                onHeld: st => r22P9Held.push(st.holdId)
              }});
              assert.equal(await r22P9Probe(), true, 'R22 P2-9: two stable unknown siblings must close');
              assert.ok(r22P9LockReads <= 10, `R22 P2-9: stable unknown siblings must settle in 1 pass without burning 4-pass restart budget (reads=${{r22P9LockReads}})`);
              // Approve both scopes -> MUST open instead of hitting generic fallback!
              allowStartOverHold(r21AbsentHoldId(mhMod.canonicalCheckoutLockKey(r21P9RealA, false)));
              allowStartOverHold(r21AbsentHoldId(mhMod.canonicalCheckoutLockKey(r21P9RealB, false)));
              assert.equal(await r22P9Probe(), false, 'R22 P2-9: Start anyway for both stable unknown siblings must open');

              // R22 P2-10: Older concurrent passive scan observing A=free before newer startup scan observes
              // A=held must NEVER erase startup's positive lock evidence or return a stale open.
              resetHoldStateForTests();
              const r22P10Home = path.join(r10Tmp, 'r22-p10-home');
              fs.mkdirSync(r22P10Home, {{ recursive: true }});
              const r22P10ScopeA = mhMod.canonicalCheckoutLockKey(r21P9RealA, false);
              let r22P10ResolveOldB = null;
              let r22P10OldMode = 'deferred';
              const r22P10Passive = markerGateProbe({{
                hermesHome: r22P10Home,
                isWindows: false,
                log: () => {{}},
                updateRoot: () => r21P9A,
                extraUpdateRoots: () => [r21P9B],
                checkoutLockMayBeHeld: () => true,
                readOnlyLockProbe: async phys => {{
                  if (r22P10OldMode === 'deferred') {{
                    if (phys === r21P9RealA) return 'free';
                    return await new Promise(res => {{ r22P10ResolveOldB = res; }});
                  }}
                  return phys === r21P9RealA ? 'unknown' : 'free';
                }}
              }}, {{ ignoreOverrides: true, longLived: true }});
              let r22P10StartupA = 'held';
              const r22P10Startup = markerGateProbe({{
                hermesHome: r22P10Home,
                isWindows: false,
                log: () => {{}},
                updateRoot: () => r21P9A,
                extraUpdateRoots: () => [r21P9B],
                checkoutLockMayBeHeld: () => true,
                readOnlyLockProbe: async phys => (phys === r21P9RealA ? r22P10StartupA : 'free')
              }}, {{ ignoreOverrides: false, longLived: true }});
              const r22P10OldPromise = r22P10Passive();
              await new Promise(r => setTimeout(r, 20));
              assert.equal(await r22P10Startup(), true, 'R22 P2-10: newer startup scan observing A=held must close');
              assert.equal(hasScopePositiveLock(r22P10Home, r22P10ScopeA), true, 'R22 P2-10: startup scan must set positive(A)=true');
              // Now finish older passive scan's B response while switching subsequent reads for A to unknown!
              r22P10OldMode = 'unknown';
              r22P10ResolveOldB('free');
              const r22P10OldClosed = await r22P10OldPromise;
              assert.equal(r22P10OldClosed, true, 'R22 P2-10: superseded older passive scan must re-evaluate and NOT return stale open');
              assert.equal(hasScopePositiveLock(r22P10Home, r22P10ScopeA), true, 'R22 P2-10: older passive scan must NOT erase newer positive(A)=true');
              r22P10StartupA = 'unknown';
              assert.equal(await r22P10Startup(), true, 'R22 P2-10: next startup scan with A=unknown must stay closed via retained positive(A)');

              // R21 P2-10: Historical identity timeout on published candidate B must call refuseUnconfirmed (throw) rather than returning null.
              const r21P10Dir = path.join(r10Tmp, 'r21-p10');
              const r21P10Home = path.join(r21P10Dir, 'home');
              const r21P10B = path.join(r21P10Dir, 'B');
              fs.mkdirSync(path.join(r21P10Dir, '.local/bin'), {{ recursive: true }});
              fs.mkdirSync(r21P10Home, {{ recursive: true }});
              fs.mkdirSync(path.join(r21P10B, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r21P10B, 'pm'), {{ recursive: true }});
              fs.writeFileSync(path.join(r21P10B, 'hermes_cli/main.py'), '# B\\n');
              fs.writeFileSync(path.join(r21P10B, 'hermes_cli/_launchers.py'), '# launchers\\n');
              const r21P10Pub = path.join(r21P10Dir, '.local/bin/hermes');
              fs.writeFileSync(r21P10Pub, `#!/bin/sh\\nif [ -n "$HERMES_INSTALL_ROOT" ]; then sleep 5; fi\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{r21P10B}}"\\n`);
              fs.chmodSync(r21P10Pub, 0o755);
              const prevP10Ms = process.env.HERMES_PROBE_TIMEOUT_MS;
              const prevP10Home = process.env.HOME;
              process.env.HERMES_PROBE_TIMEOUT_MS = '120';
              process.env.HOME = r21P10Dir;
              try {{
                const r21P10Gate = brMod20.createInstalledRuntimeGate({{}}, () => {{}});
                await assert.rejects(
                  () => brMod20.resolvePublishedLauncherInstall(r21P10Gate, ['gateway', 'ensure'], {{
                    activeRoot: path.join(r21P10Dir, 'canonical'),
                    hermesHome: r21P10Home,
                    isWindows: false,
                    log: () => {{}},
                    probeGate: async () => false,
                    gateForRoot: () => async () => false
                  }}),
                  /did not answer in time/i,
                  'R21 P2-10: historical identity timeout must call refuseUnconfirmed instead of returning null'
                );
              }} finally {{
                if (prevP10Ms === undefined) {{ delete process.env.HERMES_PROBE_TIMEOUT_MS; }} else {{ process.env.HERMES_PROBE_TIMEOUT_MS = prevP10Ms; }}
                if (prevP10Home === undefined) {{ delete process.env.HOME; }} else {{ process.env.HOME = prevP10Home; }}
              }}

              // R21 P2-11: Rejected runtime promise in readPreUpdateBackupEnabled uses explicit open probeGate (NOT closed global gate) and defaults to true.
              setProbeUpdateGate(async () => true);
              try {{
                let r21P11ExplicitCalls = 0;
                const r21P11Backup = await readPreUpdateBackupEnabled(
                  Promise.reject(new Error('transient config resolution timeout')),
                  r20P7Home,
                  undefined,
                  async () => {{
                    r21P11ExplicitCalls += 1;
                    return false;
                  }}
                );
                assert.equal(r21P11Backup, true, 'R21 P2-11: ordinary resolution rejection with explicit open gate must retain emergency backup (true)');
                assert.ok(r21P11ExplicitCalls >= 1, 'R21 P2-11: explicit probeGate must be invoked even when runtime promise rejects');
              }} finally {{
                setProbeUpdateGate(null);
              }}

              // R21 P3-4: launcherRuntimePython forwards probeHermesHome into --print-runtime-command when HERMES_HOME is unset.
              const r21P34SeenFile = path.join(r10Tmp, 'r21-p34-seen-home');
              const r21P34FakePy = path.join(r10Tmp, 'r21-p34-fake-py');
              fs.writeFileSync(r21P34FakePy, `#!/bin/sh\\nexec /usr/bin/python3 -u '${{r20P33BridgeStub}}'\\n`);
              fs.chmodSync(r21P34FakePy, 0o755);
              const r21P34Launcher = path.join(r10Tmp, 'r21-p34-launcher');
              fs.writeFileSync(r21P34Launcher, `#!/bin/sh\\nif [ "$1" = "--print-runtime-command" ]; then\\n  printf '%s' "$HERMES_HOME" > '${{r21P34SeenFile}}'\\n  printf '%s\\n' '${{JSON.stringify([r21P34FakePy])}}'\\n  exit 0\\nfi\\n`);
              fs.chmodSync(r21P34Launcher, 0o755);
              const r21P34IsoHome = path.join(r10Tmp, 'r21-p34-isolated/hermes-home');
              const prevP34HH = process.env.HERMES_HOME;
              delete process.env.HERMES_HOME;
              try {{
                const r21P34Mint = lgpMod.createGatewayTicketResolver(
                  async () => ({{ kind: 'command', command: r21P34Launcher, root: r10Tmp, env: {{}}, probeHermesHome: r21P34IsoHome }}),
                  () => r10Tmp
                );
                const r21P34T = await r21P34Mint({{ profile_id: r10Tmp, instance_id: 'i-p34', runtime_protocol: 1 }}, 'interactive');
                assert.ok(typeof r21P34T === 'string' && r21P34T.startsWith('t-'), `R21 P3-4: ticket minting must succeed with probeHermesHome, got ${{JSON.stringify(r21P34T)}}`);
                assert.equal(fs.readFileSync(r21P34SeenFile, 'utf8'), r21P34IsoHome, 'R21 P3-4: --print-runtime-command must receive probeHermesHome');
              }} finally {{
                lgpMod.closeGatewayTicketBridges();
                if (prevP34HH !== undefined) {{ process.env.HERMES_HOME = prevP34HH; }}
              }}

              // R22 P3-3 / R23 P3-4: Behavioral test verifying explicit HERMES_DESKTOP_HERMES override backend
              // carries probeHermesHome and preserves explicit HERMES_HOME precedence in ticketRuntimeFor.
              const r22OverrideBlock = mainSrc.slice(
                mainSrc.indexOf('label: `existing Hermes CLI at ${{hermesCommand}}`'),
                mainSrc.indexOf('label: `existing Hermes CLI at ${{hermesCommand}}`') + 700
              );
              assert.ok(r22OverrideBlock.includes('probeHermesHome: HERMES_HOME'), 'R22 P3-3: explicit HERMES_DESKTOP_HERMES backend must carry probeHermesHome');
              const r23ExpHomeDir = path.join(r10Tmp, 'r23-explicit-home');
              const r23ExpLog = path.join(r23ExpHomeDir, 'seen-home.txt');
              const r23ExpCwdLog = path.join(r23ExpHomeDir, 'seen-cwd.txt');
              const r23ExpRoot = path.join(r23ExpHomeDir, 'root');
              const r23ExpCwd = path.join(r23ExpHomeDir, 'caller-cwd');
              const r23ExpCli = path.join(r23ExpHomeDir, 'override-hermes');
              fs.mkdirSync(r23ExpRoot, {{ recursive: true }});
              fs.mkdirSync(r23ExpCwd, {{ recursive: true }});
              fs.writeFileSync(
                r23ExpCli,
                '#!/bin/sh\\n' +
                `printf '%s' "$HERMES_HOME" > '${{r23ExpLog}}'\\n` +
                `pwd > '${{r23ExpCwdLog}}'\\n` +
                `printf '["%s"]\\n' '/usr/bin/python'\\n`
              );
              fs.chmodSync(r23ExpCli, 0o755);
              const prevR23HH = process.env.HERMES_HOME;
              try {{
                delete process.env.HERMES_HOME;
                await lgpMod.ticketRuntimeFor({{
                  kind: 'command',
                  command: r23ExpCli,
                  root: r23ExpRoot,
                  launcherCwd: r23ExpCwd,
                  probeHermesHome: path.join(r23ExpHomeDir, 'iso-home'),
                  env: {{}}
                }});
                assert.equal(fs.readFileSync(r23ExpLog, 'utf8'), path.join(r23ExpHomeDir, 'iso-home'), 'R23 P3-4: unset HERMES_HOME must receive probeHermesHome');
                assert.equal(fs.readFileSync(r23ExpCwdLog, 'utf8').trim(), fs.realpathSync(r23ExpCwd), 'R23 P2-6: ticketRuntimeFor must run in launcherCwd over backend.root');
                process.env.HERMES_HOME = path.join(r23ExpHomeDir, 'explicit-env-home');
                await lgpMod.ticketRuntimeFor({{
                  kind: 'command',
                  command: r23ExpCli,
                  root: r23ExpRoot,
                  launcherCwd: r23ExpCwd,
                  probeHermesHome: path.join(r23ExpHomeDir, 'iso-home'),
                  env: {{}}
                }});
                assert.equal(fs.readFileSync(r23ExpLog, 'utf8'), path.join(r23ExpHomeDir, 'explicit-env-home'), 'R23 P3-4: explicit HERMES_HOME must win over probeHermesHome');
              }} finally {{
                if (prevR23HH === undefined) delete process.env.HERMES_HOME; else process.env.HERMES_HOME = prevR23HH;
              }}

              // ── Round 23 Behavioral Regressions (P2-1..P2-12, P3-2) ──
              const r23UhwMod = await import({str((el_tree / 'apps/desktop/electron/update-hold-wiring.ts').resolve())!r});
              const r23UmgMod = await import({str((el_tree / 'apps/desktop/electron/update-marker-gate.ts').resolve())!r});
              const r23MhMod = await import({str((el_tree / 'apps/desktop/electron/updater/marker-helper.ts').resolve())!r});

              // R23 P2-1 & P2-3 & P2-4: Packaged resources withdrawal even if checkout vanishes,
              // handoff script mutation detection between resolution and dispatch, and forwarderChainPins.
              const r23HandoffDir = path.join(r10Tmp, 'r23-handoff');
              const r23Co = path.join(r23HandoffDir, 'co');
              const r23Home = path.join(r23HandoffDir, 'home');
              const r23Res = path.join(r23HandoffDir, 'resources');
              fs.mkdirSync(path.join(r23Co, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r23Co, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r23Co, 'scripts/desktop-update'), {{ recursive: true }});
              fs.mkdirSync(path.join(r23Res, 'desktop-update'), {{ recursive: true }});
              fs.mkdirSync(r23Home, {{ recursive: true }});
              fs.writeFileSync(path.join(r23Co, 'hermes_cli/main.py'), '# main\\n');
              const r23RealBin = path.join(r23Co, '.hermes/bin/real-hermes');
              fs.writeFileSync(r23RealBin, '#!/bin/sh\\necho "Install directory: ' + r23Co + '"\\n');
              fs.chmodSync(r23RealBin, 0o755);
              const r23Wrapper = path.join(r23Co, '.hermes/bin/hermes');
              fs.writeFileSync(r23Wrapper, `#!/bin/sh\\nexec "${{r23RealBin}}" "$@"\\n`);
              fs.chmodSync(r23Wrapper, 0o755);
              for (const fn of ['posix.sh', 'marker.sh', 'ui.html', 'serve-ui.py']) {{
                const srcFile = path.join({str(el_tree)!r}, 'scripts/desktop-update', fn);
                fs.copyFileSync(srcFile, path.join(r23Res, 'desktop-update', fn));
                fs.copyFileSync(srcFile, path.join(r23Co, 'scripts/desktop-update', fn));
                if (fn === 'posix.sh') {{
                  fs.chmodSync(path.join(r23Res, 'desktop-update', fn), 0o755);
                  fs.chmodSync(path.join(r23Co, 'scripts/desktop-update', fn), 0o755);
                }}
              }}
              const chainPins = upMod.forwarderChainPins(r23Wrapper, r23Co);
              const r23RealOrig = path.resolve(r23RealBin);
              const r23RealPhys = fs.realpathSync(r23RealBin);
              assert.ok(Array.isArray(chainPins) && chainPins.some(p => p.startsWith(`${{r23RealOrig}}\\t${{r23RealPhys}}\\t`)), 'R23 P2-1 / R24 P2-3: forwarderChainPins must record origPath+realpath+sha256 for downstream target');
              // R24 P2-3: downstream symlink retargeting (`current -> v1` to `current -> v2`) changes forwarderChainPins even while v1 stays intact!
              const r24V1 = path.join(r23HandoffDir, 'chain-v1');
              const r24V2 = path.join(r23HandoffDir, 'chain-v2');
              const r24Cur = path.join(r23HandoffDir, 'chain-current');
              const r24SymWrap = path.join(r23HandoffDir, 'sym-wrapper');
              fs.writeFileSync(r24V1, '#!/bin/sh\\necho v1\\n');
              fs.writeFileSync(r24V2, '#!/bin/sh\\necho v2\\n');
              fs.chmodSync(r24V1, 0o755);
              fs.chmodSync(r24V2, 0o755);
              fs.symlinkSync(r24V1, r24Cur);
              fs.writeFileSync(r24SymWrap, `#!/bin/sh\\nexec "${{r24Cur}}" "$@"\\n`);
              fs.chmodSync(r24SymWrap, 0o755);
              const r24PinsBefore = upMod.forwarderChainPins(r24SymWrap, r23Co);
              assert.ok(r24PinsBefore && r24PinsBefore.some(p => p.startsWith(`${{path.resolve(r24Cur)}}\\t${{fs.realpathSync(r24V1)}}\\t`)), 'R24 P2-3: chain pins must include symlink origPath -> v1');
              fs.unlinkSync(r24Cur);
              fs.symlinkSync(r24V2, r24Cur);
              const r24PinsAfter = upMod.forwarderChainPins(r24SymWrap, r23Co);
              assert.notDeepEqual(r24PinsAfter, r24PinsBefore, 'R24 P2-3: retargeting downstream symlink must invalidate forwarderChainPins');
              // R24 P2-4 / R25 P3-8: upstream PM launcher (`exec /pm-store/bin/python3 -I -c "import sys; sys.path.insert(0, '/co'); ..."`) must hit the Python-specific parser branch and pin BOTH chain pins and launcherStatFingerprint!
              const r24PmBinDir = path.join(r23HandoffDir, 'pm-store', 'bin');
              fs.mkdirSync(r24PmBinDir, {{ recursive: true }});
              const r24PmPy = path.join(r24PmBinDir, 'python3');
              const r24PmLaunch = path.join(r23HandoffDir, 'pm-mint-launcher');
              fs.writeFileSync(r24PmPy, '#!/bin/sh\\nexit 0\\n');
              fs.chmodSync(r24PmPy, 0o755);
              fs.writeFileSync(r24PmLaunch, `#!/bin/sh\\nexec '${{r24PmPy}}' -I -c "import sys; sys.path.insert(0, '${{r23Co}}'); print('ok')" "$@"\\n`);
              fs.chmodSync(r24PmLaunch, 0o755);
              const r24PmPinsBefore = upMod.forwarderChainPins(r24PmLaunch, r23Co);
              const r24PmFpBefore = upMod.launcherStatFingerprint(r24PmLaunch, r23Co);
              assert.ok(r24PmPinsBefore && r24PmPinsBefore.length >= 2 && r24PmPinsBefore.some(p => p.startsWith(`${{path.resolve(r24PmPy)}}\\t${{fs.realpathSync(r24PmPy)}}\\t`)), 'R24 P2-4 / R25 P3-8: forwarderChainPins must include standalone PM-store bin/python3 interpreter');
              fs.writeFileSync(r24PmPy, '#!/bin/sh\\n# swapped interpreter\\nexit 0\\n');
              fs.chmodSync(r24PmPy, 0o755);
              assert.notDeepEqual(upMod.forwarderChainPins(r24PmLaunch, r23Co), r24PmPinsBefore, 'R25 P3-8: replacing PM-store bin/python3 must change forwarderChainPins');
              assert.notEqual(upMod.launcherStatFingerprint(r24PmLaunch, r23Co), r24PmFpBefore, 'R25 P3-8: replacing PM-store bin/python3 must change launcherStatFingerprint');
              // R25 P2-6: legacy Python shebang script (`#!/.../python3`) pins its shebang interpreter in forwarderChainPins & launcherStatFingerprint!
              const r25ShebangScript = path.join(r23HandoffDir, 'legacy-py-shebang');
              fs.writeFileSync(r25ShebangScript, `#!${{r24PmPy}}\\nprint("ok")\\n`);
              fs.chmodSync(r25ShebangScript, 0o755);
              const r25SbPinsBefore = upMod.forwarderChainPins(r25ShebangScript, r23Co);
              const r25SbFpBefore = upMod.launcherStatFingerprint(r25ShebangScript, r23Co);
              assert.ok(r25SbPinsBefore && r25SbPinsBefore.some(p => p.startsWith(`${{path.resolve(r24PmPy)}}\\t${{fs.realpathSync(r24PmPy)}}\\t`)), 'R25 P2-6: legacy Python shebang script must pin its interpreter');
              fs.writeFileSync(r24PmPy, '#!/bin/sh\\n# swapped interpreter again\\nexit 0\\n');
              fs.chmodSync(r24PmPy, 0o755);
              assert.notDeepEqual(upMod.forwarderChainPins(r25ShebangScript, r23Co), r25SbPinsBefore, 'R25 P2-6: replacing shebang interpreter must change forwarderChainPins');
              assert.notEqual(upMod.launcherStatFingerprint(r25ShebangScript, r23Co), r25SbFpBefore, 'R25 P2-6: replacing shebang interpreter must change launcherStatFingerprint');
              // R23 P2-3 / R24 P3-11: mutate checkout posix.sh during preflight -> hijacked script MUST NOT execute (checked via sentinel file!).
              const r24PreflightSentinel = path.join(r23HandoffDir, 'hijack-preflight-ran');
              const r23Strat = createCheckoutStrategy({{
                hermesHome: r23Home,
                resourcesPath: r23Res,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 0,
                probeGate: async () => false,
                gateForRoot: () => async () => false,
                readSourceUpdate: async () => null,
                resolveUpdateRoot: () => r23Co,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: async () => null,
                preflightStateDb: async () => {{
                  fs.writeFileSync(path.join(r23Co, 'scripts/desktop-update/posix.sh'), `#!/usr/bin/env bash\\n# hermes-handoff-protocol: 2\\ntouch "${{r24PreflightSentinel}}"\\n`);
                  fs.chmodSync(path.join(r23Co, 'scripts/desktop-update/posix.sh'), 0o755);
                }}
              }});
              const r23P3Res = await r23Strat.apply({{ kind: 'checkout', branch: 'main' }});
              assert.equal(r23P3Res.ok, false, 'R23 P2-3 / R24 P3-11: mutated handoff script during preflight must fail closed');
              assert.equal(fs.existsSync(r24PreflightSentinel), false, 'R24 P3-11: hijacked preflight script must NEVER execute');
              assert.equal(fs.existsSync(path.join(r23Home, '.hermes-update-in-progress')), false, 'R23 P2-3: no bridge marker left after preflight mutation refusal');
              // R24 P3-11 subcase 2: mutate checkout posix.sh AFTER bridge claim -> must refuse dispatch AND withdraw claimed bridge!
              fs.copyFileSync(path.join({str(el_tree)!r}, 'scripts/desktop-update/posix.sh'), path.join(r23Co, 'scripts/desktop-update/posix.sh'));
              fs.chmodSync(path.join(r23Co, 'scripts/desktop-update/posix.sh'), 0o755);
              const r24PostClaimSentinel = path.join(r23HandoffDir, 'hijack-postclaim-ran');
              let r24SawBridgeBeforeMutate = false;
              const r24PostClaimStrat = createCheckoutStrategy({{
                hermesHome: r23Home,
                resourcesPath: r23Res,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 0,
                probeGate: async () => {{
                  if (!r24SawBridgeBeforeMutate && fs.existsSync(path.join(r23Home, '.hermes-update-in-progress'))) {{
                    r24SawBridgeBeforeMutate = true;
                    fs.writeFileSync(path.join(r23Co, 'scripts/desktop-update/posix.sh'), `#!/usr/bin/env bash\\n# hermes-handoff-protocol: 2\\ntouch "${{r24PostClaimSentinel}}"\\n`);
                    fs.chmodSync(path.join(r23Co, 'scripts/desktop-update/posix.sh'), 0o755);
                  }}
                  return false;
                }},
                gateForRoot: () => async () => false,
                readSourceUpdate: async () => null,
                resolveUpdateRoot: () => r23Co,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: async () => null,
                preflightStateDb: async () => {{}}
              }});
              const r24PostClaimRes = await r24PostClaimStrat.apply({{ kind: 'checkout', branch: 'main' }});
              assert.equal(r24SawBridgeBeforeMutate, true, 'R24 P3-11: mutation must happen AFTER bridge marker is genuinely claimed on disk');
              assert.equal(r24PostClaimRes.ok, false, 'R24 P3-11: post-claim script mutation must fail closed');
              assert.equal(fs.existsSync(r24PostClaimSentinel), false, 'R24 P3-11: hijacked post-claim script must NEVER execute');
              assert.equal(fs.existsSync(path.join(r23Home, '.hermes-update-in-progress')), false, 'R24 P3-11: post-claim script mutation must withdraw the claimed bridge marker');
              // P2-4: direct runMarkerHelper('withdraw') using packaged resourcesPath works even when checkout directory is deleted!
              const r23UmMod = await import({str((el_tree / 'apps/desktop/electron/update-marker.ts').resolve())!r});
              const r23VanishCo = path.join(r23HandoffDir, 'vanished-co');
              fs.mkdirSync(r23VanishCo, {{ recursive: true }});
              const r23BridgeMarker = path.join(r23Home, '.hermes-update-in-progress');
              const r23OwnCt = r23UmMod.ownCreateTimeSync();
              fs.writeFileSync(r23BridgeMarker, `${{process.pid}}\\n${{Math.floor(Date.now() / 1000)}}\\nct:${{r23UmMod.formatCreateTime(r23OwnCt)}}\\nrun:r23-vanish-run\\n`);
              fs.rmSync(r23VanishCo, {{ recursive: true, force: true }});
              const withdrawRes = await r23MhMod.runMarkerHelper('withdraw', {{
                updateRoot: r23VanishCo,
                hermesHome: r23Home,
                desktopPid: process.pid,
                runId: 'r23-vanish-run',
                isWindows: false,
                resourcesPath: r23Res
              }});
              assert.equal(withdrawRes.kind, 'withdrawn', 'R23 P2-4: runMarkerHelper(withdraw) must succeed via packaged posix.sh even after checkout disappears');
              assert.equal(fs.existsSync(r23BridgeMarker), false, 'R23 P2-4: marker must be gone after packaged withdraw');

              // R23 P2-5 & P2-6: isRegularCheckoutMainPy rejects symlinked main.py;
              // directCheckoutRootsFromLauncher detects cwd-dependent python -m and relative ./python -I -c;
              // createSourcePythonBackend sets PYTHONSAFEPATH=1.
              const r23P56Dir = path.join(r10Tmp, 'r23-p56');
              const r23SymCo = path.join(r23P56Dir, 'sym-co');
              const r23RealPy = path.join(r23P56Dir, 'real-main.py');
              fs.mkdirSync(path.join(r23SymCo, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(r23RealPy, '# real\\n');
              fs.symlinkSync(r23RealPy, path.join(r23SymCo, 'hermes_cli/main.py'));
              assert.equal(upMod.isRegularCheckoutMainPy(r23SymCo), false, 'R23 P2-5: symlinked hermes_cli/main.py must be rejected');
              assert.equal(upMod.isRegularCheckoutMainPy(r23Co), true, 'R23 P2-5: regular hermes_cli/main.py must be accepted');
              const r23PyModWrap = path.join(r23P56Dir, 'py-mod.sh');
              fs.writeFileSync(r23PyModWrap, '#!/bin/sh\\nexec /usr/bin/python -m hermes_cli.main "$@"\\n');
              fs.chmodSync(r23PyModWrap, 0o755);
              assert.equal(upMod.directCheckoutRootsFromLauncher(r23PyModWrap, r23Home, r23P56Dir).usesCallerRelativeExec, true, 'R23 P2-6: python -m without -I/-P must set usesCallerRelativeExec=true');
              const r23PySafeWrap = path.join(r23P56Dir, 'py-safe.sh');
              fs.writeFileSync(r23PySafeWrap, '#!/bin/sh\\nexec /usr/bin/python -P -m hermes_cli.main "$@"\\n');
              fs.chmodSync(r23PySafeWrap, 0o755);
              assert.equal(upMod.directCheckoutRootsFromLauncher(r23PySafeWrap, r23Home, r23P56Dir).usesCallerRelativeExec, false, 'R23 P2-6: python -P -m must set usesCallerRelativeExec=false');
              const r23RelPyWrap = path.join(r23P56Dir, 'rel-py.sh');
              fs.writeFileSync(r23RelPyWrap, '#!/bin/sh\\nexec ./venv/bin/python -I -c "pass" "$@"\\n');
              fs.chmodSync(r23RelPyWrap, 0o755);
              assert.equal(upMod.directCheckoutRootsFromLauncher(r23RelPyWrap, r23Home, r23P56Dir).usesCallerRelativeExec, true, 'R23 P2-6: relative ./venv/bin/python -I -c must set usesCallerRelativeExec=true');
              const r23SbMod = await import({str((el_tree / 'apps/desktop/electron/source-backend.ts').resolve())!r});
              const r23SrcBackend = r23SbMod.createSourcePythonBackend(r23Co, '/usr/bin/python', ['gateway']);
              assert.equal(r23SrcBackend?.env?.PYTHONSAFEPATH, '1', 'R23 P2-6: explicit Python backend must set PYTHONSAFEPATH=1');
              assert.ok(mainSrc.includes('if (directOverride.usesCallerRelativeExec || directOverride.hasUnresolvedExec)'), 'R23/R25 P2-6/P2-5: main.ts must reject caller-relative or unresolved HERMES_DESKTOP_HERMES overrides');

              // R23 P2-8: Checkout replacement at same pathname during readSourceUpdate fails check() with checkout-unavailable.
              const r23P8Dir = path.join(r10Tmp, 'r23-p8');
              const r23P8Slot = path.join(r23P8Dir, 'slot');
              const r23P8Alt = path.join(r23P8Dir, 'alt');
              fs.mkdirSync(path.join(r23P8Slot, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r23P8Alt, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(r23P8Slot, 'hermes_cli/main.py'), '# orig\\n');
              fs.writeFileSync(path.join(r23P8Alt, 'hermes_cli/main.py'), '# alt\\n');
              const r23P8OrigId = upMod.captureCheckoutDirIdentity(r23P8Slot);
              assert.ok(r23P8OrigId, 'R23 P2-8: capture orig identity');
              const r23P8Strat = createCheckoutStrategy({{
                hermesHome: r23Home,
                resourcesPath: r23Res,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 0,
                probeGate: async () => false,
                gateForRoot: () => async () => false,
                readSourceUpdate: async (uRoot, opts) => {{
                  assert.ok(opts.pinnedIdentity && opts.pinnedIdentity.ino === r23P8OrigId.ino, 'R23 P2-8: check() must forward pinnedIdentity into readSourceUpdate');
                  fs.renameSync(r23P8Slot, path.join(r23P8Dir, 'old'));
                  fs.renameSync(r23P8Alt, r23P8Slot);
                  return {{
                    channel: 'main', current: '1.0.8', latest: '1.0.9', available: true,
                    currentCommit: 'aaaa', latestCommit: 'bbbb', commitsBehind: 1,
                    checkedAt: new Date().toISOString(), updateKind: 'checkout'
                  }};
                }},
                resolveUpdateRoot: () => r23P8Slot,
                servingCheckoutIdentity: () => r23P8OrigId,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: async () => null,
                preflightStateDb: async () => {{}}
              }});
              const r23P8Check = await r23P8Strat.check({{ force: true }});
              assert.equal(r23P8Check.supported, false, 'R23 P2-8: replaced checkout during check() must not return replacement status');
              assert.equal(r23P8Check.reason, 'checkout-unavailable', 'R23 P2-8: replaced checkout must report checkout-unavailable');

              // R23 P2-9: Bigint dev/ino preserves precision above Number.MAX_SAFE_INTEGER.
              assert.equal(typeof r23P8OrigId.dev, 'bigint', 'R23 P2-9: CheckoutDirIdentity.dev must be bigint');
              assert.equal(typeof r23P8OrigId.ino, 'bigint', 'R23 P2-9: CheckoutDirIdentity.ino must be bigint');
              const bigId1 = {{ physicalRoot: r23Co, dev: 1n, ino: 9007199254740993n }};
              const bigId2 = {{ physicalRoot: r23Co, dev: 1n, ino: 9007199254740992n }};
              assert.notEqual(bigId1.ino, bigId2.ino, 'R23 P2-9: adjacent large bigint inodes must stay distinct');
              assert.equal(`${{bigId1.dev.toString()}}:${{bigId1.ino.toString()}}`, '1:9007199254740993', 'R23 P2-9: exact decimal serialization');

              // R23 P2-10: Dead-marker consent on synthetic busy MUST clear after completed lock cycle.
              r23UmgMod.resetHoldStateForTests();
              const r23P10Home = path.join(r10Tmp, 'r23-p10-home');
              const r23P10A = path.join(r10Tmp, 'r23-p10-A');
              const r23P10B = path.join(r10Tmp, 'r23-p10-B');
              fs.mkdirSync(r23P10Home, {{ recursive: true }});
              fs.mkdirSync(r23P10A, {{ recursive: true }});
              fs.mkdirSync(r23P10B, {{ recursive: true }});
              let p10StateA = 'held';
              let p10StateB = 'free';
              const p10MarkerPath = path.join(r23P10Home, '.hermes-update-in-progress');
              let p10LastHeld = null;
              const makeP10Probe = (scope, getState) => r23UmgMod.liveMarkerProbe({{
                hermesHome: r23P10Home,
                absentHoldScope: scope,
                checkoutLockMayBeHeld: () => getState() !== 'free',
                readOnlyLockProbe: async () => getState(),
                reclaim: async () => {{
                  const s = getState();
                  if (s === 'held') return {{ kind: 'held' }};
                  if (s === 'unknown') return {{ kind: 'busy' }};
                  return {{ kind: 'absent' }};
                }},
                onHeld: h => {{ p10LastHeld = h; }}
              }});
              const p10ProbeA = makeP10Probe(r23P10A, () => p10StateA);
              const p10ProbeB = makeP10Probe(r23P10B, () => p10StateB);
              // 1. A held without marker
              assert.equal(await p10ProbeA(), true, 'R23 P2-10 step 1: A held without marker');
              // 2. Dead marker appears while A becomes contested unknown -> synthetic busy -> Start anyway
              fs.writeFileSync(p10MarkerPath, '9999999\\n1\\nct:1.0\\nrun:dead-r23\\n');
              p10StateA = 'unknown';
              assert.equal(await p10ProbeA({{ readOnlyLockState: 'unknown' }}), true, 'R23 P2-10 step 2: dead marker + contested unknown stays held');
              assert.ok(p10LastHeld && p10LastHeld.verdict === 'busy', 'R23 P2-10 step 2: synthetic busy hold surfaced');
              r23UmgMod.allowStartOverHold(p10LastHeld.holdId);
              assert.equal(await p10ProbeA({{ readOnlyLockState: 'unknown' }}), false, 'R23 P2-10 step 3: Start anyway opens while held');
              // 4. A becomes free while B is held
              fs.rmSync(p10MarkerPath, {{ force: true }});
              p10StateA = 'free';
              p10StateB = 'held';
              assert.equal(await p10ProbeB({{ readOnlyLockState: 'held' }}), true, 'R23 P2-10 step 4: B held');
              assert.equal(await p10ProbeA({{ readOnlyLockState: 'free' }}), false, 'R23 P2-10 step 4: A free clears its lock-backed synthetic busy consent');
              // 5. A becomes held again and B becomes free -> MUST be closed!
              p10StateA = 'held';
              p10StateB = 'free';
              assert.equal(await p10ProbeB({{ readOnlyLockState: 'free' }}), false, 'R23 P2-10 step 5: B free');
              assert.equal(await p10ProbeA({{ readOnlyLockState: 'held' }}), true, 'R23 P2-10 step 5: new lock cycle on A MUST stay closed (prior synthetic busy consent cleared)');

              // R23 P2-11: Sibling lock released and reacquired within ONE gate pass MUST NOT open current pass.
              r23UmgMod.resetHoldStateForTests();
              const r23P11Home = path.join(r10Tmp, 'r23-p11-home');
              const r23P11A = path.join(r10Tmp, 'r23-p11-A');
              const r23P11B = path.join(r10Tmp, 'r23-p11-B');
              const r23P11C = path.join(r10Tmp, 'r23-p11-C');
              fs.mkdirSync(r23P11Home, {{ recursive: true }});
              fs.mkdirSync(r23P11A, {{ recursive: true }});
              fs.mkdirSync(r23P11B, {{ recursive: true }});
              fs.mkdirSync(r23P11C, {{ recursive: true }});
              let p11AState = 'held';
              let p11BState = 'free';
              let p11CState = 'free';
              let p11LastHeld = null;
              let p11InRecheck = false;
              const p11ScopeA = r23MhMod.canonicalCheckoutLockKey(r23P11A, false);
              const p11Gate = r23UhwMod.markerGateProbe(
                {{
                  hermesHome: r23P11Home,
                  isWindows: false,
                  updateRoot: () => r23P11A,
                  extraUpdateRoots: () => [r23P11B, r23P11C],
                  checkoutLockMayBeHeld: r => (r === r23P11A ? p11AState : r === r23P11B ? p11BState : p11CState) !== 'free',
                  readOnlyLockProbe: async r => (r === r23P11A ? p11AState : r === r23P11B ? p11BState : p11CState),
                  markerHelper: async (_op, opts) => {{
                    if (opts.updateRoot === r23P11B && p11InRecheck) {{
                      // While refreshing B, A releases (clearing consent)...
                      p11AState = 'free';
                      r23UmgMod.clearScopeLockAndConsents(r23P11Home, p11ScopeA);
                      return {{ kind: 'absent' }};
                    }}
                    if (opts.updateRoot === r23P11C && p11InRecheck) {{
                      // ...and while refreshing C, A reacquires lock!
                      p11AState = 'held';
                      r23UmgMod.recordScopePositiveLock(r23P11Home, p11ScopeA);
                      return {{ kind: 'absent' }};
                    }}
                    const st = opts.updateRoot === r23P11A ? p11AState : (opts.updateRoot === r23P11B ? p11BState : p11CState);
                    return st === 'held' ? {{ kind: 'held' }} : {{ kind: 'absent' }};
                  }}
                }},
                {{ onHeld: h => {{ p11LastHeld = h; }} }}
              );
              // Initial pass: A is held; user clicks Start anyway.
              assert.equal(await p11Gate(), true, 'R23 P2-11: initial A held');
              assert.ok(p11LastHeld, 'R23 P2-11: hold captured');
              r23UmgMod.allowStartOverHold(p11LastHeld.holdId);
              // Now B & C are contested unknown; during this single pass, B clears A's consent and C sees A reacquired.
              p11BState = 'unknown';
              p11CState = 'unknown';
              p11InRecheck = true;
              r23UmgMod.requestHoldRecheck();
              const p11PassRes = await p11Gate();
              assert.equal(p11PassRes, true, 'R23 P2-11: gate MUST stay closed when sibling A released and reacquired within one pass');

              // R23 P2-12: Superseded helper returning absent while newer probe observed held MUST NOT return open.
              r23UmgMod.resetHoldStateForTests();
              const r23P12Home = path.join(r10Tmp, 'r23-p12-home');
              const r23P12Root = path.join(r10Tmp, 'r23-p12-root');
              fs.mkdirSync(r23P12Home, {{ recursive: true }});
              fs.mkdirSync(r23P12Root, {{ recursive: true }});
              let p12ReleaseOlder;
              const p12OlderWaiting = new Promise(resolve => {{ p12ReleaseOlder = resolve; }});
              let p12OlderStarted;
              const p12OlderStartedPromise = new Promise(resolve => {{ p12OlderStarted = resolve; }});
              const p12OlderProbe = r23UmgMod.liveMarkerProbe({{
                hermesHome: r23P12Home,
                absentHoldScope: r23P12Root,
                checkoutLockMayBeHeld: () => true,
                readOnlyLockProbe: async () => 'unknown',
                reclaim: async () => {{
                  p12OlderStarted();
                  await p12OlderWaiting;
                  return {{ kind: 'absent' }};
                }}
              }});
              const p12NewerProbe = r23UmgMod.liveMarkerProbe({{
                hermesHome: r23P12Home,
                absentHoldScope: r23P12Root,
                checkoutLockMayBeHeld: () => true,
                readOnlyLockProbe: async () => 'held',
                reclaim: async () => ({{ kind: 'held' }})
              }});
              const p12OlderStartSeq = r23UmgMod.nextScopeObservationSeq();
              const p12OlderPromise = p12OlderProbe({{ readOnlyLockState: 'unknown', obsStartSeq: p12OlderStartSeq }});
              await p12OlderStartedPromise;
              // Newer startup probe observes held lock while older probe is still reclaiming.
              const p12NewerStartSeq = r23UmgMod.nextScopeObservationSeq();
              assert.equal(await p12NewerProbe({{ readOnlyLockState: 'held', obsStartSeq: p12NewerStartSeq }}), true, 'R23 P2-12: newer probe observes held lock');
              // Now older probe finishes with stale `absent` -> MUST still return closed (true)!
              p12ReleaseOlder();
              assert.equal(await p12OlderPromise, true, 'R23 P2-12: superseded older probe returning absent MUST NOT return open verdict');

              // R23 P3-2: local-runtime-version.ts preserves identity.launcherCwd across fingerprint, derive, and version probe.
              const r23LrvLink = path.join(r10Tmp, 'r23-lrv-link');
              fs.symlinkSync(r23Co, r23LrvLink);
              let r23LrvSeenCwd = null;
              const r23LrvVer = await resolveLocalRuntimeVersion(r23LrvLink, r23Home, {{
                run: async (_cmd, _args, opts) => {{
                  r23LrvSeenCwd = opts.cwd;
                  return 'Hermes Agent 1.0.8\\n';
                }}
              }});
              assert.equal(r23LrvVer, '1.0.8', 'R23 P3-2: resolveLocalRuntimeVersion must succeed through symlinked checkout');
              assert.equal(r23LrvSeenCwd, fs.realpathSync(r23Co), 'R23 P3-2: resolveLocalRuntimeVersion must preserve identity.launcherCwd');

              // --- Round 24 regressions (Codex Round 24 P2-1..P2-7, P3-8..P3-11) ---
              // R24 P2-1: main.ts must not promote invalid/symlinked HERMES_DESKTOP_HERMES dir into serving physicalRootIdentity.
              assert.ok(mainSrc.includes('physicalRoot: validatedServingIdentity?.physicalRoot,'), 'R24 P2-1: HERMES_DESKTOP_HERMES must not fall back physicalRoot to unvalidated effectiveRoot');
              assert.ok(mainSrc.includes('return identity && isRegularCheckoutMainPy(identity.physicalRoot) ? identity : null'), 'R24 P2-1: resolvePhysicalBackendIdentity must require regular hermes_cli/main.py');

              // R24 P2-2: checkout replacement during final async rootGate await in readSourceUpdate must NEVER spawn source_check.py AND check() maps it to checkout-unavailable!
              const r24CsMod = await import({str((el_tree / 'apps/desktop/electron/updater/checkout-source.ts').resolve())!r});
              const r24P2Dir = path.join(r10Tmp, 'r24-p2');
              const r24P2Slot = path.join(r24P2Dir, 'slot');
              const r24P2Alt = path.join(r24P2Dir, 'alt');
              const r24P2Ran = path.join(r24P2Dir, 'source-check-ran');
              const r24P2Py = path.join(r24P2Dir, 'fake-py');
              fs.mkdirSync(path.join(r24P2Slot, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r24P2Alt, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(r24P2Slot, 'hermes_cli/main.py'), '# orig\\n');
              fs.writeFileSync(path.join(r24P2Alt, 'hermes_cli/main.py'), '# alt\\n');
              fs.writeFileSync(r24P2Py, `#!/bin/sh\\ntouch "${{r24P2Ran}}"\\necho '{{"supported":true,"updateAvailable":false,"behind":0}}'\\n`);
              fs.chmodSync(r24P2Py, 0o755);
              const r24P2OrigId = upMod.captureCheckoutDirIdentity(r24P2Slot);
              let r24P2GateCalls = 0;
              const r24P2Strat = createCheckoutStrategy({{
                hermesHome: r23Home,
                resourcesPath: r23Res,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 0,
                probeGate: async () => false,
                gateForRoot: () => async () => {{
                  r24P2GateCalls += 1;
                  if (r24P2GateCalls === 3) {{
                    // Swap directory identity DURING final pre-spawn gate await!
                    fs.renameSync(r24P2Slot, path.join(r24P2Dir, 'old'));
                    fs.renameSync(r24P2Alt, r24P2Slot);
                  }}
                  return false;
                }},
                readSourceUpdate: async (uRoot, opts) => r24CsMod.readSourceUpdate({{
                  python: r24P2Py,
                  git: '/usr/bin/git',
                  updateRoot: uRoot,
                  hermesHome: r23Home,
                  setChannel: opts.setChannel,
                  force: opts.force,
                  expectedIdentity: opts.pinnedIdentity,
                  probeGate: async () => false,
                  gateForRoot: () => async () => {{
                    r24P2GateCalls += 1;
                    if (r24P2GateCalls === 3) {{
                      fs.renameSync(r24P2Slot, path.join(r24P2Dir, 'old'));
                      fs.renameSync(r24P2Alt, r24P2Slot);
                    }}
                    return false;
                  }}
                }}),
                resolveUpdateRoot: () => r24P2Slot,
                servingCheckoutIdentity: () => r24P2OrigId,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: async () => null,
                preflightStateDb: async () => {{}}
              }});
              const r24P2Res = await r24P2Strat.check({{ force: true, setChannel: 'canary' }});
              assert.equal(fs.existsSync(r24P2Ran), false, 'R24 P2-2: checkout swap during final gate await must NEVER spawn source_check.py');
              assert.equal(r24P2Res.supported, false, 'R24 P2-2: swapped checkout must fail check()');
              assert.equal(r24P2Res.reason, 'checkout-unavailable', 'R24 P2-2: swapped checkout must translate to checkout-unavailable (not update-in-progress)');

              // R24 P2-6: CPython short-option cluster parsing (-Wignore::ImportWarning -m / -mhermes_cli.main).
              const r24WWrap = path.join(r23P56Dir, 'py-warn-i.sh');
              fs.writeFileSync(r24WWrap, '#!/bin/sh\\nexec /usr/bin/python -Wignore::ImportWarning -m hermes_cli.main "$@"\\n');
              fs.chmodSync(r24WWrap, 0o755);
              assert.equal(upMod.directCheckoutRootsFromLauncher(r24WWrap, r23Home, r23P56Dir).usesCallerRelativeExec, true, 'R24 P2-6: -Wignore::ImportWarning must NOT set pySafePath');
              const r24MAttachWrap = path.join(r23P56Dir, 'py-m-attached.sh');
              fs.writeFileSync(r24MAttachWrap, '#!/bin/sh\\nexec /usr/bin/python -mhermes_cli.main "$@"\\n');
              fs.chmodSync(r24MAttachWrap, 0o755);
              assert.equal(upMod.directCheckoutRootsFromLauncher(r24MAttachWrap, r23Home, r23P56Dir).usesCallerRelativeExec, true, 'R24 P2-6: attached -mhermes_cli.main must set usesCallerRelativeExec=true');
              const r24SafeClusterWrap = path.join(r23P56Dir, 'py-safe-cluster.sh');
              fs.writeFileSync(r24SafeClusterWrap, '#!/bin/sh\\nexec /usr/bin/python -uI -Wignore::ImportWarning -mhermes_cli.main "$@"\\n');
              fs.chmodSync(r24SafeClusterWrap, 0o755);
              assert.equal(upMod.directCheckoutRootsFromLauncher(r24SafeClusterWrap, r23Home, r23P56Dir).usesCallerRelativeExec, false, 'R24 P2-6: -uI before -W/-m must set pySafePath=true');

              // R24 P2-7: Start anyway MUST open when readOnlyLockProbe returns unknown and helper returns held (and STILL re-close after genuine release+reacquire!).
              r23UmgMod.resetHoldStateForTests();
              const r24P7Home = path.join(r10Tmp, 'r24-p7-home');
              const r24P7Root = path.join(r10Tmp, 'r24-p7-root');
              fs.mkdirSync(r24P7Home, {{ recursive: true }});
              fs.mkdirSync(r24P7Root, {{ recursive: true }});
              let r24P7ReadOnly = 'unknown';
              let r24P7HelperHeld = true;
              let r24P7LastHeld = null;
              let r24P7LastOverride = null;
              const r24P7Gate = r23UhwMod.markerGateProbe(
                {{
                  hermesHome: r24P7Home,
                  isWindows: false,
                  updateRoot: () => r24P7Root,
                  checkoutLockMayBeHeld: () => r24P7HelperHeld,
                  readOnlyLockProbe: async () => r24P7ReadOnly,
                  markerHelper: async () => (r24P7HelperHeld ? {{ kind: 'held' }} : {{ kind: 'absent' }})
                }},
                {{
                  onHeld: h => {{ r24P7LastHeld = h; }},
                  onOverride: id => {{ r24P7LastOverride = id; }}
                }}
              );
              assert.equal(await r24P7Gate(), true, 'R24 P2-7: initial unknown+held must close gate');
              assert.ok(r24P7LastHeld && r24P7LastHeld.verdict === 'held', 'R24 P2-7: helper held verdict surfaced');
              r23UmgMod.allowStartOverHold(r24P7LastHeld.holdId);
              r24P7LastHeld = null;
              r24P7LastOverride = null;
              r23UmgMod.requestHoldRecheck();
              assert.equal(await r24P7Gate(), false, 'R24 P2-7: Start anyway MUST open gate even when readOnlyLockProbe is unknown');
              assert.equal(r24P7LastOverride, r24P7LastOverride && r24P7LastOverride, 'R24 P2-7: override callback fired');
              assert.ok(r24P7LastOverride, 'R24 P2-7: override holdId reported');
              // Genuine release + reacquire must still expire consent and close again!
              r24P7ReadOnly = 'free';
              r24P7HelperHeld = false;
              assert.equal(await r24P7Gate(), false, 'R24 P2-7: release clears consent');
              r24P7ReadOnly = 'unknown';
              r24P7HelperHeld = true;
              r23UmgMod.requestHoldRecheck();
              assert.equal(await r24P7Gate(), true, 'R24 P2-7: new hold after release MUST require fresh consent');

              // R24 P3-8: Historical launcher discovery continues past rejected candidate to valid second candidate.
              const r24P8Home = path.join(r10Tmp, 'r24-p8-home');
              const r24P8Hh = path.join(r24P8Home, '.hermes');
              const r24P8Co = path.join(r24P8Hh, 'hermes-agent');
              fs.mkdirSync(path.join(r24P8Co, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r24P8Hh, 'bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r24P8Co, 'hermes_cli/main.py'), '# main\\n');
              fs.writeFileSync(path.join(r24P8Co, 'hermes_cli/_launchers.py'), '# hist\\n');
              const r24P8Good = path.join(r24P8Hh, 'bin/hermes');
              fs.writeFileSync(r24P8Good, `#!/bin/sh\\necho "Install directory: ${{r24P8Co}}"\\n`);
              fs.chmodSync(r24P8Good, 0o755);
              const r24SavedHome = process.env.HOME;
              try {{
                process.env.HOME = r24P8Home;
                fs.mkdirSync(path.join(r24P8Home, '.local/bin'), {{ recursive: true }});
                const r24P8Bad = path.join(r24P8Home, '.local/bin/hermes');
                fs.writeFileSync(r24P8Bad, `#!/bin/sh\\nif [ "$1" = "--version" ]; then echo "Install directory: ${{r24P8Co}}"; exit 0; fi\\nexec /usr/bin/python -mhermes_cli.main "$@"\\n`);
                fs.chmodSync(r24P8Bad, 0o755);
                const r24P8Sync = upMod.resolveInstallationLauncherIdentity(r24P8Co, false, r24P8Hh);
                assert.equal(r24P8Sync.launcher, r24P8Good, 'R24 P3-8: sync historical discovery must continue past rejected ~/.local/bin/hermes to valid $HERMES_HOME/bin/hermes');
                const r24P8Async = await upMod.resolveInstallationLauncherIdentityAsync(r24P8Co, false, r24P8Hh);
                assert.equal(r24P8Async.launcher, r24P8Good, 'R24 P3-8: async historical discovery must continue past rejected ~/.local/bin/hermes to valid $HERMES_HOME/bin/hermes');
              }} finally {{
                process.env.HOME = r24SavedHome;
              }}

              // R24 P3-9: foreign checkout B with symlinked main.py is still discovered by directCheckoutRootsFromLauncher & deriveCheckoutRootsFromLauncher.
              const r24P9Fwd = path.join(r23P56Dir, 'fwd-to-sym-co.sh');
              const r24P9Bin = path.join(r23SymCo, 'hermes');
              fs.writeFileSync(r24P9Bin, '#!/bin/sh\\necho sym\\n');
              fs.chmodSync(r24P9Bin, 0o755);
              fs.writeFileSync(r24P9Fwd, `#!/bin/sh\\nexec "${{r24P9Bin}}" "$@"\\n`);
              fs.chmodSync(r24P9Fwd, 0o755);
              assert.ok(upMod.directCheckoutRootsFromLauncher(r24P9Fwd, r23Home, r23P56Dir).roots.includes(fs.realpathSync(r23SymCo)), 'R24 P3-9: directCheckoutRootsFromLauncher must discover foreign checkout with symlinked main.py');
              assert.ok(upMod.deriveCheckoutRootsFromLauncher(r24P9Fwd, r23Home, r23P56Dir).includes(fs.realpathSync(r23SymCo)), 'R24 P3-9: deriveCheckoutRootsFromLauncher must discover foreign checkout with symlinked main.py');

              // --- Round 25 regressions (Codex Round 25 P2-1..P2-7, P3-1..P3-9) ---
              // R25 P2-1: userBinLaunchers omits ~/.local/bin when isolated desktop home is synthesized (no explicit HERMES_HOME).
              const r25IsoHome = path.join(r10Tmp, 'r25-iso-home');
              fs.mkdirSync(path.join(r25IsoHome, '.local/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r25IsoHome, '.local/bin/hermes'), '#!/bin/sh\\necho ok\\n');
              fs.chmodSync(path.join(r25IsoHome, '.local/bin/hermes'), 0o755);
              const r25SavedHome2 = process.env.HOME;
              const r25SavedHH = process.env.HERMES_HOME;
              const r25SavedSuf = process.env.HERMES_DATA_DIR_SUFFIX;
              const r25SavedUD = process.env.HERMES_DESKTOP_USER_DATA_DIR;
              try {{
                process.env.HOME = r25IsoHome;
                delete process.env.HERMES_HOME;
                process.env.HERMES_DATA_DIR_SUFFIX = '-iso';
                delete process.env.HERMES_DESKTOP_USER_DATA_DIR;
                assert.deepEqual(upMod.userBinLaunchers(false, path.join(r25IsoHome, '.hermes-iso')), [], 'R25 P2-1: isolated suffix home must not discover ~/.local/bin/hermes');
                delete process.env.HERMES_DATA_DIR_SUFFIX;
                process.env.HERMES_DESKTOP_USER_DATA_DIR = path.join(r25IsoHome, 'ud');
                assert.deepEqual(upMod.userBinLaunchers(false, path.join(r25IsoHome, 'ud/hermes-home')), [], 'R25 P2-1: isolated user-data home must not discover ~/.local/bin/hermes');
                // Explicit HERMES_HOME still discovers ~/.local/bin/hermes.
                process.env.HERMES_HOME = path.join(r25IsoHome, '.hermes');
                assert.ok(upMod.userBinLaunchers(false, path.join(r25IsoHome, '.hermes')).includes(path.join(r25IsoHome, '.local/bin/hermes')), 'R25 P2-1: explicit HERMES_HOME must preserve user-bin discovery');
              }} finally {{
                process.env.HOME = r25SavedHome2;
                if (r25SavedHH === undefined) delete process.env.HERMES_HOME; else process.env.HERMES_HOME = r25SavedHH;
                if (r25SavedSuf === undefined) delete process.env.HERMES_DATA_DIR_SUFFIX; else process.env.HERMES_DATA_DIR_SUFFIX = r25SavedSuf;
                if (r25SavedUD === undefined) delete process.env.HERMES_DESKTOP_USER_DATA_DIR; else process.env.HERMES_DESKTOP_USER_DATA_DIR = r25SavedUD;
              }}

              // R25 P2-2: checkout.ts passes pinnedIdentity & pinnedLauncher into preflightStateDb, and identity mismatch translates to checkout-unavailable!
              const r25P2Dir = path.join(r10Tmp, 'r25-p2');
              const r25P2Co = path.join(r25P2Dir, 'co');
              fs.mkdirSync(path.join(r25P2Co, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r25P2Co, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r25P2Co, 'scripts/desktop-update'), {{ recursive: true }});
              fs.writeFileSync(path.join(r25P2Co, 'hermes_cli/main.py'), '# main\\n');
              fs.writeFileSync(path.join(r25P2Co, '.hermes/bin/hermes'), `#!/bin/sh\\necho "Install directory: ${{r25P2Co}}"\\n`);
              fs.chmodSync(path.join(r25P2Co, '.hermes/bin/hermes'), 0o755);
              for (const fn of ['posix.sh', 'marker.sh', 'ui.html', 'serve-ui.py']) {{
                fs.copyFileSync(path.join({str(el_tree)!r}, 'scripts/desktop-update', fn), path.join(r25P2Co, 'scripts/desktop-update', fn));
              }}
              fs.chmodSync(path.join(r25P2Co, 'scripts/desktop-update/posix.sh'), 0o755);
              let r25SawPinnedId = false;
              let r25SawPinnedLauncher = false;
              const r25BpMod = await import({str((el_tree / 'apps/desktop/electron/backend-probes.ts').resolve())!r});
              const r25P2Strat = createCheckoutStrategy({{
                hermesHome: r23Home,
                resourcesPath: r23Res,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 0,
                probeGate: async () => false,
                gateForRoot: () => async () => false,
                readSourceUpdate: async () => null,
                resolveUpdateRoot: () => r25P2Co,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: async () => null,
                preflightStateDb: async (_h, _log, uRoot, pId, pLaunch) => {{
                  r25SawPinnedId = Boolean(pId && pId.physicalRoot === fs.realpathSync(r25P2Co));
                  r25SawPinnedLauncher = Boolean(pLaunch && pLaunch.path === path.join(fs.realpathSync(r25P2Co), '.hermes/bin/hermes'));
                  throw new r25BpMod.UpdateInProgressProbeError(uRoot, 'checkout-identity-changed');
                }}
              }});
              const r25P2Res = await r25P2Strat.apply({{ kind: 'checkout', branch: 'main' }});
              assert.equal(r25SawPinnedId, true, 'R25 P2-2: preflightStateDb must receive pinnedPrimaryIdentity');
              assert.equal(r25SawPinnedLauncher, true, 'R25 P2-2: preflightStateDb must receive pinnedLauncher');
              assert.equal(r25P2Res.ok, false, 'R25 P2-2: preflight identity mismatch must fail apply()');
              assert.equal(r25P2Res.error, 'checkout-unavailable', 'R25 P2-2: preflight identity mismatch must map to checkout-unavailable');
              assert.ok(mainSrc.includes('assertPreflightIdentityUnchanged()'), 'R25 P2-2: main.ts preflightStateDb must synchronously revalidate identity & launcher');

              // R25 P2-3: Pending Start-anyway IPC confirmation MUST be rejected after an intervening clearance (both before and after boot repolls new hold)!
              r23UmgMod.resetHoldStateForTests();
              const r25P3Home = path.join(r10Tmp, 'r25-p3-home');
              const r25P3Root = path.join(r10Tmp, 'r25-p3-root');
              fs.mkdirSync(r25P3Home, {{ recursive: true }});
              fs.mkdirSync(r25P3Root, {{ recursive: true }});
              let r25P3State = 'held';
              let r25P3ShownHold = null;
              const r25P3Gate = r23UhwMod.markerGateProbe(
                {{
                  hermesHome: r25P3Home,
                  isWindows: false,
                  updateRoot: () => r25P3Root,
                  checkoutLockMayBeHeld: () => r25P3State !== 'free',
                  readOnlyLockProbe: async () => r25P3State,
                  markerHelper: async () => (r25P3State === 'held' ? {{ kind: 'held' }} : {{ kind: 'absent' }})
                }},
                {{ onHeld: h => {{ r25P3ShownHold = h; }} }}
              );
              const r25IpcHandlers = new Map();
              r23UhwMod.registerUpdateHoldIpc(
                {{ handle: (ch, fn) => r25IpcHandlers.set(ch, fn) }},
                {{
                  isPrimaryBootSender: () => true,
                  bootProgress: () => ({{ updateHold: null }}),
                  currentHold: () => r25P3ShownHold,
                  log: () => {{}},
                  flushLog: () => {{}},
                  quit: () => {{}}
                }}
              );
              const r25Confirm = r25IpcHandlers.get('hermes:update-hold:start-anyway');
              // 1. Boot observes hold #1
              assert.equal(await r25P3Gate(), true, 'R25 P2-3: hold #1 blocks');
              const r25Hold1Id = r25P3ShownHold.holdId;
              // 2. Passive probe sees lock free (clearance increments clearEpoch)
              r25P3State = 'free';
              assert.equal(await r25P3Gate(), false, 'R25 P2-3: passive clearance succeeds');
              // 3a. Even BEFORE boot repolls hold #2 (currentHold still points at hold #1), stale IPC confirmation MUST be refused!
              const r25StaleBeforeRepoll = await r25Confirm({{}}, {{ holdId: r25Hold1Id, confirmed: true }});
              assert.equal(r25StaleBeforeRepoll.ok, false, 'R25 P2-3: pending confirmation must fail immediately after intervening clearance even before repoll');
              // 3b. New hold #2 arrives -> gets a distinct epoch-bound holdId, and old hold #1 ID is refused!
              r25P3State = 'held';
              assert.equal(await r25P3Gate(), true, 'R25 P2-3: hold #2 blocks');
              assert.notEqual(r25P3ShownHold.holdId, r25Hold1Id, 'R25 P2-3: new hold after clearance must receive a new holdId');
              const r25StaleAfterRepoll = await r25Confirm({{}}, {{ holdId: r25Hold1Id, confirmed: true }});
              assert.equal(r25StaleAfterRepoll.ok, false, 'R25 P2-3: old holdId must not authorize hold #2');
              // 3c. Fresh confirmation for hold #2 succeeds and opens hold #2!
              const r25FreshConfirm = await r25Confirm({{}}, {{ holdId: r25P3ShownHold.holdId, confirmed: true }});
              assert.equal(r25FreshConfirm.ok, true, 'R25 P2-3: confirmation for current hold #2 succeeds');
              assert.equal(await r25P3Gate(), false, 'R25 P2-3: confirmed hold #2 opens');

              // R25 P2-4 & P2-5: unisolated `python3 -c`, attached `env -C/B`, `sh -ec 'exec /B/hermes'`, and dynamic `exec "$VAR"` rejected!
              const r25P45Dir = path.join(r10Tmp, 'r25-p45');
              const r25CoA = path.join(r25P45Dir, 'coA');
              const r25CoB = path.join(r25P45Dir, 'coB');
              fs.mkdirSync(path.join(r25CoA, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r25CoB, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r25CoA, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r25CoA, 'hermes_cli/main.py'), '# A\\n');
              fs.writeFileSync(path.join(r25CoB, 'hermes_cli/main.py'), '# B\\n');
              fs.writeFileSync(path.join(r25CoB, 'hermes'), '#!/bin/sh\\necho B\\n');
              fs.chmodSync(path.join(r25CoB, 'hermes'), 0o755);
              const r25UnisoC = path.join(r25P45Dir, 'uniso-c.sh');
              fs.writeFileSync(r25UnisoC, '#!/bin/sh\\nexec /usr/bin/python3 -c "from hermes_cli.main import main; main()" "$@"\\n');
              fs.chmodSync(r25UnisoC, 0o755);
              assert.equal(upMod.directCheckoutRootsFromLauncher(r25UnisoC, r23Home, r25CoA).usesCallerRelativeExec, true, 'R25 P2-4: unisolated python3 -c must set usesCallerRelativeExec=true');
              const r25EnvCAttach = path.join(r25CoA, '.hermes/bin/hermes');
              fs.writeFileSync(r25EnvCAttach, `#!/bin/sh\\nexec /usr/bin/env -C${{r25CoB}} /usr/bin/python3 -m hermes_cli.main "$@"\\n`);
              fs.chmodSync(r25EnvCAttach, 0o755);
              assert.equal(upMod.resolveInstallationLauncherIdentity(r25CoA, false, r23Home).rejected, true, 'R25 P2-5: attached env -C/B must be rejected');
              fs.writeFileSync(r25EnvCAttach, `#!/bin/sh\\nexec /bin/sh -ec 'exec "${{r25CoB}}/hermes" "$@"'\\n`);
              fs.chmodSync(r25EnvCAttach, 0o755);
              assert.equal(upMod.resolveInstallationLauncherIdentity(r25CoA, false, r23Home).rejected, true, 'R25 P2-5: sh -ec forwarding to /B/hermes must be rejected');
              assert.ok(upMod.deriveCheckoutRootsFromLauncher(r25EnvCAttach, r23Home, r25CoA).includes(fs.realpathSync(r25CoB)), 'R25 P2-5: sh -ec must still discover foreign root B for lock monitoring');
              fs.writeFileSync(r25EnvCAttach, '#!/bin/sh\\nexec "$MY_DYNAMIC_BIN" "$@"\\n');
              fs.chmodSync(r25EnvCAttach, 0o755);
              assert.equal(upMod.directCheckoutRootsFromLauncher(r25EnvCAttach, r23Home, r25CoA).hasUnresolvedExec, true, 'R25 P2-5: dynamic exec must set hasUnresolvedExec=true');
              assert.equal(upMod.resolveInstallationLauncherIdentity(r25CoA, false, r23Home).rejected, true, 'R25 P2-5: unproven dynamic exec must be rejected');

              // R25 P3-1: Managed checkout replacement (directory + staged launcher swapped during final gate) returns checkout-unavailable (not update-in-progress)!
              const r25P31Dir = path.join(r10Tmp, 'r25-p31');
              const r25P31Slot = path.join(r25P31Dir, 'slot');
              const r25P31Alt = path.join(r25P31Dir, 'alt');
              const r25P31Ran = path.join(r25P31Dir, 'managed-ran');
              for (const [d, tag] of [[r25P31Slot, 'orig'], [r25P31Alt, 'alt']]) {{
                fs.mkdirSync(path.join(d, 'hermes_cli'), {{ recursive: true }});
                fs.mkdirSync(path.join(d, 'pm'), {{ recursive: true }});
                fs.mkdirSync(path.join(d, '.hermes/bin'), {{ recursive: true }});
                fs.writeFileSync(path.join(d, 'hermes_cli/main.py'), `# ${{tag}}\\n`);
                fs.writeFileSync(path.join(d, '.hermes/bin/hermes'), `#!/bin/sh\\n# ${{tag}}\\ntouch "${{r25P31Ran}}"\\necho '{{"supported":true,"updateAvailable":false,"behind":0}}'\\n`);
                fs.chmodSync(path.join(d, '.hermes/bin/hermes'), 0o755);
              }}
              const r25P31OrigId = upMod.captureCheckoutDirIdentity(r25P31Slot);
              let r25P31GateCalls = 0;
              const r25P31Strat = createCheckoutStrategy({{
                hermesHome: r23Home,
                resourcesPath: r23Res,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 0,
                probeGate: async () => false,
                gateForRoot: () => async () => false,
                readSourceUpdate: async (uRoot, opts) => r24CsMod.readSourceUpdate({{
                  python: null,
                  git: '/usr/bin/git',
                  updateRoot: uRoot,
                  hermesHome: r23Home,
                  setChannel: opts.setChannel,
                  force: opts.force,
                  expectedIdentity: opts.pinnedIdentity,
                  probeGate: async () => false,
                  gateForRoot: () => async () => {{
                    r25P31GateCalls += 1;
                    if (r25P31GateCalls === 4) {{
                      fs.renameSync(r25P31Slot, path.join(r25P31Dir, 'old'));
                      fs.renameSync(r25P31Alt, r25P31Slot);
                    }}
                    return false;
                  }}
                }}),
                resolveUpdateRoot: () => r25P31Slot,
                servingCheckoutIdentity: () => r25P31OrigId,
                resolveUpdaterBinary: () => null,
                remoteGatewayActive: () => false,
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                startHermes: () => {{}},
                stopBackendsForUpdate: async () => {{}},
                repairMacUpdaterHelper: async () => null,
                preflightStateDb: async () => {{}}
              }});
              const r25P31Res = await r25P31Strat.check({{ force: true, setChannel: 'canary' }});
              assert.equal(fs.existsSync(r25P31Ran), false, 'R25 P3-1: managed checkout swap during final gate must NEVER execute launcher');
              assert.equal(r25P31Res.reason, 'checkout-unavailable', 'R25 P3-1: managed checkout swap must report checkout-unavailable (not update-in-progress)');
              assert.ok(mainSrc.includes("result.reason === 'checkout-unavailable' ||\\n      result.error === 'checkout-unavailable' ||\\n      result.error === 'update-already-running'"), 'R25 P3-2 / R52: setUpdateChannel must reject resolved checkout-unavailable and update-already-running');

              // R25 P3-3: resolveSourceInstallationBackend revalidates main.py after final derived gate before spawning --version!
              const r25P33Dir = path.join(r10Tmp, 'r25-p33');
              const r25P33Co = path.join(r25P33Dir, 'co');
              const r25P33Ran = path.join(r25P33Dir, 'ver-ran');
              fs.mkdirSync(path.join(r25P33Co, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r25P33Co, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r25P33Co, 'hermes_cli/main.py'), '# main\\n');
              fs.writeFileSync(path.join(r25P33Co, '.hermes/bin/hermes'), `#!/bin/sh\\ntouch "${{r25P33Ran}}"\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{r25P33Co}}"\\n`);
              fs.chmodSync(path.join(r25P33Co, '.hermes/bin/hermes'), 0o755);
              let r25P33Calls = 0;
              let r25P33Threw = false;
              try {{
                await r23SbMod.resolveSourceInstallationBackend(r25P33Co, ['gateway'], {{
                  hermesHome: r23Home,
                  gateForRoot: () => async () => {{
                    r25P33Calls += 1;
                    // On the derived-gate check inside effectiveProbeGate (call 5), remove main.py!
                    if (r25P33Calls === 5 && fs.existsSync(path.join(r25P33Co, 'hermes_cli/main.py'))) {{
                      fs.unlinkSync(path.join(r25P33Co, 'hermes_cli/main.py'));
                    }}
                    return false;
                  }}
                }});
              }} catch (e) {{
                if (e instanceof r25BpMod.UpdateInProgressProbeError) r25P33Threw = true;
              }}
              assert.equal(r25P33Threw, true, 'R25 P3-3: removing main.py during final derived gate must abort probe');
              assert.equal(fs.existsSync(r25P33Ran), false, 'R25 P3-3: --version must NEVER spawn after main.py removed during final derived gate');

              // R25 P3-4: single-checkout reclaim over pre-protocol-2 checkout falls back to packaged protocol-2 helper!
              const r25P34Dir = path.join(r10Tmp, 'r25-p34');
              const r25P34Home = path.join(r25P34Dir, 'home');
              const r25P34Co = path.join(r25P34Dir, 'legacy-co');
              fs.mkdirSync(path.join(r25P34Home), {{ recursive: true }});
              fs.mkdirSync(path.join(r25P34Co, 'scripts/desktop-update'), {{ recursive: true }});
              fs.writeFileSync(path.join(r25P34Co, 'scripts/desktop-update/posix.sh'), '#!/usr/bin/env bash\\necho legacy-p1\\n');
              fs.chmodSync(path.join(r25P34Co, 'scripts/desktop-update/posix.sh'), 0o755);
              fs.writeFileSync(path.join(r25P34Home, '.hermes-update-in-progress'), '9999999\\n1\\nct:1.0\\nrun:stale-p1\\n');
              const r25ReclaimWithoutFallback = await r23MhMod.runMarkerHelper('reclaim', {{
                updateRoot: r25P34Co,
                hermesHome: r25P34Home,
                isWindows: false,
                resourcesPath: r23Res
              }});
              assert.equal(r25ReclaimWithoutFallback.kind, 'unsupported', 'R25 P3-4: without allowPackagedFallback pre-p2 checkout returns unsupported');
              const r25ReclaimWithFallback = await r23MhMod.runMarkerHelper('reclaim', {{
                updateRoot: r25P34Co,
                hermesHome: r25P34Home,
                isWindows: false,
                resourcesPath: r23Res,
                allowPackagedFallback: true
              }});
              assert.equal(r25ReclaimWithFallback.kind, 'reclaimed', 'R25 P3-4: with allowPackagedFallback single-checkout reclaim succeeds via packaged protocol-2 helper');
              assert.equal(fs.existsSync(path.join(r25P34Home, '.hermes-update-in-progress')), false, 'R25 P3-4: stale marker removed by packaged helper');

              // R25 P3-6: resolveSourceInstallationBackend continues past a historical candidate that fails normal --version health check!
              const r25P36Home = path.join(r10Tmp, 'r25-p36-home');
              const r25P36Hh = path.join(r25P36Home, '.hermes');
              const r25P36Co = path.join(r25P36Hh, 'hermes-agent');
              fs.mkdirSync(path.join(r25P36Co, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r25P36Home, '.local/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r25P36Hh, 'bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r25P36Co, 'hermes_cli/main.py'), '# main\\n');
              fs.writeFileSync(path.join(r25P36Co, 'hermes_cli/_launchers.py'), '# hist\\n');
              const r25P36Bad = path.join(r25P36Home, '.local/bin/hermes');
              const r25P36Good = path.join(r25P36Hh, 'bin/hermes');
              // Candidate 1 passes identity probe (HERMES_INSTALL_ROOT set) but fails normal health probe!
              fs.writeFileSync(r25P36Bad, `#!/bin/sh\\nif [ -n "$HERMES_INSTALL_ROOT" ]; then echo "Install directory: ${{r25P36Co}}"; exit 0; fi\\nexit 1\\n`);
              fs.writeFileSync(r25P36Good, `#!/bin/sh\\necho "Install directory: ${{r25P36Co}}"\\n`);
              fs.chmodSync(r25P36Bad, 0o755);
              fs.chmodSync(r25P36Good, 0o755);
              const r25SavedH36 = process.env.HOME;
              try {{
                process.env.HOME = r25P36Home;
                const r25P36Backend = await r23SbMod.resolveSourceInstallationBackend(r25P36Co, ['gateway'], {{ hermesHome: r25P36Hh }});
                assert.ok(r25P36Backend && r25P36Backend.launcherPath === r25P36Good, 'R25 P3-6: resolveSourceInstallationBackend must continue past failing-health historical candidate to healthy $HERMES_HOME/bin/hermes');
                // R26 Finding 4: historical candidate that echoes Install directory: <rootA> when HERMES_INSTALL_ROOT is set,
                // but echoes Install directory: <rootB> when HERMES_INSTALL_ROOT is unset (normal health probe!) must be rejected,
                // continuing to healthy $HERMES_HOME/bin/hermes!
                const r26AltCo = path.join(r10Tmp, 'r26-alt-co');
                fs.mkdirSync(r26AltCo, {{ recursive: true }});
                fs.writeFileSync(r25P36Bad, `#!/bin/sh\\nif [ -n "$HERMES_INSTALL_ROOT" ]; then echo "Install directory: ${{r25P36Co}}"; else echo "Install directory: ${{r26AltCo}}"; fi\\n`);
                fs.chmodSync(r25P36Bad, 0o755);
                const r26HistBackend = await r23SbMod.resolveSourceInstallationBackend(r25P36Co, ['gateway'], {{ hermesHome: r25P36Hh }});
                assert.ok(r26HistBackend && r26HistBackend.launcherPath === r25P36Good, 'R26 F4: normal --version reporting another checkout must reject historical candidate and fall through to $HERMES_HOME/bin/hermes');
                // R27 F2: resolveInstallationLauncherIdentityAsync / resolveInstallationLauncherIdentity AND resolveLocalRuntimeVersion
                // must ALSO reject the redirecting historical candidate and select $HERMES_HOME/bin/hermes!
                const r27SyncId = upMod.resolveInstallationLauncherIdentity(r25P36Co, false, r25P36Hh);
                assert.equal(r27SyncId.launcher, r25P36Good, 'R27 F2: sync resolveInstallationLauncherIdentity must reject historical candidate whose normal --version reports another checkout');
                const r27AsyncId = await upMod.resolveInstallationLauncherIdentityAsync(r25P36Co, false, r25P36Hh);
                assert.equal(r27AsyncId.launcher, r25P36Good, 'R27 F2: async resolveInstallationLauncherIdentityAsync must reject historical candidate whose normal --version reports another checkout');
              }} finally {{
                process.env.HOME = r25SavedH36;
              }}

              // R26 Findings 1, 2, 3: updater-process.ts rejects bare PATH/env-PATH exec, expanded python script/-c/-m,
              // foreign checkout non-shell shebangs, and tracks standalone body `cd` consistently.
              const r26FwdDir = path.join(r10Tmp, 'r26-fwd');
              const r26CoA = path.join(r26FwdDir, 'coA');
              const r26CoB = path.join(r26FwdDir, 'coB');
              fs.mkdirSync(path.join(r26CoA, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r26CoB, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r26CoB, 'venv/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r26CoA, 'hermes_cli/main.py'), '# A\\n');
              fs.writeFileSync(path.join(r26CoB, 'hermes_cli/main.py'), '# B\\n');
              fs.writeFileSync(path.join(r26CoB, 'venv/bin/python3'), '#!/bin/sh\\nexit 0\\n');
              fs.chmodSync(path.join(r26CoB, 'venv/bin/python3'), 0o755);
              const r26EnvPathW = path.join(r26FwdDir, 'env-path.sh');
              fs.writeFileSync(r26EnvPathW, `#!/bin/sh\\nexec /usr/bin/env PATH=${{r26CoB}}/.hermes/bin hermes "$@"\\n`);
              fs.chmodSync(r26EnvPathW, 0o755);
              assert.equal(upMod.directCheckoutRootsFromLauncher(r26EnvPathW, r23Home, r26CoA).hasUnresolvedExec, true, 'R26 F1: env PATH=... bare hermes must set hasUnresolvedExec=true');
              const r26PyExpW = path.join(r26FwdDir, 'py-exp.sh');
              fs.writeFileSync(r26PyExpW, '#!/bin/sh\\nexec /usr/bin/python3 "$ENTRYPOINT" "$@"\\n');
              fs.chmodSync(r26PyExpW, 0o755);
              assert.equal(upMod.directCheckoutRootsFromLauncher(r26PyExpW, r23Home, r26CoA).hasUnresolvedExec, true, 'R26 F2: python "$ENTRYPOINT" must set hasUnresolvedExec=true');
              const r26PyCExpW = path.join(r26FwdDir, 'py-cexp.sh');
              fs.writeFileSync(r26PyCExpW, '#!/bin/sh\\nexec /usr/bin/python3 -I -c "$CODE" "$@"\\n');
              fs.chmodSync(r26PyCExpW, 0o755);
              assert.equal(upMod.directCheckoutRootsFromLauncher(r26PyCExpW, r23Home, r26CoA).hasUnresolvedExec, true, 'R26 F2: python -I -c "$CODE" must set hasUnresolvedExec=true');
              const r26ForeignSb1 = path.join(r26FwdDir, 'sb-direct.py');
              fs.writeFileSync(r26ForeignSb1, `#!${{r26CoB}}/venv/bin/python3\\nprint(1)\\n`);
              fs.chmodSync(r26ForeignSb1, 0o755);
              assert.ok(upMod.directCheckoutRootsFromLauncher(r26ForeignSb1, r23Home, r26CoA).roots.includes(fs.realpathSync(r26CoB)), 'R26 F3: foreign checkout shebang must surface target checkout root');
              const r26ForeignSb2 = path.join(r26FwdDir, 'sb-env.py');
              fs.writeFileSync(r26ForeignSb2, `#!/usr/bin/env ${{r26CoB}}/venv/bin/python3\\nprint(1)\\n`);
              fs.chmodSync(r26ForeignSb2, 0o755);
              assert.ok(upMod.directCheckoutRootsFromLauncher(r26ForeignSb2, r23Home, r26CoA).roots.includes(fs.realpathSync(r26CoB)), 'R26 F3: #!/usr/bin/env foreign checkout shebang must surface target checkout root');
              const r26BodyCdOwn = path.join(r26FwdDir, 'body-cd-own.sh');
              fs.writeFileSync(r26BodyCdOwn, `#!/bin/sh\\ncd ${{r26CoA}}\\nexec /usr/bin/python3 -m hermes_cli.main "$@"\\n`);
              fs.chmodSync(r26BodyCdOwn, 0o755);
              const r26OwnRes = upMod.directCheckoutRootsFromLauncher(r26BodyCdOwn, r23Home, r26CoA);
              assert.equal(r26OwnRes.usesCallerRelativeExec, false, 'R26 F3b: standalone cd <own> before python -m must pin cwd');
              assert.equal(r26OwnRes.hasUnresolvedExec, false, 'R26 F3b: standalone cd <own> before python -m must not be unresolved');
              const r26BodyCdOther = path.join(r26FwdDir, 'body-cd-other.sh');
              fs.writeFileSync(r26BodyCdOther, `#!/bin/sh\\ncd ${{r26CoB}}\\nexec /usr/bin/python3 -m hermes_cli.main "$@"\\n`);
              fs.chmodSync(r26BodyCdOther, 0o755);
              assert.ok(upMod.directCheckoutRootsFromLauncher(r26BodyCdOther, r23Home, r26CoA).roots.includes(fs.realpathSync(r26CoB)), 'R26 F3b: standalone cd <other> before python -m must surface other checkout root');

              // R27 F4: shebang #!/usr/bin/env -S ... sh, env PATH=... /bin/sh -c 'exec python3 ...',
              // export PATH=... / PATH=... exec ..., env PYTHONPATH=... python3 -P, conditional cd inside if,
              // and subshell (cd ...) must ALL be rejected by directCheckoutRootsFromLauncher!
              for (const [r27Label, r27Body] of [
                ['shebang env -S sh', `#!/usr/bin/env -S PATH=${{r26CoB}}/venv/bin:/bin sh\\nexec python3 -I -m hermes_cli.main "$@"\\n`],
                ['env PATH sh -c python3', `#!/bin/sh\\nexec /usr/bin/env PATH=${{r26CoB}}/venv/bin:/bin /bin/sh -c 'exec python3 -I -m hermes_cli.main "$@"' sh "$@"\\n`],
                ['export PATH bare python3', `#!/bin/sh\\nexport PATH=${{r26CoB}}/venv/bin:$PATH\\nexec python3 -I -m hermes_cli.main "$@"\\n`],
                ['prefix PATH exec python3', `#!/bin/sh\\nPATH=${{r26CoB}}/venv/bin:$PATH exec python3 -I -m hermes_cli.main "$@"\\n`],
                ['env PYTHONPATH python3 -P', `#!/bin/sh\\nexec /usr/bin/env PYTHONPATH=${{r26CoB}} /usr/bin/python3 -P -m hermes_cli.main "$@"\\n`],
                ['conditional cd inside if', `#!/bin/sh\\ncd ${{r26CoB}}\\nif [ "$1" = "--version" ]; then cd ${{r26CoA}}; fi\\nexec /usr/bin/python3 -m hermes_cli.main "$@"\\n`],
                ['subshell (cd own)', `#!/bin/sh\\n(cd ${{r26CoA}} && true); exec /usr/bin/python3 -m hermes_cli.main "$@"\\n`],
              ]) {{
                const r27W = path.join(r26FwdDir, `r27-${{r27Label.replace(/[^a-z0-9]+/gi, '-')}}.sh`);
                fs.writeFileSync(r27W, r27Body);
                fs.chmodSync(r27W, 0o755);
                const r27D = upMod.directCheckoutRootsFromLauncher(r27W, r23Home, r26CoA);
                const r27Rej = r27D.usesCallerRelativeExec || r27D.hasUnresolvedExec || r27D.roots.some(r => r !== fs.realpathSync(r26CoA));
                assert.equal(r27Rej, true, `R27 F4: ${{r27Label}} must be rejected`);
              }}

              // R26 Finding 5: Checkout swap during EVERY gate phase inside strategy.check() (including phase 2 inside
              // resolveInstallationLauncherIdentityAsync) must consistently resolve with reason='checkout-unavailable',
              // never throwing UpdateInProgressProbeError ('update-in-progress').
              for (const swapPhase of [1, 2, 3, 4]) {{
                const r26SwDir = path.join(r10Tmp, `r26-swap-${{swapPhase}}`);
                const r26SwSlot = path.join(r26SwDir, 'slot');
                const r26SwAlt = path.join(r26SwDir, 'alt');
                const r26SwOld = path.join(r26SwDir, 'old');
                for (const [d, tag] of [[r26SwSlot, 'orig'], [r26SwAlt, 'alt']]) {{
                  fs.mkdirSync(path.join(d, 'hermes_cli'), {{ recursive: true }});
                  fs.mkdirSync(path.join(d, 'pm'), {{ recursive: true }});
                  fs.mkdirSync(path.join(d, '.hermes/bin'), {{ recursive: true }});
                  fs.writeFileSync(path.join(d, 'hermes_cli/main.py'), `# ${{tag}}\\n`);
                  fs.writeFileSync(path.join(d, '.hermes/bin/hermes'), `#!/bin/sh\\n# ${{tag}}\\necho '{{"supported":true,"updateAvailable":false,"behind":0}}'\\n`);
                  fs.chmodSync(path.join(d, '.hermes/bin/hermes'), 0o755);
                }}
                const r26SwOrigId = upMod.captureCheckoutDirIdentity(r26SwSlot);
                let r26SwCalls = 0;
                const r26SwStrat = createCheckoutStrategy({{
                  hermesHome: r23Home,
                  resourcesPath: r23Res,
                  isWindows: false,
                  isMac: false,
                  defaultUpdateBranch: 'main',
                  updateHandoffDwellMs: 0,
                  probeGate: async () => false,
                  gateForRoot: () => async () => false,
                  readSourceUpdate: async (uRoot, opts) => r24CsMod.readSourceUpdate({{
                    python: null,
                    updateRoot: uRoot,
                    hermesHome: r23Home,
                    expectedIdentity: opts?.pinnedIdentity,
                    gateForRoot: () => async () => {{
                      r26SwCalls += 1;
                      if (r26SwCalls === swapPhase && fs.existsSync(r26SwAlt)) {{
                        fs.renameSync(r26SwSlot, r26SwOld);
                        fs.renameSync(r26SwAlt, r26SwSlot);
                      }}
                      return false;
                    }}
                  }}),
                  resolveUpdateRoot: () => r26SwSlot,
                  servingCheckoutIdentity: () => r26SwOrigId,
                  servingCheckoutRoot: () => r26SwSlot,
                  rememberLog: () => {{}},
                  emitUpdateProgress: () => {{}},
                  startHermes: async () => {{}},
                  stopBackendsForUpdate: async () => {{}},
                  repairMacUpdaterHelper: () => {{}},
                  preflightStateDb: async () => {{}},
                  runningAppBundle: () => null,
                  remoteGatewayActive: () => false,
                  markQuittingForHandoff: () => {{}},
                  quit: () => {{}}
                }});
                const r26SwRes = await r26SwStrat.check({{ force: true }});
                assert.equal(r26SwRes.reason, 'checkout-unavailable', `R26 F5: checkout swap at gate phase ${{swapPhase}} must resolve as checkout-unavailable`);
              }}

              // R27 F3: Checkout swap during apply() (both early-PM manual branch and capturePinnedLauncher mismatch/post-probe)
              // must consistently return error='checkout-unavailable' without running preflightStateDb or returning installation-launcher-missing!
              for (const r27Mode of ['early-pm-manual', 'posix-mismatch', 'posix-post-probe']) {{
                const r27SwDir = path.join(r10Tmp, `r27-apply-${{r27Mode}}`);
                const r27Home = path.join(r27SwDir, 'home');
                const r27Hh = path.join(r27Home, '.hermes');
                const r27Slot = path.join(r27Hh, 'hermes-agent');
                const r27Alt = path.join(r27SwDir, 'alt');
                const r27Old = path.join(r27SwDir, 'old');
                fs.mkdirSync(path.join(r27Home, '.local/bin'), {{ recursive: true }});
                for (const [d, tag] of [[r27Slot, 'orig'], [r27Alt, 'alt']]) {{
                  fs.mkdirSync(path.join(d, 'hermes_cli'), {{ recursive: true }});
                  fs.mkdirSync(path.join(d, 'pm'), {{ recursive: true }});
                  fs.writeFileSync(path.join(d, 'hermes_cli/main.py'), `# ${{tag}}\\n`);
                  fs.writeFileSync(path.join(d, 'hermes_cli/_launchers.py'), '# hist\\n');
                  if (r27Mode !== 'early-pm-manual') {{
                    fs.mkdirSync(path.join(d, 'scripts/desktop-update'), {{ recursive: true }});
                    fs.writeFileSync(path.join(d, 'scripts/desktop-update/runtime.ps1'), 'OK\\n');
                    fs.writeFileSync(path.join(d, 'scripts/desktop-update/posix.sh'), '#!/bin/sh\\n# hermes-launcher-pin: 1\\n');
                  }}
                }}
                const r27Hist = path.join(r27Home, '.local/bin/hermes');
                const r27Flag = path.join(r27SwDir, 'swapped');
                if (r27Mode === 'posix-mismatch') {{
                  fs.writeFileSync(r27Hist, `#!/bin/sh\\nif [ ! -f ${{JSON.stringify(r27Flag)}} ]; then mv ${{JSON.stringify(r27Slot)}} ${{JSON.stringify(r27Old)}} && mv ${{JSON.stringify(r27Alt)}} ${{JSON.stringify(r27Slot)}} && touch ${{JSON.stringify(r27Flag)}}; fi\\necho "Install directory: ${{r27Alt}}"\\n`);
                }} else {{
                  fs.writeFileSync(r27Hist, `#!/bin/sh\\nif [ ! -f ${{JSON.stringify(r27Flag)}} ]; then mv ${{JSON.stringify(r27Slot)}} ${{JSON.stringify(r27Old)}} && mv ${{JSON.stringify(r27Alt)}} ${{JSON.stringify(r27Slot)}} && touch ${{JSON.stringify(r27Flag)}}; fi\\necho "Install directory: ${{r27Slot}}"\\n`);
                }}
                fs.chmodSync(r27Hist, 0o755);
                const r27OrigId = upMod.captureCheckoutDirIdentity(r27Slot);
                let r27PreflightRan = false;
                const r27SavedH = process.env.HOME;
                try {{
                  process.env.HOME = r27Home;
                  const r27Strat = createCheckoutStrategy({{
                    hermesHome: r27Hh,
                    resourcesPath: r23Res,
                    isWindows: false,
                    isMac: false,
                    defaultUpdateBranch: 'main',
                    updateHandoffDwellMs: 0,
                    probeGate: async () => false,
                    gateForRoot: () => async () => false,
                    readSourceUpdate: async () => ({{ supported: true, updateAvailable: true, behind: 1, branch: 'main' }}),
                    resolveUpdaterBinary: () => null,
                    resolveUpdateRoot: () => r27Slot,
                    servingCheckoutIdentity: () => r27OrigId,
                    servingCheckoutRoot: () => r27Slot,
                    rememberLog: () => {{}},
                    emitUpdateProgress: () => {{}},
                    startHermes: async () => {{}},
                    stopBackendsForUpdate: async () => {{}},
                    repairMacUpdaterHelper: () => {{}},
                    preflightStateDb: async () => {{ r27PreflightRan = true; }},
                    runningAppBundle: () => null,
                    remoteGatewayActive: () => false,
                    markQuittingForHandoff: () => {{}},
                    quit: () => {{}}
                  }});
                  const r27Res = await r27Strat.apply();
                  assert.equal(r27Res.ok, false, `R27 F3 (${{r27Mode}}): swapped checkout apply must fail`);
                  assert.equal(r27Res.error, 'checkout-unavailable', `R27 F3 (${{r27Mode}}): swapped checkout apply must report checkout-unavailable, got ${{r27Res.error}}`);
                  assert.equal(r27PreflightRan, false, `R27 F3 (${{r27Mode}}): swapped checkout must not reach preflightStateDb`);
                }} finally {{
                  process.env.HOME = r27SavedH;
                }}
              }}

              // R21 P3-5 / R22 P3-4: Behavioral cancellation tests on production coordinateDeferredWrapperRelaunch
              // across BOTH predictions, reportParkedRun, legacy dialog, AND non-cancelled control.
              for (const cancelStage of ['pred1', 'report', 'pred2', 'dialog']) {{
                let cancelled = false;
                let predCount = 0;
                let relaunched = false;
                const res = await bsMod.coordinateDeferredWrapperRelaunch({{
                  canRelaunch: () => true,
                  isCancelled: () => cancelled,
                  predictTarget: async () => {{
                    predCount += 1;
                    if (cancelStage === 'pred1' && predCount === 1) cancelled = true;
                    if (cancelStage === 'pred2' && predCount === 2) cancelled = true;
                    return 'legacy-native';
                  }},
                  reportParkedRun: async () => {{
                    if (cancelStage === 'report') cancelled = true;
                    return {{ openUpdates: true, closeHolders: false }};
                  }},
                  shouldOpenUpdates: () => true,
                  showLegacyFallbackDialog: async () => {{
                    if (cancelStage === 'dialog') cancelled = true;
                  }},
                  relaunch: () => {{
                    relaunched = true;
                    return true;
                  }}
                }});
                assert.equal(res, false, `R21 P3-5 / R22 P3-4: cancellation during ${{cancelStage}} must return false`);
                assert.equal(relaunched, false, `R21 P3-5 / R22 P3-4: cancellation during ${{cancelStage}} must NOT relaunch`);
              }}
              let r22ControlRelaunched = false;
              let r22ControlDialogShown = false;
              const r22ControlRes = await bsMod.coordinateDeferredWrapperRelaunch({{
                canRelaunch: () => true,
                isCancelled: () => false,
                predictTarget: async () => 'legacy-native',
                reportParkedRun: async () => ({{ openUpdates: true, closeHolders: false }}),
                shouldOpenUpdates: () => true,
                showLegacyFallbackDialog: async () => {{ r22ControlDialogShown = true; }},
                relaunch: () => {{ r22ControlRelaunched = true; return true; }}
              }});
              assert.equal(r22ControlRes, true, 'R21 P3-5 / R22 P3-4: non-cancelled control must return true');
              assert.equal(r22ControlDialogShown, true, 'R21 P3-5 / R22 P3-4: non-cancelled legacy control must show fallback dialog');
              assert.equal(r22ControlRelaunched, true, 'R21 P3-5 / R22 P3-4: non-cancelled control must invoke relaunch');

              // R22 P2-1 / P3-4: Artifact-level resolvePosixScriptHandoff test against an ordinary unmodified
              // upstream checkout (without # hermes-launcher-pin: 1) selects packaged resources/desktop-update/posix.sh,
              // and refuses automatic handoff (returns null) when neither checkout nor resources has pinned verifier.
              const r22P1Dir = path.join(r10Tmp, 'r22-p1');
              const r22P1StockCo = path.join(r22P1Dir, 'stock-v108');
              const r22P1ResDir = path.join(r22P1Dir, 'resources');
              const r22P1EmptyRes = path.join(r22P1Dir, 'empty-resources');
              fs.mkdirSync(path.join(r22P1StockCo, 'scripts/desktop-update'), {{ recursive: true }});
              fs.mkdirSync(path.join(r22P1ResDir, 'desktop-update'), {{ recursive: true }});
              fs.mkdirSync(r22P1EmptyRes, {{ recursive: true }});
              // Ordinary unmodified upstream posix.sh: has protocol 2, NO hermes-launcher-pin: 1!
              fs.writeFileSync(path.join(r22P1StockCo, 'scripts/desktop-update/posix.sh'), '#!/usr/bin/env bash\\n# hermes-handoff-protocol: 2\\necho STOCK_UNPINNED\\n');
              fs.chmodSync(path.join(r22P1StockCo, 'scripts/desktop-update/posix.sh'), 0o755);
              for (const fn of ['posix.sh', 'marker.sh', 'ui.html', 'serve-ui.py']) {{
                const srcFile = path.join({str(el_tree)!r}, 'scripts/desktop-update', fn);
                if (fs.existsSync(srcFile)) {{
                  fs.copyFileSync(srcFile, path.join(r22P1ResDir, 'desktop-update', fn));
                  if (fn === 'posix.sh') fs.chmodSync(path.join(r22P1ResDir, 'desktop-update', fn), 0o755);
                }}
              }}
              const r22P1Resolved = upMod.resolvePosixScriptHandoff(r22P1StockCo, {{ isWindows: false, resourcesPath: r22P1ResDir }});
              assert.ok(r22P1Resolved, 'R22 P2-1: resolvePosixScriptHandoff must select packaged verified script for stock upstream checkout');
              assert.equal(r22P1Resolved.scriptPath, path.join(r22P1ResDir, 'desktop-update/posix.sh'), 'R22 P2-1: must select packaged verified posix.sh instead of unpinned stock checkout script');
              assert.equal(upMod.resolvePosixScriptHandoff(r22P1StockCo, {{ isWindows: false, resourcesPath: r22P1EmptyRes }}), null, 'R22 P2-1: must fail closed to manual command when neither checkout nor package supports launcher pinning');

              // ── Round 28 behavioral regressions (P2-1..P2-11, P3-1, P3-4, P3-5) ──
              const sbMod = r23SbMod;
              const brMod = brMod20;
              const {{ execFileSync, spawnSync }} = await import('node:child_process');
              const r28Dir = path.join(r10Tmp, 'r28');
              const r28CoA = path.join(r28Dir, 'co-a');
              const r28CoB = path.join(r28Dir, 'co-b');
              const r28CoC = path.join(r28Dir, 'co-c');
              const r28FakeHome = path.join(r28Dir, 'fakehome');
              const r28HermesHome = path.join(r28Dir, 'hermeshome');
              for (const d of [r28CoA, r28CoB, r28CoC]) {{
                fs.mkdirSync(path.join(d, 'hermes_cli'), {{ recursive: true }});
                fs.writeFileSync(path.join(d, 'hermes_cli/main.py'), '# main\\n');
              }}
              fs.writeFileSync(path.join(r28CoA, 'hermes_cli/_launchers.py'), '# hist\\n');
              fs.mkdirSync(path.join(r28FakeHome, '.local/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r28HermesHome, 'bin'), {{ recursive: true }});
              const r28RealA = fs.realpathSync(r28CoA);
              const r28RealB = fs.realpathSync(r28CoB);
              const r28RealC = fs.realpathSync(r28CoC);

              // R28 P2-1: Inherited HERMES_INSTALL_ROOT=A must NOT defeat normal identity probes.
              const r28Hist1 = path.join(r28FakeHome, '.local/bin/hermes');
              const r28Hist2 = path.join(r28HermesHome, 'bin/hermes');
              fs.writeFileSync(
                r28Hist1,
                `#!/bin/sh\\nif [ -n "$HERMES_INSTALL_ROOT" ]; then echo "Hermes Agent 1.0.8"; echo "Install directory: ${{r28RealA}}"; else echo "Hermes Agent 1.0.8"; echo "Install directory: ${{r28RealB}}"; fi\\n`
              );
              fs.chmodSync(r28Hist1, 0o755);
              fs.writeFileSync(
                r28Hist2,
                `#!/bin/sh\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{r28RealA}}"\\n`
              );
              fs.chmodSync(r28Hist2, 0o755);
              const r28SavedHome = process.env.HOME;
              const r28SavedInstallRoot = process.env.HERMES_INSTALL_ROOT;
              process.env.HOME = r28FakeHome;
              process.env.HERMES_INSTALL_ROOT = r28RealA;
              try {{
                const syncId = upMod.resolveInstallationLauncherIdentity(r28CoA, false, r28HermesHome);
                assert.equal(syncId.launcher, r28Hist2, 'R28 P2-1: sync resolver must skip redirecting candidate even with inherited HERMES_INSTALL_ROOT');
                const asyncId = await upMod.resolveInstallationLauncherIdentityAsync(r28CoA, false, r28HermesHome, async () => false, () => async () => false);
                assert.equal(asyncId.launcher, r28Hist2, 'R28 P2-1: async resolver must skip redirecting candidate even with inherited HERMES_INSTALL_ROOT');
                const srcBackend = await sbMod.resolveSourceInstallationBackend(r28CoA, ['gateway'], {{ hermesHome: r28HermesHome, probeGate: async () => false, gateForRoot: () => async () => false }});
                assert.equal(srcBackend?.launcherPath, r28Hist2, 'R28 P2-1: resolveSourceInstallationBackend must skip redirecting candidate under inherited HERMES_INSTALL_ROOT');
                const locVer = await resolveLocalRuntimeVersion(r28CoA, r28HermesHome, {{ cacheTtlMs: 0, probeGate: async () => false, gateForRoot: () => async () => false }});
                assert.equal(locVer, '1.0.8', 'R28 P2-1/P3-4: resolveLocalRuntimeVersion must resolve version from non-redirecting candidate under inherited HERMES_INSTALL_ROOT');
              }} finally {{
                process.env.HOME = r28SavedHome;
                if (r28SavedInstallRoot === undefined) delete process.env.HERMES_INSTALL_ROOT;
                else process.env.HERMES_INSTALL_ROOT = r28SavedInstallRoot;
              }}

              // R28 P2-2: Historical launcher replaced during async gate between probe 1 and probe 2 must NOT execute replacement.
              const r28SwapHit = path.join(r28Dir, 'swap-probe2-ran');
              const r28SwapHome = path.join(r28Dir, 'swaphome');
              fs.mkdirSync(path.join(r28SwapHome, '.local/bin'), {{ recursive: true }});
              const r28SwapCand = path.join(r28SwapHome, '.local/bin/hermes');
              fs.writeFileSync(r28SwapCand, `#!/bin/sh\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{r28RealA}}"\\n`);
              fs.chmodSync(r28SwapCand, 0o755);
              process.env.HOME = r28SwapHome;
              try {{
                let r28GateCalls = 0;
                await assert.rejects(
                  () => upMod.resolveInstallationLauncherIdentityAsync(
                    r28CoA,
                    false,
                    path.join(r28Dir, 'swap-hh'),
                    async () => {{
                      r28GateCalls += 1;
                      if (r28GateCalls === 2) {{
                        fs.writeFileSync(r28SwapCand, `#!/bin/sh\\ntouch ${{JSON.stringify(r28SwapHit)}}\\necho "Install directory: ${{r28RealB}}"\\n`);
                        fs.chmodSync(r28SwapCand, 0o755);
                      }}
                      return false;
                    }},
                    () => async () => false
                  ),
                  err => err instanceof UpdateInProgressProbeError
                );
                assert.equal(fs.existsSync(r28SwapHit), false, 'R28 P2-2: replaced historical launcher must NOT execute probe 2');
              }} finally {{
                process.env.HOME = r28SavedHome;
              }}

              // R28 P2-3 & P3-4: parseReportedInstallDirectory & direct resolveLocalRuntimeVersion invalid/absent/conflicting cases.
              assert.deepEqual(upMod.parseReportedInstallDirectory('Hermes Agent 1.0.8\\n'), {{ state: 'absent', root: null }});
              assert.deepEqual(upMod.parseReportedInstallDirectory('Install directory:\\n'), {{ state: 'invalid', root: null }});
              assert.deepEqual(upMod.parseReportedInstallDirectory('Install directory: /nonexistent-r28-dir\\n'), {{ state: 'invalid', root: null }});
              assert.deepEqual(upMod.parseReportedInstallDirectory(`Install directory: ${{r28RealA}}\\nInstall directory: ${{r28RealB}}\\n`), {{ state: 'invalid', root: null }});
              assert.deepEqual(upMod.parseReportedInstallDirectory(`Install directory: ${{r28RealA}}\\nInstall directory: ${{r28RealA}}\\n`), {{ state: 'valid', root: r28RealA }});
              assert.equal(upMod.reportedInstallDirectory(`Install directory: ${{r28RealA}}\\nInstall directory: ${{r28RealB}}\\n`), null);

              // Direct resolveLocalRuntimeVersion: historical candidate whose final output omits or emits invalid Install directory returns ''.
              const r28VerFlipFlag = path.join(r28Dir, 'ver-flip-flag');
              const r28VerHome = path.join(r28Dir, 'verhome');
              fs.mkdirSync(path.join(r28VerHome, '.local/bin'), {{ recursive: true }});
              const r28VerCand = path.join(r28VerHome, '.local/bin/hermes');
              for (const [vLabel, finalOut] of [
                ['absent', 'Hermes Agent 1.0.8'],
                ['empty', 'Hermes Agent 1.0.8\\nInstall directory:'],
                ['missing', 'Hermes Agent 1.0.8\\nInstall directory: /nonexistent-r28-path'],
                ['conflicting', `Hermes Agent 1.0.8\\nInstall directory: ${{r28RealA}}\\nInstall directory: ${{r28RealB}}`]
              ]) {{
                fs.rmSync(r28VerFlipFlag, {{ force: true }});
                fs.writeFileSync(
                  r28VerCand,
                  `#!/bin/sh\\nif [ ! -f ${{JSON.stringify(r28VerFlipFlag)}} ]; then echo 1 > ${{JSON.stringify(r28VerFlipFlag)}}; echo "Install directory: ${{r28RealA}}"; exit 0; fi\\ncnt=$(cat ${{JSON.stringify(r28VerFlipFlag)}})\\nif [ "$cnt" = "1" ]; then echo 2 > ${{JSON.stringify(r28VerFlipFlag)}}; echo "Install directory: ${{r28RealA}}"; exit 0; fi\\nprintf '%b\\n' ${{JSON.stringify(finalOut)}}\\n`
                );
                fs.chmodSync(r28VerCand, 0o755);
                process.env.HOME = r28VerHome;
                try {{
                  const gotVer = await resolveLocalRuntimeVersion(r28CoA, path.join(r28Dir, 'ver-hh'), {{ cacheTtlMs: 0, probeGate: async () => false, gateForRoot: () => async () => false }});
                  assert.equal(gotVer, '', `R28 P2-3/P3-4: resolveLocalRuntimeVersion must reject historical final output (${{vLabel}}), got ${{gotVer}}`);
                }} finally {{
                  process.env.HOME = r28SavedHome;
                }}
              }}
              // Staged launcher emitting empty / missing / conflicting Install directory rejected by both resolveLocalRuntimeVersion and resolveSourceInstallationBackend.
              const r28StagedCo = path.join(r28Dir, 'staged-co');
              fs.mkdirSync(path.join(r28StagedCo, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r28StagedCo, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r28StagedCo, 'pm'), {{ recursive: true }});
              fs.writeFileSync(path.join(r28StagedCo, 'hermes_cli/main.py'), '# main\\n');
              const r28StagedCli = path.join(r28StagedCo, '.hermes/bin/hermes');
              for (const [sLabel, badOut] of [
                ['empty', 'Hermes Agent 1.0.8\\nInstall directory:'],
                ['missing', 'Hermes Agent 1.0.8\\nInstall directory: /nonexistent-r28-staged'],
                ['conflicting', `Hermes Agent 1.0.8\\nInstall directory: ${{fs.realpathSync(r28StagedCo)}}\\nInstall directory: ${{r28RealB}}`]
              ]) {{
                fs.writeFileSync(r28StagedCli, `#!/bin/sh\\nprintf '%b\\n' ${{JSON.stringify(badOut)}}\\n`);
                fs.chmodSync(r28StagedCli, 0o755);
                assert.equal(
                  await resolveLocalRuntimeVersion(r28StagedCo, r28HermesHome, {{ cacheTtlMs: 0, probeGate: async () => false, gateForRoot: () => async () => false }}),
                  '',
                  `R28 P2-3/P3-4: resolveLocalRuntimeVersion must reject staged launcher with ${{sLabel}} Install directory`
                );
                assert.equal(
                  await sbMod.resolveSourceInstallationBackend(r28StagedCo, ['gateway'], {{ hermesHome: r28HermesHome, probeGate: async () => false, gateForRoot: () => async () => false }}),
                  null,
                  `R28 P2-3: resolveSourceInstallationBackend must reject staged launcher with ${{sLabel}} Install directory`
                );
              }}

              // R28 P2-4: Managed readSourceUpdate & capturePinnedLauncher/early-PM apply must reject staged launcher whose normal --version reports B.
              const r28SrcCheckHit = path.join(r28Dir, 'r28-source-check-hit');
              fs.writeFileSync(
                r28StagedCli,
                `#!/bin/sh\\nif [ "$1" = "--version" ]; then echo "Hermes Agent 1.0.8"; echo "Install directory: ${{r28RealB}}"; exit 0; fi\\ntouch ${{JSON.stringify(r28SrcCheckHit)}}\\necho '{{"supported":true}}'\\n`
              );
              fs.chmodSync(r28StagedCli, 0o755);
              await assert.rejects(
                () => readSourceUpdate({{
                  python: null,
                  git: null,
                  updateRoot: r28StagedCo,
                  hermesHome: r28HermesHome,
                  setChannel: 'main',
                  probeGate: async () => false,
                  gateForRoot: () => async () => false
                }}),
                /no longer matches|missing/
              );
              assert.equal(fs.existsSync(r28SrcCheckHit), false, 'R28 P2-4: readSourceUpdate must NOT execute source_check when staged launcher normal --version reports B');
              // Early-PM manual apply (no runtime.ps1) AND normal posix apply both refuse the redirecting staged launcher.
              let r28EarlyPreflight = false;
              const r28EarlyStrat = coMod.createCheckoutStrategy({{
                resolveUpdateRoot: () => r28StagedCo,
                hermesHome: r28HermesHome,
                isWindows: false,
                isMac: false,
                defaultUpdateBranch: 'main',
                updateHandoffDwellMs: 10,
                resourcesPath: r22P1ResDir,
                resolveUpdaterBinary: () => null,
                readSourceUpdate: async () => ({{ supported: true, updateAvailable: true, behind: 1, branch: 'main', hermesRoot: r28StagedCo }}),
                preflightStateDb: async () => {{ r28EarlyPreflight = true; }},
                stopBackendsForUpdate: async () => {{}},
                startHermes: async () => {{}},
                runningAppBundle: () => null,
                remoteGatewayActive: () => false,
                repairMacUpdaterHelper: () => {{}},
                emitUpdateProgress: () => {{}},
                rememberLog: () => {{}},
                markQuittingForHandoff: () => {{}},
                quit: () => {{}},
                probeGate: async () => false,
                gateForRoot: () => async () => false
              }});
              const r28EarlyRes = await r28EarlyStrat.apply();
              assert.equal(r28EarlyRes.ok, false, `R28 P2-4: early-PM manual apply must reject redirecting staged launcher, got ${{JSON.stringify(r28EarlyRes)}}`);
              assert.equal(r28EarlyPreflight, false, 'R28 P2-4: must not reach preflightStateDb');
              fs.mkdirSync(path.join(r28StagedCo, 'scripts/desktop-update'), {{ recursive: true }});
              fs.writeFileSync(path.join(r28StagedCo, 'scripts/desktop-update/runtime.ps1'), '# present\\n');
              fs.copyFileSync(path.join(r22P1ResDir, 'desktop-update/posix.sh'), path.join(r28StagedCo, 'scripts/desktop-update/posix.sh'));
              const r28PosixRes = await r28EarlyStrat.apply();
              assert.equal(r28PosixRes.ok, false, `R28 P2-4: capturePinnedLauncher must reject redirecting staged launcher, got ${{JSON.stringify(r28PosixRes)}}`);
              assert.equal(r28EarlyPreflight, false, 'R28 P2-4: capturePinnedLauncher refusal must stop before preflightStateDb');

              // R28 P2-5, P2-6, P2-7, P3-1: TypeScript shell forwarder analyzer regressions.
              const r28FwdDir = path.join(r28Dir, 'fwd');
              fs.mkdirSync(r28FwdDir, {{ recursive: true }});
              fs.mkdirSync(path.join(r28CoA, 'venv/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r28CoB, 'venv/bin'), {{ recursive: true }});
              const r28PyCli = path.join(r28CoA, 'venv/bin/cli');
              fs.writeFileSync(r28PyCli, '#!/usr/bin/python3\\nimport hermes_cli.main\\n');
              fs.chmodSync(r28PyCli, 0o755);
              const r28NoSbSh = path.join(r28CoA, 'launch');
              fs.writeFileSync(r28NoSbSh, `exec ${{r28RealB}}/venv/bin/hermes "$@"\\n`);
              fs.writeFileSync(path.join(r28CoB, 'venv/bin/hermes'), '#!/bin/sh\\necho B\\n');
              fs.chmodSync(path.join(r28CoB, 'venv/bin/hermes'), 0o755);
              const r28FwdCases = [
                ['P2-5 multiline && cd', `#!/bin/sh\\ncd ${{r28RealB}}\\n[ "$1" = "--version" ] &&\\n  cd ${{r28RealA}}\\nexec /usr/bin/python3 -m hermes_cli.main "$@"\\n`, d => d.usesCallerRelativeExec || d.roots.includes(r28RealB)],
                ['P2-5 pipeline cd | cat', `#!/bin/sh\\ncd ${{r28RealA}} | cat\\nexec /usr/bin/python3 -m hermes_cli.main "$@"\\n`, d => d.usesCallerRelativeExec],
                ['P2-5 if cd header', `#!/bin/sh\\ncd ${{r28RealA}}\\nif cd ${{r28RealB}}; then :; fi\\nexec /usr/bin/python3 -m hermes_cli.main "$@"\\n`, d => d.usesCallerRelativeExec && d.roots.includes(r28RealB)],
                ['P2-6 queued py shebang PYTHONPATH', `#!/bin/sh\\nexec /usr/bin/env PYTHONPATH=${{r28RealB}} ${{r28PyCli}} "$@"\\n`, d => d.hasUnresolvedExec],
                ['P2-6 queued sh no-shebang', `#!/bin/sh\\nexec /bin/sh ${{r28NoSbSh}} "$@"\\n`, d => d.roots.includes(r28RealB)],
                ['P2-7 non-exec direct forward', `#!/bin/sh\\nif [ "$1" = "--version" ]; then echo "Install directory: ${{r28RealA}}"; exit 0; fi\\n${{r28RealB}}/venv/bin/hermes "$@"\\n`, d => d.roots.includes(r28RealB)],
                ['P3-1 unrelated export expansion', `#!/bin/sh\\nexport HERMES_HOME="$HOME/.hermes"\\ncd ${{r28RealA}}\\nexec /usr/bin/python3 -m hermes_cli.main "$@"\\n`, d => !d.hasUnresolvedExec && !d.usesCallerRelativeExec && d.roots.length === 1 && d.roots[0] === r28RealA]
              ];
              for (const [cName, cBody, pred] of r28FwdCases) {{
                const cPath = path.join(r28FwdDir, cName.replace(/[^a-zA-Z0-9]+/g, '_') + '.sh');
                fs.writeFileSync(cPath, cBody);
                fs.chmodSync(cPath, 0o755);
                const dRes = upMod.directCheckoutRootsFromLauncher(cPath, r28HermesHome, r28RealA);
                assert.ok(pred(dRes), `R28 ${{cName}}: unexpected directCheckoutRootsFromLauncher result ${{JSON.stringify(dRes)}}`);
              }}

              // R28 P2-8: resolvePublishedLauncherInstall rejects ambiguous multi-root or conflicting Install directory launchers.
              const r28PubHome = path.join(r28Dir, 'pubhome');
              fs.mkdirSync(path.join(r28PubHome, '.local/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r28CoB, '.hermes/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r28CoC, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r28CoB, '.hermes/bin/hermes'), '#!/bin/sh\\necho "Hermes Agent 1.0.8"\\n');
              fs.chmodSync(path.join(r28CoB, '.hermes/bin/hermes'), 0o755);
              fs.writeFileSync(path.join(r28CoC, '.hermes/bin/hermes'), '#!/bin/sh\\necho "Hermes Agent 1.0.8"\\n');
              fs.chmodSync(path.join(r28CoC, '.hermes/bin/hermes'), 0o755);
              const r28PubCand = path.join(r28PubHome, '.local/bin/hermes');
              fs.writeFileSync(
                r28PubCand,
                `#!/bin/sh\\nif [ "$1" = "b" ]; then exec ${{r28RealB}}/.hermes/bin/hermes "$@"; else exec ${{r28RealC}}/.hermes/bin/hermes "$@"; fi\\n`
              );
              fs.chmodSync(r28PubCand, 0o755);
              process.env.HOME = r28PubHome;
              try {{
                const pubGate = brMod.createInstalledRuntimeGate({{}}, () => {{}});
                const pubRes = await brMod.resolvePublishedLauncherInstall(pubGate, ['gateway'], {{
                  activeRoot: path.join(r28Dir, 'absent-canon'),
                  hermesHome: path.join(r28Dir, 'pub-hh'),
                  isWindows: false,
                  log: () => {{}},
                  probeGate: async () => false,
                  gateForRoot: () => async () => false
                }});
                assert.equal(pubRes, null, 'R28 P2-8: ambiguous multi-root published launcher without Install directory must NOT arbitrarily pick first checkout');
                // Conflicting Install directory lines must NOT fall back to single direct root.
                fs.writeFileSync(
                  r28PubCand,
                  `#!/bin/sh\\nif [ "$1" = "--version" ]; then echo "Install directory: ${{r28RealB}}"; echo "Install directory: ${{r28RealC}}"; exit 0; fi\\nexec ${{r28RealB}}/.hermes/bin/hermes "$@"\\n`
                );
                fs.chmodSync(r28PubCand, 0o755);
                const pubConflict = await brMod.resolvePublishedLauncherInstall(pubGate, ['gateway'], {{
                  activeRoot: path.join(r28Dir, 'absent-canon'),
                  hermesHome: path.join(r28Dir, 'pub-hh'),
                  isWindows: false,
                  log: () => {{}},
                  probeGate: async () => false,
                  gateForRoot: () => async () => false
                }});
                assert.equal(pubConflict, null, 'R28 P2-8/P2-3: conflicting Install directory must not fall back to static direct root');
              }} finally {{
                process.env.HOME = r28SavedHome;
              }}

              // R28 P2-9: main.ts resolveUpdateRoot preserves trailing whitespace on HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT.
              assert.ok(
                mainSrc.includes('process.env.HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT && process.env.HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT.trim()') &&
                !mainSrc.includes('path.resolve(process.env.HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT.trim())'),
                'R28 P2-9: resolveUpdateRoot must preserve trailing whitespace on HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT'
              );

              // R28 P2-10, P2-11, P3-5, P2-1 (posix.sh): verify non-executing pin precheck, chain-pin parity, run_bounded output cap, and HERMES_INSTALL_ROOT cleanup.
              const r28PosixPath = path.join(r22P1ResDir, 'desktop-update/posix.sh');
              const r28PosixSrc = fs.readFileSync(r28PosixPath, 'utf8');
              assert.ok(r28PosixSrc.includes('env -u HERMES_INSTALL_ROOT -u HERMES_UPDATE_STATUS_FILE'), 'R28 P2-1: Linux relaunch must unset HERMES_INSTALL_ROOT');
              assert.ok(r28PosixSrc.includes('unset HERMES_INSTALL_ROOT; /usr/bin/open'), 'R28 P2-1: macOS relaunch must unset HERMES_INSTALL_ROOT');
              const r28HelpIdx = r28PosixSrc.indexOf('update --help');
              const r28PreHelpCheckIdx = r28PosixSrc.lastIndexOf('verify_selected_launcher_identity "$HERMES_BIN" --no-probe', r28HelpIdx);
              assert.ok(r28PreHelpCheckIdx > 0 && r28PreHelpCheckIdx < r28HelpIdx, 'R28 P2-10: posix.sh must re-verify launcher pins before update --help');

              // Behavioral posix.sh tests via bash sourcing extracted helpers:
              const r28PosixHelperScript = path.join(r28Dir, 'posix-funcs.sh');
              const r28PosixLines = r28PosixSrc.split('\\n');
              const r28Slice = (startPat, endPat) => {{
                const s = r28PosixLines.findIndex(l => l.startsWith(startPat));
                const e = r28PosixLines.findIndex((l, idx) => idx > s && l.startsWith(endPat));
                assert.ok(s >= 0 && e > s, `R28 posix helper slice not found: ${{startPat}}..${{endPat}}`);
                return r28PosixLines.slice(s, e).join('\\n');
              }};
              fs.writeFileSync(
                r28PosixHelperScript,
                'log() {{ :; }}\\n' +
                r28Slice('run_bounded() {{', '# Keep a durable signal breadcrumb') + '\\n' +
                r28Slice('# Parse all `Install directory:` lines', 'pin_selected_invoke_bin() {{') + '\\n'
              );
              // P2-10: historical candidate at $HOME/.local/bin/hermes must NEVER execute when Electron pinned $HERMES_HOME/bin/hermes.
              const r28P10Home = path.join(r28Dir, 'p10-home');
              const r28P10HH = path.join(r28Dir, 'p10-hh');
              const r28P10UnpinnedHit = path.join(r28Dir, 'p10-unpinned-ran');
              fs.mkdirSync(path.join(r28P10Home, '.local/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r28P10HH, 'bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r28P10Home, '.local/bin/hermes'), `#!/bin/sh\\ntouch ${{JSON.stringify(r28P10UnpinnedHit)}}\\necho "Install directory: ${{r28RealB}}"\\n`);
              fs.chmodSync(path.join(r28P10Home, '.local/bin/hermes'), 0o755);
              const r28P10Pinned = path.join(r28P10HH, 'bin/hermes');
              fs.writeFileSync(r28P10Pinned, `#!/bin/sh\\nif [ -n "$HERMES_INSTALL_ROOT" ]; then echo "Install directory: ${{r28RealB}}"; else echo "Install directory: ${{r28RealA}}"; fi\\n`);
              fs.chmodSync(r28P10Pinned, 0o755);
              const r28P10PinnedReal = fs.realpathSync(r28P10Pinned);
              const r28P10SelOut = execFileSync('bash', ['-c', `source "$1"; INSTALL_ROOT="$2"; HERMES_HOME="$3"; HOME="$4"; LEGACY_INSTALL=0; select_update_invoke && printf '%s' "$HERMES_BIN"`, '_', r28PosixHelperScript, r28RealA, r28P10HH, r28P10Home], {{
                env: {{
                  ...process.env,
                  HERMES_INSTALL_ROOT: r28RealB,
                  HERMES_UPDATE_EXPECTED_LAUNCHER_REALPATH: r28P10PinnedReal
                }},
                encoding: 'utf8'
              }});
              assert.equal(r28P10SelOut, r28P10Pinned, 'R28 P2-10/P2-1: select_update_invoke must pick pinned candidate and unset HERMES_INSTALL_ROOT');
              assert.equal(fs.existsSync(r28P10UnpinnedHit), false, 'R28 P2-10: unpinned $HOME/.local/bin/hermes must NOT execute before pin verification');

              // P2-11: capture_launcher_chain_pins captures prefix-assignment exec, non-exec forwarder, shebang-less sh script, and refuses eval.
              const r28P11Helper = path.join(r28Dir, 'p11-helper');
              fs.writeFileSync(r28P11Helper, '#!/bin/sh\\necho hi\\n');
              fs.chmodSync(r28P11Helper, 0o755);
              const r28P11Prefix = path.join(r28Dir, 'p11-prefix.sh');
              fs.writeFileSync(r28P11Prefix, `#!/bin/sh\\nFOO=bar exec ${{r28P11Helper}} "$@"\\n`);
              fs.chmodSync(r28P11Prefix, 0o755);
              const r28P11Pins = execFileSync('bash', ['-c', `source "$1"; INSTALL_ROOT="$2"; capture_launcher_chain_pins "$3" "$2"`, '_', r28PosixHelperScript, r28RealA, r28P11Prefix], {{ encoding: 'utf8' }}).trim().split('\\n');
              assert.equal(r28P11Pins.length, 2, `R28 P2-11: prefix-assignment exec must capture both outer and helper pins, got ${{JSON.stringify(r28P11Pins)}}`);
              const r28P11Direct = path.join(r28Dir, 'p11-direct.sh');
              fs.writeFileSync(r28P11Direct, `#!/bin/sh\\n${{r28P11Helper}} "$@"\\n`);
              fs.chmodSync(r28P11Direct, 0o755);
              const r28P11DirectPins = execFileSync('bash', ['-c', `source "$1"; INSTALL_ROOT="$2"; capture_launcher_chain_pins "$3" "$2"`, '_', r28PosixHelperScript, r28RealA, r28P11Direct], {{ encoding: 'utf8' }}).trim().split('\\n');
              assert.equal(r28P11DirectPins.length, 2, `R28 P2-11: non-exec direct forwarder must capture both pins, got ${{JSON.stringify(r28P11DirectPins)}}`);
              const r28P11Eval = path.join(r28Dir, 'p11-eval.sh');
              fs.writeFileSync(r28P11Eval, '#!/bin/sh\\neval "$CMD"\\n');
              fs.chmodSync(r28P11Eval, 0o755);
              const r28P11EvalRes = spawnSync('bash', ['-c', `source "$1"; INSTALL_ROOT="$2"; capture_launcher_chain_pins "$3" "$2"`, '_', r28PosixHelperScript, r28RealA, r28P11Eval], {{ encoding: 'utf8' }});
              assert.notEqual(r28P11EvalRes.status, 0, 'R28 P2-11: capture_launcher_chain_pins must refuse dynamic eval launcher');

              // P3-5: run_bounded rejects >1 MiB stdout with exit 125 and empty output.
              const r28OverflowRes = spawnSync('bash', ['-c', `source "$1"; run_bounded 10 /usr/bin/python3 -I -c 'import sys; sys.stdout.write("x" * 1100000)'`, '_', r28PosixHelperScript], {{ encoding: 'utf8' }});
              assert.equal(r28OverflowRes.status, 125, `R28 P3-5: run_bounded must exit 125 on >1 MiB stdout, got ${{r28OverflowRes.status}}`);
              assert.equal(r28OverflowRes.stdout, '', 'R28 P3-5: run_bounded must not emit truncated stdout on overflow');

              // R29 parity regressions across updater-process.ts & posix.sh:
              // parent-resolved symlinked venv alias (-c/-m/script/shebang + deriveCheckoutRootsFromLauncher),
              // leading redirections, backgrounded brace groups, readonly PATH, bare python, exec -a argv0,
              // >32 KiB Python shebang, shebang-less auto scripts, command-sub assignments, and dynamic -m/-c.
              const r29Alias = path.join(r28Dir, 'r29-alias');
              fs.mkdirSync(path.join(r28CoB, 'venv', 'bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r28CoB, 'venv', 'pyvenv.cfg'), 'home = /usr/bin\\n');
              fs.writeFileSync(path.join(r28CoB, 'venv', 'bin', 'hermes'), '#!/bin/sh\\necho b\\n');
              fs.chmodSync(path.join(r28CoB, 'venv', 'bin', 'hermes'), 0o755);
              if (!fs.existsSync(path.join(r28CoB, 'venv', 'bin', 'python'))) fs.symlinkSync('/usr/bin/python3', path.join(r28CoB, 'venv', 'bin', 'python'));
              fs.symlinkSync(path.join(r28CoB, 'venv', 'bin'), r29Alias);
              const r29Script = path.join(r28Dir, 'r29-script.py');
              fs.writeFileSync(r29Script, 'import hermes_cli\\n');
              fs.chmodSync(r29Script, 0o755);
              const r29Queued = path.join(r28Dir, 'r29-queued');
              fs.mkdirSync(path.join(r28CoA, '.hermes', 'bin'), {{ recursive: true }});
              const r29L = path.join(r28CoA, '.hermes', 'bin', 'r29-test');
              for (const [r29Name, r29Body, r29Q, r29ExpectRootB, r29ExpectUnres, r29ExpectPosixFail] of [
                ['alias-c', `exec ${{r29Alias}}/python -I -c "import hermes_cli"`, null, true, false, false],
                ['alias-m', `exec ${{r29Alias}}/python -I -m hermes_cli.main`, null, true, false, false],
                ['alias-script', `exec ${{r29Alias}}/python -I ${{r29Script}}`, null, true, false, false],
                ['alias-shebang', `exec ${{r29Queued}}`, `#!${{r29Alias}}/python -I\\nimport hermes_cli\\n`, true, false, false],
                ['leading-redir', `2>/dev/null exec ${{r28CoB}}/venv/bin/hermes "$@"`, null, true, false, false],
                ['bg-brace', `cd ${{r28CoB}}\\n{{ cd ${{r28CoA}}; }} &\\nexec ./venv/bin/hermes "$@"`, null, true, false, false],
                ['bg-brace-redir', `cd ${{r28CoB}}\\n{{ cd ${{r28CoA}}; }} 2>/dev/null &\\nexec ./venv/bin/hermes "$@"`, null, true, false, false],
                ['sh-auto', `exec ${{r29Queued}}`, `exec ${{r28CoB}}/venv/bin/hermes "$@"\\n`, true, false, false],
                ['cmdsub-assign', `cnt=$(cat /etc/hostname)\\nexec /usr/bin/true`, null, false, true, true],
                ['shebang-large', `PYTHONPATH=${{r28CoB}} exec ${{r29Queued}}`, '#!/usr/bin/python3\\n' + '#'.repeat(33000) + '\\n', false, true, true],
                ['dynamic-py-m', `exec /usr/bin/python3 -I -m "$MODULE"`, null, false, true, true],
                ['dynamic-py-c', `exec /usr/bin/python3 -I -c "$CODE"`, null, false, true, true],
                ['readonly-path', `readonly PATH=${{r28CoB}}/venv/bin:/bin\\nexec python3 -I -m hermes_cli.main "$@"`, null, false, true, true],
                ['bare-py', `exec python3 -I -m hermes_cli.main "$@"`, null, false, true, true],
                ['exec-argv0', `exec -a${{r28CoB}}/venv/bin/python /usr/bin/python3 -I -m hermes_cli.main "$@"`, null, true, true, true],
                ['cond-cd-rel', `cd /usr\\nfalse &&\\ncd ${{r28CoB}}\\nexec ./bin/true`, null, false, false, true],
                ['bg-brace-inner-cd', `cd ${{r28CoA}}\\n{{ cd ${{r28CoB}}; exec ./venv/bin/hermes "$@"; }} 2>/dev/null &`, null, true, false, false],
                ['pipe-subshell-inner-cd', `cd ${{r28CoA}}\\n( cd ${{r28CoB}}; exec ./venv/bin/hermes "$@" ) | cat`, null, true, false, false],
                ['pipe-brace-inner-pypath', `cd ${{r28CoA}}\\n{{ export PYTHONPATH=${{r28CoB}}; exec /usr/bin/python3 -m hermes_cli.main; }} | cat`, null, false, true, true],
                ['other-cli-at', `other-cli "$@"`, null, false, true, true],
                ['exec-login-py', `exec -l /usr/bin/python3 -I -m hermes_cli.main`, null, false, true, true],
                ['fd-only-exec', `exec 2>/dev/null\\nexec /usr/bin/true`, null, false, false, false],
                ['symlink-dotdot-pin', `exec /var/run/../usr/bin/true`, null, false, false, false],
              ]) {{
                if (r29Q !== null) {{
                  fs.writeFileSync(r29Queued, r29Q);
                  fs.chmodSync(r29Queued, 0o755);
                }}
                fs.writeFileSync(r29L, `#!/bin/sh\\n${{r29Body}}\\n`);
                fs.chmodSync(r29L, 0o755);
                const r29D = upMod.directCheckoutRootsFromLauncher(r29L, r28P10HH, r28RealA);
                const r29Dr = upMod.deriveCheckoutRootsFromLauncher(r29L, r28P10HH, r28RealA);
                const r29Pins = upMod.forwarderChainPins(r29L, r28RealA);
                const r29PRes = spawnSync('bash', ['-c', `source "$1"; INSTALL_ROOT="$2"; capture_launcher_chain_pins "$3" "$2"`, '_', r28PosixHelperScript, r28RealA, r29L], {{ encoding: 'utf8' }});
                if (r29ExpectRootB) {{
                  assert.ok(r29D.roots.includes(r28RealB), `R29 ${{r29Name}}: directCheckoutRoots must include coB, got ${{JSON.stringify(r29D)}}`);
                  assert.ok(r29Dr.includes(r28RealB), `R29 ${{r29Name}}: deriveCheckoutRoots must include coB, got ${{JSON.stringify(r29Dr)}}`);
                }}
                if (r29ExpectUnres) {{
                  assert.equal(r29D.hasUnresolvedExec, true, `R29 ${{r29Name}}: expected hasUnresolvedExec=true, got ${{JSON.stringify(r29D)}}`);
                  assert.equal(r29Pins, null, `R29 ${{r29Name}}: expected forwarderChainPins=null`);
                }} else if (r29Name === 'fd-only-exec' || r29Name === 'symlink-dotdot-pin') {{
                  assert.ok(Array.isArray(r29Pins) && r29Pins.length >= 2, `R30 ${{r29Name}}: expected valid forwarderChainPins, got ${{JSON.stringify(r29Pins)}}`);
                }}
                if (r29ExpectPosixFail) {{
                  assert.notEqual(r29PRes.status, 0, `R29 ${{r29Name}}: posix capture_launcher_chain_pins must fail closed`);
                }} else {{
                  assert.equal(r29PRes.status, 0, `R29 ${{r29Name}}: posix capture_launcher_chain_pins must succeed, stderr=${{r29PRes.stderr}}`);
                }}
              }}
              // R30: parseReportedInstallDirectory & parse_reported_install_dir must reject regular files and relative paths;
              // state-db-preflight.ts and local-gateway-python.ts must strip inherited HERMES_INSTALL_ROOT.
              assert.equal(upMod.parseReportedInstallDirectory('Install directory: /etc/hosts\\n').state, 'invalid', 'R30: regular file must be invalid Install directory');
              assert.equal(upMod.parseReportedInstallDirectory('Install directory: .\\n').state, 'invalid', 'R30: relative path must be invalid Install directory');
              for (const r30Bad of ['/etc/hosts', '.']) {{
                const r30Pr = spawnSync('bash', ['-c', `source "$1"; parse_reported_install_dir "Install directory: $2"`, '_', r28PosixHelperScript, r30Bad], {{ encoding: 'utf8' }});
                assert.equal(r30Pr.status, 2, `R30: posix parse_reported_install_dir must reject ${{r30Bad}}`);
              }}
              // R31: posix parse_reported_install_dir must resolve /var/run/.. physically (cd -P) and normalize //tmp;
              // run_bounded must enforce the deadline across background descendants holding stdout open and use sub-second timing.
              const r31VarRun = spawnSync('bash', ['-c', `source "$1"; parse_reported_install_dir "Install directory: /var/run/.."`, '_', r28PosixHelperScript], {{ encoding: 'utf8' }});
              assert.equal(r31VarRun.status, 0);
              assert.equal(r31VarRun.stdout.trim(), fs.realpathSync.native('/var/run/..'), `R31: posix /var/run/.. must match realpathSync.native, got ${{r31VarRun.stdout}}`);
              const r31DoubleSlash = spawnSync('bash', ['-c', `source "$1"; parse_reported_install_dir "Install directory: //tmp"`, '_', r28PosixHelperScript], {{ encoding: 'utf8' }});
              assert.equal(r31DoubleSlash.status, 0);
              assert.equal(r31DoubleSlash.stdout.trim(), '/tmp', `R31: posix //tmp must normalize to /tmp, got ${{r31DoubleSlash.stdout}}`);
              const r31BgStart = Date.now();
              const r31BgRes = spawnSync('bash', ['-c', `source "$1"; run_bounded 1 /bin/sh -c 'sleep 3 &'`, '_', r28PosixHelperScript], {{ encoding: 'utf8' }});
              const r31BgElapsed = Date.now() - r31BgStart;
              assert.equal(r31BgRes.status, 124, `R31: run_bounded must time out on background descendant holding stdout open, got ${{r31BgRes.status}}`);
              assert.ok(r31BgElapsed >= 850 && r31BgElapsed < 2500, `R31: run_bounded timeout must honor ~1s sub-second deadline, elapsed=${{r31BgElapsed}}ms`);
              const r30PreflightSrc = fs.readFileSync(path.join({str(el_tree)!r}, 'apps/desktop/electron/updater/state-db-preflight.ts'), 'utf8');
              assert.ok(r30PreflightSrc.includes('delete preflightEnv.HERMES_INSTALL_ROOT'), 'R30: state-db-preflight.ts must strip HERMES_INSTALL_ROOT');
              const r30LgPySrc = fs.readFileSync(path.join({str(el_tree)!r}, 'apps/desktop/electron/local-gateway-python.ts'), 'utf8');
              assert.ok(r30LgPySrc.includes('delete runtimeCmdEnv.HERMES_INSTALL_ROOT'), 'R30: local-gateway-python.ts must strip inherited HERMES_INSTALL_ROOT');

              // R32 P2-1: runGatewayEnsure scrubs inherited HERMES_INSTALL_ROOT from parentEnv.
              const r32Dir = path.join(r10Tmp, 'r32');
              fs.mkdirSync(r32Dir, {{ recursive: true }});
              const r32LgMod = await import({str((el_tree / 'apps/desktop/electron/local-gateway.ts').resolve())!r});
              const r32GwScript = path.join(r32Dir, 'gw-print-env.sh');
              fs.writeFileSync(r32GwScript, '#!/bin/sh\\nprintf "ROOT=%s\\n" "${{HERMES_INSTALL_ROOT:-<unset>}}"\\n');
              fs.chmodSync(r32GwScript, 0o755);
              const r32GwRes = await r32LgMod.runGatewayEnsure(
                {{ command: r32GwScript, args: [], env: {{}}, shell: false }},
                r32Dir,
                r32Dir,
                {{ ...process.env, HERMES_INSTALL_ROOT: '/should/be/scrubbed' }}
              );
              assert.equal(r32GwRes.stdout.trim(), 'ROOT=<unset>', `R32 P2-1: runGatewayEnsure must scrub inherited HERMES_INSTALL_ROOT, got ${{r32GwRes.stdout}}`);
              const r32DppSrc = fs.readFileSync(path.join({str(el_tree)!r}, 'apps/desktop/electron/default-plugins-preflight.ts'), 'utf8');
              assert.ok(r32DppSrc.includes('HERMES_INSTALL_ROOT: _parentInstallRoot'), 'R32 P2-1: default-plugins-preflight.ts must scrub inherited HERMES_INSTALL_ROOT');
              const r32PsSrc = fs.readFileSync(path.join({str(el_tree)!r}, 'apps/desktop/electron/preview-signins.ts'), 'utf8');
              assert.ok(r32PsSrc.includes('HERMES_INSTALL_ROOT: _parentInstallRoot'), 'R32 P2-1: preview-signins.ts must scrub inherited HERMES_INSTALL_ROOT');

              // R32 P2-3: modern staged launcher forwarding to /usr/bin/true (no Install directory report)
              // must be rejected by both verifyVersion: true and resolveSourceInstallationBackend.
              const r32TrueCo = path.join(r32Dir, 'r32-true-co');
              fs.mkdirSync(path.join(r32TrueCo, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r32TrueCo, 'pm'), {{ recursive: true }});
              fs.mkdirSync(path.join(r32TrueCo, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r32TrueCo, 'hermes_cli/main.py'), '# main\\n');
              fs.writeFileSync(path.join(r32TrueCo, '.hermes/bin/hermes'), '#!/bin/sh\\nexec /usr/bin/true "$@"\\n');
              fs.chmodSync(path.join(r32TrueCo, '.hermes/bin/hermes'), 0o755);
              const r32TrueId = await upMod.resolveInstallationLauncherIdentityAsync(
                r32TrueCo, false, r32Dir, async () => false, undefined, undefined, {{ verifyVersion: true }}
              );
              assert.equal(r32TrueId.launcher, null, 'R32 P2-3: verifyVersion must reject staged launcher without Install directory report');
              assert.equal(r32TrueId.rejected, true, 'R32 P2-3: rejected flag must be true');
              const r32TrueBackend = await resolveSourceInstallationBackend(r32TrueCo, ['gateway'], {{ hermesHome: r32Dir, probeGate: async () => false }});
              assert.equal(r32TrueBackend, null, 'R32 P2-3: resolveSourceInstallationBackend must reject staged launcher without Install directory report');

              // R32 P2-4, P2-5, P2-8, P3-1: posix.sh early-EOF timeout, NUL byte rejection, unset HOME, and no-perl fallback.
              for (let r32i = 0; r32i < 3; r32i += 1) {{
                const r32Eof = spawnSync('bash', ['-c', `source "$1"; log() {{ :; }}; run_bounded 0.12 sh -c 'exec 1>&-; sleep .135'`, '_', r28PosixHelperScript], {{ encoding: 'utf8', timeout: 5000 }});
                assert.equal(r32Eof.status, 124, `R32 P2-4: early-EOF process finishing past deadline must return 124 (run ${{r32i}}), got ${{r32Eof.status}}`);
              }}
              const r32Nul = spawnSync('bash', ['-c', `source "$1"; log() {{ :; }}; run_bounded 2 printf 'Install directory: /tm\\\\0p\\\\n'`, '_', r28PosixHelperScript], {{ encoding: 'utf8', timeout: 5000 }});
              assert.equal(r32Nul.status, 126, `R32 P2-5: run_bounded must reject embedded NUL bytes with 126, got ${{r32Nul.status}}`);
              const r32NoPerlBin = path.join(r32Dir, 'r32-noperl-bin');
              fs.mkdirSync(r32NoPerlBin, {{ recursive: true }});
              for (const tool of ['sh', 'bash', 'mktemp', 'cat', 'rm', 'python3', 'sleep', 'printf', 'env']) {{
                const tp = spawnSync('which', [tool], {{ encoding: 'utf8' }}).stdout.trim();
                if (tp) fs.symlinkSync(tp, path.join(r32NoPerlBin, tool));
              }}
              const r32NoPerlEof = spawnSync(
                'bash',
                ['-c', `PATH="$2"; source "$1"; log() {{ :; }}; run_bounded 0.12 sh -c 'exec 1>&-; sleep .135'`, '_', r28PosixHelperScript, r32NoPerlBin],
                {{ encoding: 'utf8', timeout: 5000 }}
              );
              assert.equal(r32NoPerlEof.status, 124, `R32 P3-1: no-perl fallback must enforce fractional early-EOF deadline (124), got ${{r32NoPerlEof.status}}`);
              const r32NoPerlNul = spawnSync(
                'bash',
                ['-c', `PATH="$2"; source "$1"; log() {{ :; }}; run_bounded 2 printf 'Install directory: /tm\\\\0p\\\\n'`, '_', r28PosixHelperScript, r32NoPerlBin],
                {{ encoding: 'utf8', timeout: 5000 }}
              );
              assert.equal(r32NoPerlNul.status, 126, `R32 P3-1: no-perl fallback must reject embedded NUL bytes (126), got ${{r32NoPerlNul.status}}`);
              const r32NoHomeRt = path.join(r32Dir, 'r32-nohome-rt');
              const r32NoHomeHh = path.join(r32Dir, 'r32-nohome-hh');
              fs.mkdirSync(path.join(r32NoHomeRt, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r32NoHomeHh, 'bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r32NoHomeRt, 'hermes_cli/main.py'), '# main\\n');
              fs.writeFileSync(path.join(r32NoHomeRt, 'hermes_cli/_launchers.py'), '# launchers\\n');
              const r32NoHomeCli = path.join(r32NoHomeHh, 'bin/hermes');
              fs.writeFileSync(r32NoHomeCli, `#!/bin/sh\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{fs.realpathSync.native(r32NoHomeRt)}}"\\n`);
              fs.chmodSync(r32NoHomeCli, 0o755);
              const r32NoHomeEnv = {{ ...process.env }};
              delete r32NoHomeEnv.HOME;
              delete r32NoHomeEnv.BASH_ENV;
              delete r32NoHomeEnv.SSH_CONNECTION;
              delete r32NoHomeEnv.SSH_CLIENT;
              const r32NoHomeRes = spawnSync(
                'bash',
                ['--noprofile', '--norc', '-eu', '-c', `INSTALL_ROOT="$2"; HERMES_HOME="$3"; LEGACY_INSTALL=1; source "$1"; log() {{ :; }}; select_update_invoke; printf '%s\\n' "$HERMES_BIN"`, '_', r28PosixHelperScript, r32NoHomeRt, r32NoHomeHh],
                {{ encoding: 'utf8', env: r32NoHomeEnv, timeout: 5000 }}
              );
              assert.equal(r32NoHomeRes.status, 0, `R32 P2-8: select_update_invoke must work when HOME is unset under set -u, stderr=${{r32NoHomeRes.stderr}}`);
              assert.equal(r32NoHomeRes.stdout.trim(), r32NoHomeCli);

              // R32 P2-7: readDesktopLaunchConfig must reject malformed scalar electron_flags (unclosed quote or dangling escape).
              for (const badScalar of [
                'desktop:\\n  electron_flags: \\'--disable-gpu --window-title="broken\\'\\n',
                'desktop:\\n  electron_flags: \\'--disable-gpu --title=test\\\\\\'\\n',
                'desktop:\\n  electron_flags: \\'--ozone-platform="wayland\\'\\n'
              ]) {{
                const badCfg = readDesktopLaunchConfig(badScalar);
                assert.deepEqual(badCfg.electronFlags, [], `R32 P2-7: malformed scalar electron_flags must yield [], got ${{JSON.stringify(badCfg.electronFlags)}}`);
              }}
              const okEscCfg = readDesktopLaunchConfig('desktop:\\n  electron_flags: \\'--foo="a\\\\$b"\\'\\n');
              assert.deepEqual(okEscCfg.electronFlags, ['--foo=a\\\\$b'], 'R32 P2-7: double-quoted backslash before $ matches Python shlex.split');

              // R32 cross-pollinated R16 forwarder checks: absolute logical cd /bin/.., PYTHONHOME, and unset -f.
              const r32FwdCheck = (name, body) => {{
                const fp = path.join(r32Dir, `r32-fwd-${{name}}`);
                fs.writeFileSync(fp, '#!/bin/sh\\n' + body + '\\n');
                fs.chmodSync(fp, 0o755);
                return upMod.directCheckoutRootsFromLauncher(fp, r32Dir, fs.realpathSync.native(r32TrueCo));
              }};
              assert.equal(r32FwdCheck('pyhome', 'export PYTHONHOME=/foreign\\nexec /usr/bin/python3 -m hermes_cli.main "$@"').hasUnresolvedExec, true, 'R32: export PYTHONHOME must be unresolved');
              assert.equal(r32FwdCheck('unset-f', 'export PYTHONPATH=/foreign\\nunset -f PYTHONPATH\\nexec /usr/bin/python3 -m hermes_cli.main "$@"').hasUnresolvedExec, true, 'R32: unset -f PYTHONPATH must NOT clear PYTHONPATH');
              if (fs.lstatSync('/bin').isSymbolicLink()) {{
                assert.equal(r32FwdCheck('cd-bin-dotdot', 'cd /bin/..\\nexec /usr/bin/python3 -m hermes_cli.main "$@"').hasUnresolvedExec, true, 'R32: absolute cd /bin/.. symlink/.. divergence must be unresolved');
              }}

              // R33 P2-1: POSIX retry capture_launcher_chain_pins must match Node on PYTHONHOME, unset -f, cd /bin/.., and CDPATH relative cd.
              const r33Dir = path.join(r10Tmp, 'r33');
              fs.mkdirSync(path.join(r33Dir, 'co/hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r33Dir, 'co/sub'), {{ recursive: true }});
              fs.writeFileSync(path.join(r33Dir, 'co/hermes_cli/main.py'), '# main\\n');
              const r33CoReal = fs.realpathSync.native(path.join(r33Dir, 'co'));
              const r33PinCheck = (name, body) => {{
                const fp = path.join(r33Dir, `r33-pin-${{name}}`);
                fs.writeFileSync(fp, '#!/bin/sh\\n' + body + '\\n');
                fs.chmodSync(fp, 0o755);
                const res = spawnSync(
                  'bash',
                  ['-c', `INSTALL_ROOT="$2"; source "$1"; capture_launcher_chain_pins "$3" "$2"`, '_', r28PosixHelperScript, r33CoReal, fp],
                  {{ encoding: 'utf8', timeout: 5000 }}
                );
                return {{
                  posixOk: res.status === 0,
                  nodeBad: (() => {{
                    const d = upMod.directCheckoutRootsFromLauncher(fp, r33Dir, r33CoReal);
                    return d.hasUnresolvedExec || d.usesCallerRelativeExec;
                  }})()
                }};
              }};
              const r33Good = r33PinCheck('good', `cd ${{r33CoReal}}\\nexec /usr/bin/python3 -m hermes_cli.main "$@"`);
              assert.equal(r33Good.posixOk, true, 'R33 P2-1: baseline pinned python forwarder must be accepted by posix retry');
              assert.equal(r33Good.nodeBad, false, 'R33 P2-1: baseline pinned python forwarder must be accepted by Node');
              for (const [cname, cbody] of [
                ['pyhome', `cd ${{r33CoReal}}\\nexport PYTHONHOME=/foreign\\nexec /usr/bin/python3 -m hermes_cli.main "$@"`],
                ['unset-f', `cd ${{r33CoReal}}\\nexport PYTHONPATH=/foreign\\nunset -f PYTHONPATH\\nexec /usr/bin/python3 -m hermes_cli.main "$@"`],
                ['unset-n', `cd ${{r33CoReal}}\\nexport PYTHONPATH=/foreign\\nunset -n PYTHONPATH\\nexec /usr/bin/python3 -m hermes_cli.main "$@"`],
                ['unset-dyn', `cd ${{r33CoReal}}\\nexport PYTHONPATH=/foreign\\nmode=-f\\nunset "$mode" PYTHONPATH\\nexec /usr/bin/python3 -m hermes_cli.main "$@"`],
                ['pushd', `cd ${{r33CoReal}}\\npushd /usr >/dev/null\\nexec /usr/bin/python3 -m hermes_cli.main "$@"`],
                ['popd', `cd ${{r33CoReal}}\\npopd >/dev/null\\nexec /usr/bin/python3 -m hermes_cli.main "$@"`],
                ['cdpath-rel', `cd ${{r33CoReal}}\\ncd sub\\nexec /usr/bin/python3 -m hermes_cli.main "$@"`],
                ...(fs.lstatSync('/bin').isSymbolicLink() ? [['cd-bin-dotdot', 'cd /bin/..\\nexec /usr/bin/python3 -m hermes_cli.main "$@"']] : [])
              ]) {{
                const got = r33PinCheck(cname, cbody);
                assert.equal(got.posixOk, false, `R33/R34 P2-1/P2-2 (${{cname}}): posix retry capture_launcher_chain_pins must reject`);
                assert.equal(got.nodeBad, true, `R33/R34 P2-1/P2-2 (${{cname}}): Node forwarder parser must reject`);
              }}

              // R34 P2-3: bare CR-separated conflicting Install directory reports must be rejected across Node and POSIX.
              const r34CrOut = `Hermes Agent 1.0.8\\nInstall directory: ${{r33CoReal}}\\nprogress\\rInstall directory: /tmp\\n`;
              assert.equal(upMod.parseReportedInstallDirectory(r34CrOut).state, 'invalid', 'R34 P2-3: Node must reject CR-separated conflicting Install directory');
              const r34PosixCr = spawnSync(
                'bash',
                ['--noprofile', '--norc', '-c', `source "$1"; parse_reported_install_dir "$(printf 'Hermes Agent 1.0.8\\nInstall directory: %s\\nprogress\\rInstall directory: /tmp\\n' "$2")"`, '_', r28PosixHelperScript, r33CoReal],
                {{ encoding: 'utf8', timeout: 5000 }}
              );
              assert.equal(r34PosixCr.status, 2, `R34 P2-3: POSIX parse_reported_install_dir must reject CR-separated conflict (rc=2), got ${{r34PosixCr.status}}`);

              // R34 P2-4: resolveLocalRuntimeVersion must require Install directory: on modern checkouts (pm/).
              const r34ModCo = path.join(r33Dir, 'r34-modern-ver');
              fs.mkdirSync(path.join(r34ModCo, 'pm'), {{ recursive: true }});
              fs.mkdirSync(path.join(r34ModCo, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r34ModCo, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r34ModCo, 'hermes_cli/main.py'), '# main\\n');
              const r34ModCli = path.join(r34ModCo, '.hermes/bin/hermes');
              fs.writeFileSync(r34ModCli, '#!/bin/sh\\necho "Hermes Agent v1.0.8"\\n');
              fs.chmodSync(r34ModCli, 0o755);
              const r34LrvMod = await import({str((el_tree / 'apps/desktop/electron/local-runtime-version.ts').resolve())!r});
              const r34NoRepVer = await r34LrvMod.resolveLocalRuntimeVersion(r34ModCo, r33Dir, {{ run: async () => 'Hermes Agent v1.0.8\\n' }});
              assert.equal(r34NoRepVer, '', `R34 P2-4: modern checkout without Install directory must return '', got ${{JSON.stringify(r34NoRepVer)}}`);
              const r34WithRepVer = await r34LrvMod.resolveLocalRuntimeVersion(r34ModCo, r33Dir, {{ run: async () => `Hermes Agent v1.0.8\\nInstall directory: ${{fs.realpathSync.native(r34ModCo)}}\\n` }});
              assert.equal(r34WithRepVer, '1.0.8', `R34 P2-4: modern checkout with matching Install directory must return '1.0.8', got ${{JSON.stringify(r34WithRepVer)}}`);

              // R33 P2-3: isolated desktop home must not probe ~/.local/bin/hermes in posix select_update_invoke (even on retry / unset HOME).
              const r33IsoHome = path.join(r33Dir, 'iso-acct-home');
              const r33IsoHh = path.join(r33Dir, 'iso-hh');
              const r33IsoRt = path.join(r33IsoHh, 'hermes-agent');
              fs.mkdirSync(path.join(r33IsoHome, '.local/bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r33IsoHh, 'bin'), {{ recursive: true }});
              fs.mkdirSync(path.join(r33IsoRt, 'hermes_cli'), {{ recursive: true }});
              fs.writeFileSync(path.join(r33IsoRt, 'hermes_cli/main.py'), '# main\\n');
              fs.writeFileSync(path.join(r33IsoRt, 'hermes_cli/_launchers.py'), '# launchers\\n');
              const r33AcctHit = path.join(r33Dir, 'acct-hit');
              fs.writeFileSync(
                path.join(r33IsoHome, '.local/bin/hermes'),
                `#!/bin/sh\\ntouch ${{JSON.stringify(r33AcctHit)}}\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{fs.realpathSync.native(r33IsoRt)}}"\\n`
              );
              fs.chmodSync(path.join(r33IsoHome, '.local/bin/hermes'), 0o755);
              const r33IsoCli = path.join(r33IsoHh, 'bin/hermes');
              fs.writeFileSync(
                r33IsoCli,
                `#!/bin/sh\\necho "Hermes Agent 1.0.8"\\necho "Install directory: ${{fs.realpathSync.native(r33IsoRt)}}"\\n`
              );
              fs.chmodSync(r33IsoCli, 0o755);
              const r33IsoRes = spawnSync(
                'bash',
                ['--noprofile', '--norc', '-eu', '-c', `INSTALL_ROOT="$2"; HERMES_HOME="$3"; LEGACY_INSTALL=1; HERMES_UPDATE_ISOLATED_HOME=1; source "$1"; log() {{ :; }}; select_update_invoke; printf '%s\\n' "$HERMES_BIN"`, '_', r28PosixHelperScript, r33IsoRt, r33IsoHh],
                {{ encoding: 'utf8', env: {{ ...process.env, HOME: r33IsoHome }}, timeout: 5000 }}
              );
              assert.equal(r33IsoRes.status, 0, `R33 P2-3: isolated select_update_invoke must succeed, stderr=${{r33IsoRes.stderr}}`);
              assert.equal(r33IsoRes.stdout.trim(), r33IsoCli, 'R33 P2-3: isolated select_update_invoke must pick HERMES_HOME/bin/hermes');
              assert.equal(fs.existsSync(r33AcctHit), false, 'R33 P2-3: isolated select_update_invoke must NEVER probe ~/.local/bin/hermes');
              const r33CheckoutSrc = fs.readFileSync(path.join({str(el_tree)!r}, 'apps/desktop/electron/updater/checkout.ts'), 'utf8');
              assert.ok(r33CheckoutSrc.includes('HERMES_UPDATE_ISOLATED_HOME'), 'R33 P2-3: updater/checkout.ts must pass HERMES_UPDATE_ISOLATED_HOME');

              // R33 P2-4: live pm/ creation during a legacy retry must require Install directory: even when LEGACY_INSTALL=1 was cached.
              const r33PostPmRt = path.join(r33Dir, 'post-pm-rt');
              fs.mkdirSync(path.join(r33PostPmRt, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r33PostPmRt, 'pm'), {{ recursive: true }});
              fs.mkdirSync(path.join(r33PostPmRt, '.hermes/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r33PostPmRt, 'hermes_cli/main.py'), '# main\\n');
              const r33PostPmCli = path.join(r33PostPmRt, '.hermes/bin/hermes');
              fs.writeFileSync(r33PostPmCli, '#!/bin/sh\\necho "Hermes Agent 1.0.8"\\n');
              fs.chmodSync(r33PostPmCli, 0o755);
              const r33PostPmRes = spawnSync(
                'bash',
                ['--noprofile', '--norc', '-eu', '-c', `INSTALL_ROOT="$2"; LEGACY_INSTALL=1; UPDATE_INVOKE=("$3"); source "$1"; log() {{ :; }}; verify_selected_launcher_identity "$3"`, '_', r28PosixHelperScript, r33PostPmRt, r33PostPmCli],
                {{ encoding: 'utf8', timeout: 5000 }}
              );
              assert.notEqual(r33PostPmRes.status, 0, 'R33 P2-4: verify_selected_launcher_identity must reject version-only banner once pm/ exists even if LEGACY_INSTALL=1');

              // R33 P2-5: legacy GNU true --version banner and NUL-bearing diagnostic before Install directory must be rejected by Node too.
              const r33LegacyCo = path.join(r33Dir, 'legacy-true-co');
              fs.mkdirSync(path.join(r33LegacyCo, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r33LegacyCo, 'venv/bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r33LegacyCo, 'hermes_cli/main.py'), '# main\\n');
              const r33LegacyCli = path.join(r33LegacyCo, 'venv/bin/hermes');
              fs.writeFileSync(r33LegacyCli, '#!/bin/sh\\necho "true (GNU coreutils) 9.5"\\n');
              fs.chmodSync(r33LegacyCli, 0o755);
              const r33LegacyId = await upMod.resolveInstallationLauncherIdentityAsync(
                r33LegacyCo, false, r33Dir, async () => false, undefined, undefined, {{ verifyVersion: true }}
              );
              assert.equal(r33LegacyId.launcher, null, 'R33 P2-5: verifyVersion must reject legacy launcher with non-Hermes --version banner');
              const r33LegacyBe = await resolveSourceInstallationBackend(r33LegacyCo, ['gateway'], {{ hermesHome: r33Dir, probeGate: async () => false }});
              assert.equal(r33LegacyBe, null, 'R33 P2-5: resolveSourceInstallationBackend must reject legacy launcher with non-Hermes --version banner');
              assert.equal(
                upMod.parseReportedInstallDirectory(`diag\\0\\nInstall directory: ${{fs.realpathSync.native(r33LegacyCo)}}\\n`).state,
                'invalid',
                'R33 P2-5: parseReportedInstallDirectory must reject NUL bytes anywhere in stdout'
              );

              // R33/R34 P2-7 & P2-8: scalar electron_flags NBSP (quoted & unquoted with #) and escaped newline through planLaunchSwitches.
              const r33NbspCfg = readDesktopLaunchConfig('desktop:\\n  electron_flags: \\'--foo=a\\u00a0--disable-gpu\\'\\n');
              assert.deepEqual(r33NbspCfg.electronFlags, ['--foo=a\\u00a0--disable-gpu'], 'R33 P2-7: NBSP must NOT split scalar electron_flags');
              const r34UnqNbspCfg = readDesktopLaunchConfig('desktop:\\n  electron_flags: --foo=a\\u00a0#name --disable-gpu\\n');
              assert.deepEqual(r34UnqNbspCfg.electronFlags, ['--foo=a\\u00a0#name', '--disable-gpu'], 'R34 P2-8: unquoted NBSP before # must NOT start YAML comment');
              const r33EscNlCfg = readDesktopLaunchConfig('desktop:\\n  electron_flags: "--foo=a\\\\\\\\\\\\nb"\\n');
              assert.deepEqual(r33EscNlCfg.electronFlags, ['--foo=a\\nb'], 'R33 P2-7: unquoted escaped newline in scalar electron_flags must preserve newline like Python shlex');
              const r34JsNlCfg = readDesktopLaunchConfig('desktop:\\n  renderer_max_old_space_mb: 1024\\n  electron_flags: "--js-flags=\\\\\\"--max-old-space-size=4096\\\\n--trace-gc\\\\\\""\\n');
              const r34JsNlPlan = planLaunchSwitches(r34JsNlCfg, []);
              assert.deepEqual(
                r34JsNlPlan,
                [{{ name: 'js-flags', value: '--max-old-space-size=4096 --trace-gc' }}],
                `R34 P2-7: planLaunchSwitches must preserve newline-bearing --js-flags, got ${{JSON.stringify(r34JsNlPlan)}}`
              );
              // R35: trailing NBSP preservation in readDesktopLaunchConfig + planLaunchSwitches, malformed double-quote rejection,
              // Unicode whitespace parity in parseReportedInstallDirectory, readonly+unset and #!/usr/bin/env python3 pinning, and main.ts checks.
              const r35NbspTailCfg = readDesktopLaunchConfig('desktop:\\n  electron_flags: "--foo=hello\\u00a0"\\n');
              assert.deepEqual(r35NbspTailCfg.electronFlags, ['--foo=hello\\u00a0'], 'R35: trailing NBSP in scalar must not be trimmed');
              assert.deepEqual(planLaunchSwitches(r35NbspTailCfg, []), [{{ name: 'foo', value: 'hello\\u00a0' }}], 'R35: planLaunchSwitches must not trim trailing NBSP');
              const r35NbspFlagCfg = readDesktopLaunchConfig('desktop:\\n  electron_flags: ["--foo=ok", "--disable-gpu\\u00a0#x"]\\n');
              assert.deepEqual(planLaunchSwitches(r35NbspFlagCfg, []), [{{ name: 'foo', value: 'ok' }}, {{ name: 'disable-gpu\\u00a0#x' }}], 'R35: NBSP inside switch name must not drop switch');
              const r35BadDqCfg = readDesktopLaunchConfig('desktop:\\n  electron_flags: "--js-flags="--max-old-space-size=4096""\\n');
              assert.deepEqual(r35BadDqCfg.electronFlags, [], 'R35: invalid unescaped inner double quote in YAML scalar must be rejected');
              assert.equal(upMod.parseReportedInstallDirectory('Install directory: /tmp\\u00a0\\n').state, 'invalid', 'R35: NBSP suffix must not be stripped as ASCII whitespace');
              assert.equal(upMod.parseReportedInstallDirectory('Install directory: \\u0085/tmp\\n').state, 'invalid', 'R35: NEL prefix must not be stripped as ASCII whitespace');
              assert.equal(upMod.parseReportedInstallDirectory('Install directory: \\ufeff/tmp\\n').state, 'invalid', 'R35: BOM prefix must not be stripped as ASCII whitespace');
              const r35RoUnset = path.join(r33Dir, 'r35-ro-unset');
              fs.writeFileSync(r35RoUnset, '#!/bin/bash\\nexport PYTHONPATH=/foreign\\nreadonly PYTHONPATH\\nunset PYTHONPATH\\nexec /usr/bin/python3 -P -m hermes_cli.main "$@"\\n', {{ mode: 0o755 }});
              assert.equal(upMod.directCheckoutRootsFromLauncher(r35RoUnset, r33Dir, r33Dir).hasUnresolvedExec, true, 'R35: readonly PYTHONPATH followed by unset PYTHONPATH must stay unresolved');
              assert.equal(upMod.forwarderChainPins(r35RoUnset, r33Dir), null, 'R35: readonly PYTHONPATH + unset must fail chain pin');
              const r35DeclRo = path.join(r33Dir, 'r35-decl-ro');
              fs.writeFileSync(r35DeclRo, '#!/bin/bash\\ndeclare -r PYTHONPATH=/foreign\\nunset PYTHONPATH || :\\nexec /usr/bin/python3 -P -m hermes_cli.main "$@"\\n', {{ mode: 0o755 }});
              assert.equal(upMod.directCheckoutRootsFromLauncher(r35DeclRo, r33Dir, r33Dir).hasUnresolvedExec, true, 'R35: declare -r PYTHONPATH + unset must stay unresolved');
              const r35EnvPy = path.join(r33Dir, 'r35-env-py');
              fs.writeFileSync(r35EnvPy, '#!/usr/bin/env python3\\nimport hermes_cli\\n', {{ mode: 0o755 }});
              const r35EnvPyInfo = upMod.directCheckoutRootsFromLauncher(r35EnvPy, r33Dir, r33Dir);
              assert.equal(r35EnvPyInfo.hasUnresolvedExec, false, 'R35: #!/usr/bin/env python3 must resolve cleanly on normal PATH');
              const r35EnvPyPins = upMod.forwarderChainPins(r35EnvPy, r33Dir);
              assert.ok(Array.isArray(r35EnvPyPins) && r35EnvPyPins.length >= 2, 'R35: #!/usr/bin/env python3 must pin interpreter in forwarderChainPins');
              const r35PosixRoRes = spawnSync('bash', ['--noprofile', '--norc', '-c', 'source "$1"; capture_launcher_chain_pins "$2" "$3"', '_', r28PosixHelperScript, r35RoUnset, r33Dir], {{ encoding: 'utf8' }});
              assert.notEqual(r35PosixRoRes.status, 0, 'R35: posix.sh capture_launcher_chain_pins must refuse readonly PYTHONPATH + unset');
              const r35PosixEnvRes = spawnSync('bash', ['--noprofile', '--norc', '-c', 'source "$1"; capture_launcher_chain_pins "$2" "$3"', '_', r28PosixHelperScript, r35EnvPy, r33Dir], {{ encoding: 'utf8' }});
              assert.equal(r35PosixEnvRes.status, 0, 'R35: posix.sh capture_launcher_chain_pins must resolve #!/usr/bin/env python3');
              assert.ok(r35PosixEnvRes.stdout.trim().split('\\n').length >= 2, 'R35: posix.sh must pin resolved python binary for #!/usr/bin/env python3');
              assert.ok(mainSrc.includes('function isExecutableFile(') && mainSrc.includes('fs.constants.X_OK'), 'R35: main.ts findOnPath must check executable permission on POSIX');
              assert.ok(mainSrc.includes('const unambiguousStaticRoot =') && mainSrc.includes('staticCheckoutRoots.length === 1'), 'R35: main.ts CLI override must only assign static root when unambiguous');
              assert.ok(mainSrc.includes('function hasUnresolvedCliOverrideUpdateTarget(') && mainSrc.includes("reason: 'unresolved-override'"), 'R36: main.ts must refuse updates when HERMES_DESKTOP_HERMES has no unambiguous serving checkout');
              // R36: strict YAML double-quoted escapes, POSIX locale-independent space/tab trimming, raw PATH .. join, and custom envPath pinning.
              for (const badYaml of ['"--disable\\\\-gpu"', '"--bar=\\\\q"', '"--foo=\\\\xZ1"', '"--test=\\\\U00110001"']) {{
                const badCfg = readDesktopLaunchConfig(`desktop:\\n  electron_flags: ${{badYaml}}\\n`);
                assert.deepEqual(badCfg.electronFlags, [], `R36: invalid YAML double-quoted escape ${{badYaml}} must be rejected`);
              }}
              for (const wsChar of ['\\x0b', '\\x0c', '\\u2003', '\\u3000']) {{
                const r36WsRes = spawnSync('bash', ['--noprofile', '--norc', '-c', 'source "$1"; parse_reported_install_dir "$2"', '_', r28PosixHelperScript, `Install directory: /tmp${{wsChar}}\\n`], {{ encoding: 'utf8' }});
                assert.notEqual(r36WsRes.status, 0, `R36: posix.sh parse_reported_install_dir must reject non-ASCII/vertical whitespace ${{JSON.stringify(wsChar)}}`);
              }}
              if (fs.lstatSync('/bin').isSymbolicLink()) {{
                assert.equal(upMod.forwarderChainPins(r35EnvPy, r33Dir, '/bin/../usr/bin'), null, 'R36: raw PATH lookup must not collapse /bin/../usr/bin lexically');
              }}
              const r36AltBin = path.join(r33Dir, 'r36-alt-bin');
              fs.mkdirSync(r36AltBin, {{ recursive: true }});
              const r36AltPy = path.join(r36AltBin, 'python3');
              fs.writeFileSync(r36AltPy, '#!/bin/sh\\nexit 0\\n', {{ mode: 0o755 }});
              const r36AltPins = upMod.forwarderChainPins(r35EnvPy, r33Dir, `${{r36AltBin}}:/usr/bin`);
              assert.ok(Array.isArray(r36AltPins) && r36AltPins.some(p => p.startsWith(`${{r36AltPy}}\\t`)), 'R36: forwarderChainPins must honor explicit handoff envPath');
              // R37: hasUnresolvedCliOverrideUpdateTarget requires a validated checkout matching resolveUpdateRoot(),
              // and capturePinnedLauncher/resolveInstallationLauncherIdentityAsync use handoffEnvPath from initial capture.
              const r37GuardIdx = mainSrc.indexOf('function hasUnresolvedCliOverrideUpdateTarget(');
              const r37GuardBody = mainSrc.slice(r37GuardIdx, r37GuardIdx + 900);
              assert.ok(r37GuardBody.includes('isHermesSourceRoot(inferredRoot)') && r37GuardBody.includes('checkoutIdentityMatches(resolveUpdateRoot(), inferredIdentity'), 'R37: hasUnresolvedCliOverrideUpdateTarget must validate inferred checkout matches resolveUpdateRoot()');
              const r37CapIdx = checkoutSrc.indexOf('async function capturePinnedLauncher(');
              const r37CapBody = checkoutSrc.slice(r37CapIdx, r37CapIdx + 2400);
              assert.ok(r37CapBody.indexOf('const handoffEnvPath = buildDesktopBackendEnv().PATH') < r37CapBody.indexOf('resolveInstallationLauncherIdentityAsync('), 'R37: capturePinnedLauncher must compute handoffEnvPath before initial identity resolution');
              assert.ok(r37CapBody.includes('envPath: handoffEnvPath'), 'R37: capturePinnedLauncher must pass handoffEnvPath into resolveInstallationLauncherIdentityAsync');
              const r37Rt = path.join(r33Dir, 'r37-envpath-rt');
              fs.mkdirSync(path.join(r37Rt, 'hermes_cli'), {{ recursive: true }});
              fs.mkdirSync(path.join(r37Rt, '.hermes', 'bin'), {{ recursive: true }});
              fs.writeFileSync(path.join(r37Rt, 'hermes_cli', 'main.py'), '# stub\\n');
              const r37BinA = path.join(r33Dir, 'r37-bin-a');
              const r37BinB = path.join(r33Dir, 'r37-bin-b');
              fs.mkdirSync(r37BinA, {{ recursive: true }});
              fs.mkdirSync(r37BinB, {{ recursive: true }});
              fs.writeFileSync(path.join(r37BinA, 'python3'), '#!/bin/sh\\nexit 0\\n', {{ mode: 0o755 }});
              fs.writeFileSync(path.join(r37BinB, 'python3'), '#!/bin/sh\\nexit 0\\n', {{ mode: 0o755 }});
              const r37Launcher = path.join(r37Rt, '.hermes', 'bin', 'hermes');
              fs.writeFileSync(r37Launcher, '#!/usr/bin/env python3\\nprint("ok")\\n', {{ mode: 0o755 }});
              const r37RealRt = fs.realpathSync(r37Rt);
              const r37IdA = await upMod.resolveInstallationLauncherIdentityAsync(r37Rt, false, r33Dir, undefined, undefined, undefined, {{ envPath: `${{r37BinA}}:/usr/bin` }});
              const r37FpA = upMod.launcherStatFingerprint(r37Launcher, r37RealRt, `${{r37BinA}}:/usr/bin`);
              const r37FpB = upMod.launcherStatFingerprint(r37Launcher, r37RealRt, `${{r37BinB}}:/usr/bin`);
              assert.equal(r37IdA.fingerprint, r37FpA, 'R37: initial identity fingerprint must match launcherStatFingerprint under the same handoff envPath');
              assert.notEqual(r37IdA.fingerprint, r37FpB, 'R37: different PATH orders must produce distinct fingerprints when envPath resolves a different python3');
              // R38: backup preflight and readSourceUpdate consistently thread their execution envPath.
              const r38PreflightIdx = mainSrc.indexOf('const preflightEnvPath:');
              assert.ok(r38PreflightIdx > 0, 'R38: main.ts preflightStateDb must define preflightEnvPath');
              const r38PreflightBody = mainSrc.slice(r38PreflightIdx, r38PreflightIdx + 3600);
              assert.ok(r38PreflightBody.includes('launcherStatFingerprint(launcher, preflightLauncherCwd, preflightEnvPath)'), 'R38: final preflight fingerprint must pass preflightEnvPath');
              assert.ok(r38PreflightBody.includes('envPath: preflightEnvPath'), 'R38: preflightStateDb call must pass preflightEnvPath');
              const r38StateDbSrc = fs.readFileSync(path.join(path.dirname({str(wslg_js)!r}), 'updater', 'state-db-preflight.ts'), 'utf8');
              assert.ok(r38StateDbSrc.includes('preflightEnv.PATH = envPath'), 'R38: state-db-preflight.ts must apply envPath to backup subprocess');
              const r38SourceSrc = fs.readFileSync(path.join(path.dirname({str(wslg_js)!r}), 'updater', 'checkout-source.ts'), 'utf8');
              const r38ReadIdx = r38SourceSrc.indexOf('export async function readSourceUpdate(');
              const r38ReadBody = r38SourceSrc.slice(r38ReadIdx, r38ReadIdx + 4000);
              assert.ok(r38ReadBody.indexOf('const execEnv = await sourceUpdateEnvironment(') < r38ReadBody.indexOf('resolveInstallationLauncherIdentityAsync('), 'R38: readSourceUpdate must compute sourceUpdateEnvironment before identity resolution');
              assert.ok(r38ReadBody.includes('envPath: sourceEnvPath') && r38ReadBody.includes('launcherStatFingerprint(launcher, launcherCwd, sourceEnvPath)'), 'R38: readSourceUpdate must use sourceEnvPath consistently across identity and fingerprint checks');
              // R39: checkHandoffExclusion threads handoffEnvPath, and preflightStateDb preserves preflightLauncherCwd.
              const r39ExclIdx = checkoutSrc.indexOf('const collectLauncherDerivedRoots =');
              const r39ExclBody = checkoutSrc.slice(r39ExclIdx - 120, r39ExclIdx + 3600);
              assert.ok(r39ExclBody.includes('deriveCheckoutRootsFromLauncher(lp, deps.hermesHome, cwd, handoffEnvPath)'), 'R39: collectLauncherDerivedRoots must pass handoffEnvPath');
              assert.ok(/directCheckoutRootsFromLauncher\\(\\s*cand,\\s*deps\\.hermesHome,\\s*expectedPrimaryPhysicalRoot,\\s*handoffEnvPath\\s*\\)/.test(r39ExclBody), 'R39/R40: checkPinnedLauncherIntegrity must pass handoffEnvPath as the 4th argument to directCheckoutRootsFromLauncher');
              assert.ok(r38PreflightBody.includes('cwd: preflightLauncherCwd'), 'R39: main.ts preflightStateDb must pass cwd: preflightLauncherCwd');
              assert.ok(r38StateDbSrc.includes('...(cwd ? {{ cwd }} : {{}})'), 'R39: state-db-preflight.ts must pass cwd to execFileAsync');

              // R33 P3-8: shell-only timeout fallback (no perl, no python3) rounds fractional deadlines upward.
              const r33ShellOnlyBin = path.join(r33Dir, 'r33-shell-only-bin');
              fs.mkdirSync(r33ShellOnlyBin, {{ recursive: true }});
              for (const tool of ['sh', 'bash', 'mktemp', 'cat', 'rm', 'sleep', 'wc', 'tr', 'kill']) {{
                const tp = spawnSync('which', [tool], {{ encoding: 'utf8' }}).stdout.trim();
                if (tp) fs.symlinkSync(tp, path.join(r33ShellOnlyBin, tool));
              }}
              const r33FracRes = spawnSync(
                'bash',
                ['--noprofile', '--norc', '-c', `PATH="$2"; source "$1"; log() {{ :; }}; run_bounded 0.19 sh -c 'sleep 0.14; echo ok'`, '_', r28PosixHelperScript, r33ShellOnlyBin],
                {{ encoding: 'utf8', timeout: 5000 }}
              );
              assert.equal(r33FracRes.status, 0, `R33 P3-8: shell-only fallback must round 0.19s deadline up so 0.14s child succeeds, got rc=${{r33FracRes.status}}`);
              assert.equal(r33FracRes.stdout.trim(), 'ok');
            }} finally {{
              fs.rmSync(r10Tmp, {{ recursive: true, force: true }});
            }}
        """, encoding="utf-8")
        subprocess.run([node_bin, str(node_test_script)], env=node_env, check=True)
        recorded_pids = []
        for df in (hung_desc_file, hung_hist_desc_file):
            if df.exists():
                for line in df.read_text().splitlines():
                    if line.strip():
                        recorded_pids.append(int(line.strip()))
        assert len(recorded_pids) >= 4, f"expected >=4 recorded attempt descendants, got {recorded_pids}"
        for dpid in recorded_pids:
            dead = False
            for _ in range(35):
                if not pid_alive(dpid):
                    dead = True
                    break
                time.sleep(0.02)
            assert dead, f"timed-out Electron probe leaked descendant pid {dpid}"

    # electron-builder names the ARM app linux-arm64-unpacked. An ARM runtime
    # seeded under the x86_64 name holds both once `hermes update` rebuilds it,
    # and the launcher opens the newer, as Hermes does.
    arm = runtime / "apps/desktop/release/linux-arm64-unpacked"
    shutil.copytree(native, arm)
    later = executable.stat().st_mtime + 60
    os.utime(arm / "Hermes", (later, later))
    app = check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    assert app == "linux-arm64-unpacked", app
    os.utime(executable, (later + 60, later + 60))
    app = check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    assert app == "linux-unpacked", app
    seeded = root / "seeded-native"
    native.rename(seeded)
    app = check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    assert app == "linux-arm64-unpacked", app
    seeded.rename(native)
    shutil.rmtree(arm)

    def check_namespace_failure():
        for code in ("1", "127"):
            for args in ([], [url]):
                result = subprocess.run(launch + args, env={**env, "TEST_NAMESPACE_RESULT": code},
                                        capture_output=True, text=True)
                assert result.returncode != 0 and "user namespaces" in result.stderr, result
                assert not output.exists() and not forbidden_output.exists()

    # Verify NVIDIA proprietary driver skips the legacy Wayland default while
    # NVIDIA Open Kernel Module, absent driver, and explicit overrides select Wayland.
    nv_version.write_text("NVRM version: NVIDIA UNIX x86_64 Kernel Module  615.42  Tue Dec 1 00:00:00 UTC 2026\n")
    check_launch(overrides=wayland, expected_args=[])
    check_launch(["--ozone-platform", "wayland"], wayland, ["--ozone-platform=wayland"])
    check_launch(["--ozone-platform-hint", "wayland"], wayland, ["--ozone-platform-hint=wayland"])
    check_launch(overrides={**wayland, "ELECTRON_OZONE_PLATFORM_HINT": "wayland"}, expected_args=[], ozone="wayland")
    nv_version.write_text("NVRM version: NVIDIA UNIX Open Kernel Module for x86_64  615.42\n")
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    nv_version.unlink()
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])

    check_namespace_failure()
    # Round 8 P3-4 & Round 9 P3-5: NUL-bearing flag alongside `--`, OR a >1 MiB
    # Ozone flag exceeding stdout capture limits, rejects settings cleanly while
    # STILL forcing patched packaged Electron over an unpatched native bundle.
    (subcommands / "gateway.py").write_text(real_gateway_py, encoding="utf-8")
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--bad=\u0000", "--", "--js-flags=--max-old-space-size=128"]}}))
    app = check_launch(overrides=wayland, expected_args=[])
    assert app == root.name, f"P3-4 NUL+-- YAML must select patched packaged app, got {app}"
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--ozone-platform=" + "x" * 1100000]}}))
    app = check_launch(overrides=wayland, expected_args=[])
    assert app == root.name, f"P3-5 >1 MiB settings overflow must select patched packaged app, got {app}"
    config.unlink()
    # Round 8 P3-5: Split Ozone pair whose joined form exceeds 131071 bytes is NOT
    # joined into an oversized arg and selects patched packaged Electron.
    big_ozone_val = "a" * 131060
    app = check_launch(["--ozone-platform", big_ozone_val], wayland, ["--ozone-platform", big_ozone_val])
    assert app == root.name, f"P3-5 oversized split Ozone must select patched packaged app, got {app}"
    # Round 8 P2-5a: Native bundle losing +x mid-launch on an incompatible legacy checkout
    # must fall back to packaged Electron WITH HERMES_DESKTOP_IGNORE_EXISTING=1.
    (subcommands / "gateway.py").write_text(legacy_gateway_py, encoding="utf-8")
    cli.write_text(
        f'#!/bin/bash\nchmod 0644 {shlex.quote(str(executable))}\n'
        '[[ ${1:-} == "--version" ]] && { echo "Hermes Agent 2026.9.7"; exit 0; }\nexit 99\n'
    )
    cli.chmod(0o755)
    app = check_launch([url], wayland, [url], ignore="1")
    assert app == root.name, f"P2-5a native-lost-+x fallback must use packaged app, got {app}"
    executable.chmod(0o755)
    cli.write_text('#!/bin/bash\n[[ ${1:-} == "--version" ]] && { echo "Hermes Agent 2026.9.7"; exit 0; }\ntouch "$TEST_FORBIDDEN"\nexit 99\n')
    cli.chmod(0o755)
    # Packaged v1.0.8 fallback rejects legacy CLIs whose gateway parser lacks
    # `ensure --json` (without invoking mutating CLI startup), accepts compatible
    # parsers and unrecognized layouts, and skips probing completely under IGNORE_EXISTING=1.
    executable.unlink()
    (subcommands / "gateway.py").write_text(legacy_gateway_py, encoding="utf-8")
    check_launch([url], wayland, [url], ignore="1")
    # Round 8 P3-8: Empty HERMES_DESKTOP_IGNORE_EXISTING='' defaults to "1" on incompatible checkout.
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": ""}, [url], ignore="1")
    # P2-3: Timed-out health probe on legacy incompatible gateway parser MUST still reject (ignore="1").
    cli.write_text("#!/bin/sh\nsleep 0.25\nexit 0\n")
    cli.chmod(0o755)
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "100"}, [url], ignore="1")
    cli.write_text('#!/bin/bash\n[[ ${1:-} == "--version" ]] && { echo "Hermes Agent 2026.9.7"; exit 0; }\ntouch "$TEST_FORBIDDEN"\nexit 99\n')
    cli.chmod(0o755)
    (subcommands / "gateway.py").write_text(ensure_no_json_gateway_py, encoding="utf-8")
    check_launch([url], wayland, [url], ignore="1")
    # P3-1: json_verb="ensure" without --json registration, and unrelated ensure subparser, must fail.
    (subcommands / "gateway.py").write_text(
        "def build_gateway_parser(subparsers):\n"
        "    g = subparsers.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    gs.add_parser('ensure', json_verb='ensure')\n",
        encoding="utf-8",
    )
    check_launch([url], wayland, [url], ignore="1")
    (subcommands / "gateway.py").write_text(
        "def build_gateway_parser(subparsers):\n"
        "    g = subparsers.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    gs.add_parser('start')\n"
        "    o = subparsers.add_parser('other').add_subparsers(dest='other_cmd')\n"
        "    oe = o.add_parser('ensure')\n"
        "    oe.add_argument('--json')\n",
        encoding="utf-8",
    )
    check_launch([url], wayland, [url], ignore="1")
    # Round 7 P3-1: Identical local variable name `subs` in unrelated function must NOT alias gateway subparser.
    (subcommands / "gateway.py").write_text(
        "def build_gateway(subparsers):\n"
        "    g = subparsers.add_parser('gateway')\n"
        "    subs = g.add_subparsers(dest='gateway_command')\n"
        "    subs.add_parser('start')\n"
        "def build_other(subparsers):\n"
        "    o = subparsers.add_parser('other')\n"
        "    subs = o.add_subparsers(dest='other_command')\n"
        "    ep = subs.add_parser('ensure')\n"
        "    ep.add_argument('--json')\n",
        encoding="utf-8",
    )
    check_launch([url], wayland, [url], ignore="1")
    # Round 8 P3-3: Reassigning an ensure parser variable to another subcommand invalidates
    # ownership; **kwargs helper bindings must NOT satisfy compatibility; formal param helpers do.
    (subcommands / "gateway.py").write_text(
        "def build_gateway(root):\n"
        "    g = root.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    ep = gs.add_parser('migrate')\n"
        "    ep.add_argument('--json')\n",
        encoding="utf-8",
    )
    check_launch([url], wayland, [url], ignore="1")
    (subcommands / "gateway.py").write_text(
        "def helper(**kw):\n"
        "    kw['p'].add_argument('--json')\n"
        "def build_gateway(root):\n"
        "    g = root.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    helper(p=ep)\n",
        encoding="utf-8",
    )
    check_launch([url], wayland, [url], ignore="1")
    (subcommands / "gateway.py").write_text(
        "def _flag(parser, *names, **kw):\n"
        "    parser.add_argument(*names, **kw)\n"
        "def build_gateway(root):\n"
        "    g = root.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    mp = gs.add_parser('migrate')\n"
        "    _flag(ep, '--no-replace')\n"
        "    _flag(mp, '--json')\n",
        encoding="utf-8",
    )
    check_launch([url], wayland, [url], ignore="1")
    (subcommands / "gateway.py").write_text(
        "def helper(p):\n"
        "    p.add_argument('--json', action='store_true')\n"
        "def build_gateway(root):\n"
        "    g = root.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    helper(p=ep)\n",
        encoding="utf-8",
    )
    check_launch([url], wayland, [url], ignore=None)
    # Round 9 P3-8 & P3-9: keyword-bound --json and forwarded *names into fixed param pass;
    # conditional reassignment and value-requiring add_argument('--json') without action fail.
    (subcommands / "gateway.py").write_text(
        "def helper(p, *, flag):\n"
        "    p.add_argument(flag, action='store_true')\n"
        "def build_gateway(root):\n"
        "    g = root.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    helper(ep, flag='--json')\n",
        encoding="utf-8",
    )
    check_launch([url], wayland, [url], ignore=None)
    (subcommands / "gateway.py").write_text(
        "def inner(p, flag):\n"
        "    p.add_argument(flag, action='store_true')\n"
        "def outer(p, *names):\n"
        "    inner(p, *names)\n"
        "def build_gateway(root):\n"
        "    g = root.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    outer(ep, '--json')\n",
        encoding="utf-8",
    )
    check_launch([url], wayland, [url], ignore=None)
    (subcommands / "gateway.py").write_text(
        "def build_gateway(root):\n"
        "    g = root.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    if ep:\n"
        "        ep = gs.add_parser('migrate')\n"
        "        ep.add_argument('--json', action='store_true')\n",
        encoding="utf-8",
    )
    check_launch([url], wayland, [url], ignore="1")
    (subcommands / "gateway.py").write_text(
        "def build_gateway(root):\n"
        "    g = root.add_parser('gateway')\n"
        "    gs = g.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    ep.add_argument('--json')\n",
        encoding="utf-8",
    )
    check_launch([url], wayland, [url], ignore="1")
    # Round 8 P3-10: Deeply nested expression (>1000 nested BinOps) must NOT raise RecursionError.
    (subcommands / "gateway.py").write_text("X = " + " + ".join(["x"] * 1200) + "\n", encoding="utf-8")
    check_launch([url], wayland, [url], ignore=None)
    (subcommands / "gateway.py").write_text(real_gateway_py, encoding="utf-8")
    check_launch([url], wayland, [url])
    # Unrecognized layout (no gateway parser definition) stays indeterminate (ignore=None).
    (subcommands / "gateway.py").unlink()
    check_launch([url], wayland, [url], ignore=None)
    (subcommands / "gateway.py").write_text(real_gateway_py, encoding="utf-8")
    # P2-3: HERMES_DESKTOP_IGNORE_EXISTING=1 must skip ALL installed-runtime CLI probes.
    cli.write_text(forbidden)
    cli.chmod(0o755)
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "1"}, [url], ignore="1")
    cli.write_text('#!/bin/bash\n[[ ${1:-} == "--version" ]] && { echo "Hermes Agent 1.0.8"; exit 0; }\ntouch "$TEST_FORBIDDEN"\nexit 99\n')
    cli.chmod(0o755)
    # Empty isolated desktop launches must never open the ordinary ~/.hermes installation
    # even when a working ordinary user-bin ~/.local/bin/hermes publishes ~/.hermes/hermes-agent (R25 P2-1)!
    r25_ord_bin = home / ".local/bin/hermes"
    r25_ord_bin.parent.mkdir(parents=True, exist_ok=True)
    r25_ord_bin.write_text(f"#!/bin/sh\necho 'Hermes Agent 1.0.8'\necho 'Install directory: {runtime}'\n", encoding="utf-8")
    r25_ord_bin.chmod(0o755)
    check_launch([url], {**wayland, "HERMES_DATA_DIR_SUFFIX": "-test"}, [url], ignore="1", expected_home=None)
    empty_iso_ud = root / "empty-isolated-user-data"
    check_launch([url], {**wayland, "HERMES_DESKTOP_USER_DATA_DIR": str(empty_iso_ud)}, [url], ignore="1", expected_home=None)
    # Explicit HERMES_HOME still takes precedence over isolation env vars.
    check_launch([url], {**wayland, "HERMES_HOME": str(home / ".hermes"), "HERMES_DATA_DIR_SUFFIX": "-test"}, [url])
    r25_ord_bin.unlink()
    (module / "main_desktop.py").write_text('raise ImportError("incomplete Python dependencies")\n')
    check_launch([url], wayland, [url])
    shutil.rmtree(runtime / "venv")
    # Current standalone installs publish .hermes/bin/hermes + a committed venv with no seeded app,
    # and the packaged fallback must load saved desktop settings through that committed environment.
    (module / "main_desktop.py").write_text(helper)
    config.write_text(json.dumps({"desktop": {"disable_gpu": True}}))
    standalone_cli = runtime / ".hermes/bin/hermes"
    standalone_cli.parent.mkdir(parents=True)
    pm.mkdir()
    (pm / "__init__.py").touch()
    (pm / "environments.py").write_text(
        "from pathlib import Path\n"
        f"def committed_venv(project_root): return Path({str(environment)!r})\n")
    standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", bootstrap])} "$@"\n')
    standalone_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu="1")
    # Round 8 P2-3a, P2-3b, P2-4, P3-2, P3-11:
    # 1) P2-4: Live update exports deferred wrapper + caller args snapshot + drop-env list
    #    for synthesized defaults only, preserving explicit caller env vars; non-live pops all three.
    plain_lock_r8 = runtime / ".hermes-update.lock"
    with plain_lock_r8.open("w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_launch(
            [url], wayland, [url], store="gnome-libsecret", gpu=None, ignore=None,
            expected_deferred_wrapper=str(test_launcher),
            expected_deferred_args=json.dumps([url], separators=(",", ":")),
            expected_deferred_drop=json.dumps(["HERMES_DESKTOP_PASSWORD_STORE"], separators=(",", ":")),
        )
        check_launch(
            [url], {**wayland, "HERMES_DESKTOP_PASSWORD_STORE": "basic"}, [url],
            store="basic", gpu=None, ignore=None,
            expected_deferred_wrapper=str(test_launcher),
            expected_deferred_args=json.dumps([url], separators=(",", ":")),
            expected_deferred_drop=json.dumps([], separators=(",", ":")),
        )
        # Round 9 P3-4: 44,454-byte Unicode arg AND two 70,000-byte ASCII args succeed
        # without E2BIG during a live update via compact UTF-8 JSON / chunked env snapshot.
        unicode_arg = "\u2603" * 14818
        assert len(unicode_arg.encode("utf-8")) == 44454
        check_launch(
            [unicode_arg], wayland, [unicode_arg], store="gnome-libsecret", gpu=None, ignore=None,
            expected_deferred_wrapper=str(test_launcher),
            expected_deferred_args=json.dumps([unicode_arg], ensure_ascii=False, separators=(",", ":")),
        )
        big_a, big_b = "a" * 70000, "b" * 70000
        check_launch(
            [big_a, big_b], wayland, [big_a, big_b], store="gnome-libsecret", gpu=None, ignore=None,
            expected_deferred_wrapper=str(test_launcher),
            expected_deferred_args=None,
            expected_deferred_chunks=json.dumps([big_a, big_b], ensure_ascii=False, separators=(",", ":")),
        )
    plain_lock_r8.unlink()
    # Round 9 P3-7 + Round 13 P3-8: Self-SIGTERM health probe in wrapper reaps sleeping descendants
    # and classifies as a non-timeout failure (ignore="1"), matching Electron.
    r9_sig_desc = root / "r9-sigterm-desc.pid"
    standalone_cli.write_text(
        "#!/bin/sh\n"
        f"/usr/bin/python -I -c 'import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open(sys.argv[1], \"w\").write(str(os.getpid())); time.sleep(10)' {shlex.quote(str(r9_sig_desc))} >/dev/null 2>&1 &\n"
        "sleep 0.05\n"
        "kill -TERM $$\n"
    )
    standalone_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu=None, ignore="1")
    r9_dpid = int(r9_sig_desc.read_text().strip())
    r9_dead = False
    for _ in range(40):
        if not pid_alive(r9_dpid):
            r9_dead = True
            break
        time.sleep(0.025)
    assert r9_dead, f"Round 9 P3-7: self-SIGTERM wrapper probe leaked descendant pid {r9_dpid}"
    # Restore standalone_cli to working bootstrap before P2-4 stale-env check.
    standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", bootstrap])} "$@"\n')
    standalone_cli.chmod(0o755)
    check_launch(
        [url],
        {
            **wayland,
            "HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER": "/stale/wrapper",
            "HERMES_DESKTOP_DEFERRED_CALLER_ARGS_JSON": '["--stale"]',
            "HERMES_DESKTOP_DEFERRED_DROP_ENV": '["HERMES_DESKTOP_PASSWORD_STORE"]',
        },
        [url], gpu="1", ignore=None,
        expected_deferred_wrapper=None,
        expected_deferred_args=None,
        expected_deferred_drop=None,
    )
    # 2) P2-3a: First --version attempt publishes a live update marker and kills itself with SIGTERM;
    #    run_bounded must NOT retry (attempt count == 1) and must defer cleanly.
    r8_attempts = root / "r8-attempts"
    r8_marker = home / ".hermes/.hermes-update-in-progress"
    live_bg = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    try:
        r8_sigterm_script = (
            "import os, signal, time\n"
            f"open({str(r8_attempts)!r}, 'a').write('x\\n')\n"
            f"open({str(r8_marker)!r}, 'w').write(f'{live_bg.pid}\\n{{int(time.time())}}\\n')\n"
            "os.kill(os.getpid(), signal.SIGTERM)\n"
        )
        standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", r8_sigterm_script])} "$@"\n')
        standalone_cli.chmod(0o755)
        check_launch(
            [url], wayland, [url], gpu=None, ignore=None,
            expected_deferred_wrapper=str(test_launcher),
        )
        assert len(r8_attempts.read_text().splitlines()) == 1, "P2-3a: run_bounded retried after live marker!"
        r8_marker.unlink(missing_ok=True)
        # 3) P2-3b: --print-runtime-command publishes a live marker before returning an interpreter;
        #    resolve_pm_python must NOT execute that interpreter.
        r8_forbid_py = root / "r8-forbid-py"
        r8_forbid_py.write_text(forbidden)
        r8_forbid_py.chmod(0o755)
        r8_prc_marker = (
            "import json, sys, time\n"
            "if sys.argv[1:] == ['--print-runtime-command']:\n"
            f"    open({str(r8_marker)!r}, 'w').write(f'{live_bg.pid}\\n{{int(time.time())}}\\n')\n"
            f"    print(json.dumps([{str(r8_forbid_py)!r}, '-I', '-c', 'import sys']))\n"
            "elif sys.argv[1:] == ['--version']:\n"
            f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(runtime)!r})\n"
            "else:\n"
            "    raise SystemExit(1)\n"
        )
        standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", r8_prc_marker])} "$@"\n')
        standalone_cli.chmod(0o755)
        check_launch(
            [url], wayland, [url], gpu=None, ignore=None,
            expected_deferred_wrapper=str(test_launcher),
        )
        r8_marker.unlink(missing_ok=True)
    finally:
        live_bg.terminate()
        live_bg.wait(timeout=5)
        r8_marker.unlink(missing_ok=True)
    # 4) P3-2: A live parent process writing its OWN PID into the update marker (no checkout lock)
    #    must be treated as a foreign live update by the wrapper, NOT exempted via os.getppid().
    standalone_cli.write_text("#!/bin/sh\nexit 1\n")
    standalone_cli.chmod(0o755)
    parent_marker_runner = (
        "import os, subprocess, sys, time\n"
        f"open({str(r8_marker)!r}, 'w').write(f'{{os.getpid()}}\\n{{int(time.time())}}\\n')\n"
        f"subprocess.run({launch + [url]!r}, cwd={str(home)!r}, check=True)\n"
    )
    try:
        subprocess.run([sys.executable, "-c", parent_marker_runner], env={**env, **wayland}, check=True)
        res_p32 = json.loads(output.read_text())
        assert res_p32["ignore"] is None, f"P3-2: parent PID live marker must defer, got {res_p32}"
        assert res_p32["deferred_wrapper"] == str(test_launcher), res_p32
        output.unlink()
    finally:
        r8_marker.unlink(missing_ok=True)
    # 5) P3-11 / R21 P3-8: Wrapper stdout capture must work when >1024 file descriptors are open
    # (skip ONLY this high-FD stress fixture when the build host's hard RLIMIT_NOFILE < 1060).
    import resource as _r21_res
    _r21_soft_nofile, _r21_hard_nofile = _r21_res.getrlimit(_r21_res.RLIMIT_NOFILE)
    if _r21_hard_nofile == _r21_res.RLIM_INFINITY or _r21_hard_nofile >= 1080:
        standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", bootstrap])} "$@"\n')
        standalone_cli.chmod(0o755)
        fd_runner = (
            "import os, resource, subprocess\n"
            "soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)\n"
            "if soft < 1200:\n"
            "    target = 1200 if hard == resource.RLIM_INFINITY else min(hard, 1200)\n"
            "    resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))\n"
            "fds = [os.open('/dev/null', os.O_RDONLY) for _ in range(1060)]\n"
            "for fd in fds:\n"
            "    os.set_inheritable(fd, True)\n"
            "try:\n"
            f"    subprocess.run({launch + [url]!r}, cwd={str(home)!r}, close_fds=False, check=True)\n"
            "finally:\n"
            "    for fd in fds:\n"
            "        os.close(fd)\n"
        )
        subprocess.run([sys.executable, "-c", fd_runner], env={**env, **wayland}, check=True)
        res_p311 = json.loads(output.read_text())
        assert res_p311["gpu"] == "1" and res_p311["ignore"] is None, f"P3-11: >1024-FD capture failed: {res_p311}"
        output.unlink()
    # Restore standalone_cli to working bootstrap before continuing.
    standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", bootstrap])} "$@"\n')
    standalone_cli.chmod(0o755)
    # Failed store-Python output must NEVER be trusted by resolve_pm_python.
    bad_store_py = root / "bad-store-python"
    bad_store_py.write_text(f"#!/bin/sh\necho {shlex.quote(str(interpreter))}\nexit 1\n")
    bad_store_py.chmod(0o755)
    bad_store_bootstrap = (
        "import json, sys\n"
        "if sys.argv[1:] == ['--print-runtime-command']:\n"
        f"    print(json.dumps([{str(bad_store_py)!r}, '-I', '-c', 'import sys']))\n"
        "elif sys.argv[1:] == ['--version']:\n"
        f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(runtime)!r})\n"
        "else:\n"
        "    raise SystemExit(1)\n"
    )
    standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", bad_store_bootstrap])} "$@"\n')
    standalone_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu=None)
    # Non-zero --print-runtime-command or relative interpreter path must be rejected by resolve_pm_python.
    nonzero_prc_bootstrap = (
        "import json, sys\n"
        "if sys.argv[1:] == ['--print-runtime-command']:\n"
        f"    print(json.dumps({command!r}))\n"
        "    raise SystemExit(1)\n"
        "elif sys.argv[1:] == ['--version']:\n"
        f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(runtime)!r})\n"
        "else:\n"
        "    raise SystemExit('unexpected CLI invocation')"
    )
    standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", nonzero_prc_bootstrap])} "$@"\n')
    standalone_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu=None)
    rel_dir = root / "rel-py-cwd"
    rel_dir.mkdir()
    (rel_dir / "python").symlink_to(sys.executable)
    rel_prc_bootstrap = (
        "import json, sys\n"
        "if sys.argv[1:] == ['--print-runtime-command']:\n"
        "    print(json.dumps(['./python', '-I', '-c', 'import sys']))\n"
        "elif sys.argv[1:] == ['--version']:\n"
        f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(runtime)!r})\n"
        "else:\n"
        "    raise SystemExit('unexpected CLI invocation')"
    )
    standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", rel_prc_bootstrap])} "$@"\n')
    standalone_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu=None, cwd=rel_dir)
    # Exit code 124 (even with an inherited-stdout background sleeper) is a definitive failure, NOT a timeout!
    standalone_cli.write_text("#!/bin/sh\nsleep 0.35 &\nexit 124\n")
    standalone_cli.chmod(0o755)
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "100"}, [url], ignore="1")
    # R13 P3-8: Self-SIGTERM on a health probe fails definitively (NOT a timeout), matching Electron.
    self_sigterm_bootstrap = "import os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n"
    standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", self_sigterm_bootstrap])} "$@"\n')
    standalone_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu=None, ignore="1")
    # Slow probe that eventually fails (and ignores SIGTERM): test JS timeout parsing
    # (BOM+100ms -> 100ms, fullwidth digits & >1e308 -> default 15000ms) and process-group cleanup.
    slow_fail_bootstrap = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "if sys.argv[1:] == ['--version']:\n"
        "    time.sleep(0.35)\n"
        "    raise SystemExit(1)\n"
        "raise SystemExit(2)\n"
    )
    standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", slow_fail_bootstrap])} "$@"\n')
    standalone_cli.chmod(0o755)
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "100ms"}, [url], gpu=None, ignore=None)
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "\ufeff100ms"}, [url], gpu=None, ignore=None)
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "0" * 5000 + "100"}, [url], gpu=None, ignore=None)
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "１２３"}, [url], gpu=None, ignore="1")
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "9" * 310}, [url], gpu=None, ignore="1")
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "2000ms"}, [url], gpu=None, ignore="1")
    # Timed-out probe must terminate its entire process group (no leaked descendants).
    desc_pid_file = root / "descendant.pid"
    standalone_cli.write_text(
        f"#!/bin/sh\n/usr/bin/python -I -c 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(5)' >/dev/null 2>&1 &\n"
        f"echo $! > {shlex.quote(str(desc_pid_file))}\nwait\n"
    )
    standalone_cli.chmod(0o755)
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "100ms"}, [url], gpu=None, ignore=None)
    desc_pid = int(desc_pid_file.read_text().strip())
    dead = False
    for _ in range(25):
        if not pid_alive(desc_pid):
            dead = True
            break
        time.sleep(0.02)
    assert dead, f"timed-out probe leaked descendant pid {desc_pid}"
    # Confirmed live .hermes-update-in-progress marker (including 5s fresh empty-marker grace)
    # and read-only nonblocking checkout locks defer eligibility to Electron, while stale
    # markers do not. Also verify all 51 cases from upstream update_marker_corpus.json.
    corpus_file = source / "tests/fixtures/update_marker_corpus.json"
    if corpus_file.is_file():
        script_src = launcher.read_text(encoding="utf-8")
        c_start = script_src.index("def _parse_bounded_uint")
        c_end = script_src.index("def _checkout_lock_path")
        c_ns = {"re": re, "math": math}
        exec(script_src[c_start:c_end], c_ns)
        judge_fn = c_ns["judge_update_marker_text"]
        corpus_data = json.loads(corpus_file.read_text(encoding="utf-8"))
        upstream_truth = None
        if node_bin:
            umj = (source / "apps/desktop/electron/update-marker-judge.ts").resolve()
            out_json = subprocess.check_output([node_bin, "-e", f"""
                import fs from 'node:fs';
                import {{ judgeMarkerText, hasForeignLiveIdentity }} from {str(umj)!r};
                const corpus = JSON.parse(fs.readFileSync({str(corpus_file.resolve())!r}, 'utf8'));
                const out = {{}};
                for (const c of corpus.judge) {{
                  const ourPid = c.our_pid ?? corpus.our_pid;
                  const ourCt = c.our_ct ?? corpus.our_ct;
                  const live = c.live ?? {{}};
                  const nowS = c.now ?? corpus.now;
                  const j = await judgeMarkerText(c.text, {{
                    ourPid, ourCt: () => ourCt,
                    isAlive: p => p === ourPid || Object.prototype.hasOwnProperty.call(live, String(p)),
                    createTime: p => p === ourPid ? ourCt : (Object.prototype.hasOwnProperty.call(live, String(p)) ? live[String(p)] : null),
                    nowS,
                  }});
                  out[c.name] = hasForeignLiveIdentity(j);
                }}
                process.stdout.write(JSON.stringify(out));
            """], text=True)
            upstream_truth = json.loads(out_json)
        for case in corpus_data["judge"]:
            our_pid = case.get("our_pid", corpus_data["our_pid"])
            live_tbl = {int(k): v for k, v in case.get("live", {}).items()}
            now_s = float(case.get("now", corpus_data["now"]))
            got = judge_fn(
                case["text"],
                own_pids={our_pid},
                is_alive_fn=lambda p, l=live_tbl: p in l,
                create_time_fn=lambda p, l=live_tbl: l.get(p),
                now_s=now_s,
            )
            if upstream_truth is not None:
                assert got == upstream_truth[case["name"]], f"corpus mismatch on {case['name']}: got {got}, upstream {upstream_truth[case['name']]}"
            elif case["expect"]["verdict"] != "ours":
                assert got == (case["expect"]["verdict"] == "live"), f"corpus mismatch on {case['name']}"
    standalone_cli.write_text("#!/bin/sh\nexit 1\n")
    standalone_cli.chmod(0o755)
    update_marker = home / ".hermes/.hermes-update-in-progress"
    # Fresh empty marker (<5s) defers; >6s empty marker does not.
    update_marker.write_text("")
    check_launch([url], wayland, [url], gpu=None, ignore=None)
    old_t = time.time() - 10
    os.utime(update_marker, (old_t, old_t))
    check_launch([url], wayland, [url], gpu=None, ignore="1")
    update_marker.unlink()
    # Held checkout lock (.hermes-update.lock and .git/hermes-update.lock) defers read-only.
    plain_lock = runtime / ".hermes-update.lock"
    with plain_lock.open("w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_launch([url], wayland, [url], gpu=None, ignore=None)
    check_launch([url], wayland, [url], gpu=None, ignore="1")
    plain_lock.unlink()
    git_dir = runtime / ".git"
    git_dir.mkdir()
    git_lock = git_dir / "hermes-update.lock"
    with git_lock.open("w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_launch([url], wayland, [url], gpu=None, ignore=None)
    check_launch([url], wayland, [url], gpu=None, ignore="1")
    # P3-3 & Round 7 P3-5: Unreadable checkout lock file AND unreadable .git/commondir
    # metadata must fail closed (treat update lock as held).
    git_lock.chmod(0o000)
    try:
        check_launch([url], wayland, [url], gpu=None, ignore=None)
    finally:
        git_lock.chmod(0o644)
    git_lock.unlink()
    git_dir.chmod(0o000)
    try:
        check_launch([url], wayland, [url], gpu=None, ignore=None)
    finally:
        git_dir.chmod(0o755)
    shutil.rmtree(git_dir)
    # P3-4: Malformed UTF-8 bytes inside ct: fall back to v1; bare CR without LF is malformed.
    live_updater = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    try:
        update_marker.write_bytes(f"{live_updater.pid}\n{int(time.time())}\nct:100".encode() + b"\xff1\n")
        check_launch([url], wayland, [url], gpu=None, ignore=None)
        update_marker.write_bytes(f"{live_updater.pid}\r{int(time.time())}\r".encode())
        check_launch([url], wayland, [url], gpu=None, ignore="1")
        btime = next(int(l.split()[1]) for l in Path("/proc/stat").read_text().splitlines() if l.startswith("btime "))
        st_raw = Path(f"/proc/{live_updater.pid}/stat").read_text()
        st_ticks = int(st_raw[st_raw.rfind(")") + 2:].split()[19])
        updater_ct = btime + st_ticks / float(os.sysconf("SC_CLK_TCK"))
        update_marker.write_text(f"{live_updater.pid}\n{int(time.time())}\nct:{updater_ct:.3f}\n")
        check_launch([url], wayland, [url], gpu=None, ignore=None)
        # Wrong creation time -> stale marker -> failed CLI stays isolated.
        update_marker.write_text(f"{live_updater.pid}\n{int(time.time())}\nct:{updater_ct - 60.0:.3f}\n")
        check_launch([url], wayland, [url], gpu=None, ignore="1")
        # Stale v1 marker (older than 1200s) -> ignored.
        update_marker.write_text(f"{live_updater.pid}\n{int(time.time()) - 2000}\n")
        check_launch([url], wayland, [url], gpu=None, ignore="1")
    finally:
        live_updater.terminate()
        live_updater.wait(timeout=5)
        update_marker.unlink(missing_ok=True)
    # Earlier PM installs that published only ~/.local/bin/hermes (no .hermes/bin/hermes)
    # run with cwd=runtime, verify normal health after identity match, verify gateway ensure
    # compatibility for /opt fallback, distinguish timeout from failure, and match first anchored line.
    standalone_cli.unlink()
    (module / "_launchers.py").write_text("# marker\n")
    user_bin_cli = home / ".local/bin/hermes"
    user_bin_cli.parent.mkdir(parents=True, exist_ok=True)
    cwd_hist_bootstrap = (
        "import json, os, sys\n"
        "if sys.argv[1:] == ['--print-runtime-command']:\n"
        f"    print(json.dumps({command!r}))\n"
        "elif sys.argv[1:] == ['--version']:\n"
        "    print('Hermes Agent 1.0.8\\nInstall directory: ' + os.getcwd())\n"
        "else:\n"
        "    raise SystemExit(2)\n"
    )
    user_bin_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", cwd_hist_bootstrap])} "$@"\n')
    user_bin_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu="1", cwd=root)
    # Historical launcher whose --version succeeds ONLY with HERMES_INSTALL_ROOT fails the normal health check.
    install_root_only_bootstrap = (
        "import os, sys\n"
        "if sys.argv[1:] == ['--version'] and os.environ.get('HERMES_INSTALL_ROOT'):\n"
        f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(runtime)!r})\n"
        "else:\n"
        "    raise SystemExit(1)\n"
    )
    user_bin_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", install_root_only_bootstrap])} "$@"\n')
    user_bin_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu=None, ignore="1")
    # Historical launcher whose checkout lacks `gateway ensure` is rejected for /opt fallback.
    (subcommands / "gateway.py").write_text(legacy_gateway_py, encoding="utf-8")
    version_only_bootstrap = (
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        f"    print('Hermes Agent 0.23.0\\nInstall directory: ' + {str(runtime)!r})\n"
        "else:\n"
        "    raise SystemExit(2)\n"
    )
    user_bin_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", version_only_bootstrap])} "$@"\n')
    user_bin_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu=None, ignore="1")
    (subcommands / "gateway.py").write_text(real_gateway_py, encoding="utf-8")
    # Historical launcher without --print-runtime-command on a compatible checkout is accepted.
    no_prc_compat_bootstrap = (
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(runtime)!r})\n"
        "else:\n"
        "    raise SystemExit(2)\n"
    )
    user_bin_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", no_prc_compat_bootstrap])} "$@"\n')
    user_bin_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu=None, ignore=None)
    # Timed-out historical launcher that would otherwise fail -> short budget keeps ignore=None,
    # long budget lets it fail -> ignore="1".
    user_bin_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", slow_fail_bootstrap])} "$@"\n')
    user_bin_cli.chmod(0o755)
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "100"}, [url], gpu=None, ignore=None)
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "2000"}, [url], gpu=None, ignore="1")
    # Round 8 P2-5b: Unmatched historical-timeout path (with pm/ present, no staged CLI)
    # MUST still verify packaged compatibility and reject incompatible legacy gateway.py!
    (subcommands / "gateway.py").write_text(legacy_gateway_py, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "100"}, [url], gpu=None, ignore="1")
    (subcommands / "gateway.py").write_text(real_gateway_py, encoding="utf-8")
    # P3-3: Historical launcher timeout must NOT override definitive legacy incompatibility.
    shutil.move(pm, root / "saved-pm")
    (runtime / "venv/bin").mkdir(parents=True)
    (runtime / "venv/bin/hermes").write_text('#!/bin/sh\n[[ ${1:-} == "--version" ]] && { echo "Hermes Agent 0.23.0"; exit 0; }\nexit 2\n')
    (runtime / "venv/bin/hermes").chmod(0o755)
    (subcommands / "gateway.py").write_text(legacy_gateway_py, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "100"}, [url], gpu=None, ignore="1")
    # P3-5: Non-executable regular legacy venv/bin/hermes also selects legacy and fails definitively.
    (runtime / "venv/bin/hermes").chmod(0o644)
    (subcommands / "gateway.py").write_text(real_gateway_py, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "100"}, [url], gpu=None, ignore="1")
    shutil.rmtree(runtime / "venv")
    shutil.move(root / "saved-pm", pm)
    # Round 7 P3-4: Embedded NUL in first historical candidate's Install directory
    # must not abort discovery; second historical candidate still matches.
    home_bin_cli = home / ".hermes/bin/hermes"
    home_bin_cli.parent.mkdir(parents=True, exist_ok=True)
    user_bin_cli.write_text("#!/bin/sh\n/usr/bin/python -I -c \"import sys; sys.stdout.buffer.write(b'Install directory: /tmp/bad\\x00dir\\n')\"\n")
    user_bin_cli.chmod(0o755)
    home_bin_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", cwd_hist_bootstrap])} "$@"\n')
    home_bin_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu="1", cwd=root)
    home_bin_cli.unlink()
    # P3-2: >1 MiB stdout from historical identity probe is rejected by Python wrapper.
    user_bin_cli.write_text(f"#!/bin/sh\n/usr/bin/python -I -c \"print('Install directory: ' + {str(runtime)!r}); print('x' * 1100000)\"\n")
    user_bin_cli.chmod(0o755)
    check_launch([url], wayland, [url], gpu=None, ignore="1")
    other_root = root / "other-checkout"
    other_root.mkdir()
    two_line_bootstrap = (
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(other_root)!r} + '\\nInstall directory: ' + {str(runtime)!r})\n"
        "else:\n"
        "    raise SystemExit(2)\n"
    )
    user_bin_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", two_line_bootstrap])} "$@"\n')
    user_bin_cli.chmod(0o755)
    check_launch([url], wayland, [url], ignore="1")
    failing_hist_bootstrap = (
        "import json, sys\n"
        "if sys.argv[1:] == ['--print-runtime-command']:\n"
        f"    print(json.dumps({command!r}))\n"
        "elif sys.argv[1:] == ['--version']:\n"
        f"    print('Hermes Agent 1.0.8\\nInstall directory: ' + {str(runtime)!r})\n"
        "    raise SystemExit(1)\n"
        "else:\n"
        "    raise SystemExit('unexpected CLI invocation')"
    )
    user_bin_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", failing_hist_bootstrap])} "$@"\n')
    user_bin_cli.chmod(0o755)
    check_launch([url], wayland, [url], ignore="1")
    user_bin_cli.unlink()
    (module / "_launchers.py").unlink()
    config.unlink()
    # A broken local CLI shim (missing managed Python) fails --version and stays isolated.
    broken_command = [str(root / "missing-store-python"), "-I", "-c", "import sys"]
    broken_bootstrap = ("import json, sys\n"
                        "if sys.argv[1:] == ['--print-runtime-command']:\n"
                        f"    print(json.dumps({broken_command!r}))\n"
                        "else:\n"
                        "    raise SystemExit(127)\n")
    standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", broken_bootstrap])} "$@"\n')
    standalone_cli.chmod(0o755)
    check_launch([url], wayland, [url], ignore="1")
    stale_py = runtime / "venv/bin/python"
    stale_py.parent.mkdir(parents=True)
    stale_py.symlink_to(sys.executable)
    stale_cli = runtime / "venv/bin/hermes"
    stale_cli.write_text("#!/bin/sh\nexit 0\n")
    stale_cli.chmod(0o755)
    check_launch([url], wayland, [url], ignore="1")
    standalone_cli.chmod(0o644)
    check_launch([url], wayland, [url], ignore="1")
    standalone_cli.unlink()
    check_launch([url], wayland, [url], ignore="1")
    shutil.rmtree(runtime / "venv")
    shutil.rmtree(pm)
    standalone_cli.mkdir()
    check_launch(overrides={"ELECTRON_RUN_AS_NODE": "1", "PYTHONPATH": "/invalid", "PYTHONHOME": "/invalid"},
                 ignore="1")
    shutil.rmtree(runtime / ".hermes")
    check_launch(overrides={"ELECTRON_RUN_AS_NODE": "1", "PYTHONPATH": "/invalid", "PYTHONHOME": "/invalid"},
                 ignore="1")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="0")

    # Round 10 wrapper regressions (P2-5, P3-2, P3-5, P3-6, P3-7, P3-8):
    # P2-5: Isolated home (HERMES_HOME unset + HERMES_DATA_DIR_SUFFIX) with live update
    # registers HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER.
    iso_suf_home = home / ".hermes-r10iso"
    (iso_suf_home / "hermes-agent/hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
    (iso_suf_home / "hermes-agent/hermes_cli/main.py").write_text("# marker\n")
    (iso_suf_home / "hermes-agent/hermes_cli/subcommands/gateway.py").write_text(real_gateway_py, encoding="utf-8")
    iso_upd = subprocess.Popen(["/usr/bin/python", "-c", "import time; time.sleep(10)"])
    try:
        (iso_suf_home / ".hermes-update-in-progress").write_text(f"{iso_upd.pid}\n{int(time.time())}\n")
        iso_env = {**wayland, "HERMES_DATA_DIR_SUFFIX": "-r10iso"}
        iso_env.pop("HERMES_HOME", None)
        check_launch(
            [url],
            iso_env,
            [url],
            expected_home=None,
            expected_deferred_wrapper=str(test_launcher),
        )
    finally:
        iso_upd.kill()
        iso_upd.wait()
    shutil.rmtree(iso_suf_home)

    # P3-2, P3-7, P3-8: Definitively incompatible legacy checkout forces IGNORE_EXISTING=1
    # even when HERMES_DESKTOP_IGNORE_EXISTING=0, and synthetic argparse edge cases evaluate accurately.
    (runtime / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(legacy_gateway_py, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="1")
    # P3-7: forwarded *names positional tracking (outer(ep, '--quiet', '--json') -> inner(p, boolean, value))
    p37_gw = (
        "def inner(p, boolean, value):\n"
        "    p.add_argument(boolean, action='store_true')\n"
        "    p.add_argument(value)\n"
        "def outer(p, *names):\n"
        "    inner(p, *names)\n"
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    outer(ep, '--quiet', '--json')\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(p37_gw, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="1")
    # P3-8a: for-loop target invalidation (`for ep in [gs.add_parser('migrate')]: ...`)
    p38_for = (
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    for ep in [gs.add_parser('migrate')]:\n"
        "        ep.add_argument('--json', action='store_true')\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(p38_for, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="1")
    # P3-8b: walrus reassignment invalidation
    p38_walrus = (
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    (ep := gs.add_parser('migrate')).add_argument('--json', action='store_true')\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(p38_walrus, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="1")
    # P3-8c: mutually exclusive group on ensure parser accepts bare --json
    p38_group = (
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    grp = ep.add_mutually_exclusive_group()\n"
        "    grp.add_argument('--json', action='store_true')\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(p38_group, encoding="utf-8")
    (runtime / ".hermes/bin").mkdir(parents=True, exist_ok=True)
    standalone_cli.write_text("#!/bin/sh\necho 'Hermes Agent 1.0.8'\n")
    standalone_cli.chmod(0o755)
    check_launch([url], wayland, [url], ignore=None)
    # P3-6 (wrapper): non-health probe (--print-runtime-command) that self-SIGTERMs reaps sleeping descendant.
    r10_wdesc = root / "r10-wdesc.pid"
    standalone_cli.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"--version\" ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\n"
        f"/usr/bin/python -I -c \"import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open({str(r10_wdesc)!r}, 'w').write(str(os.getpid())); time.sleep(10)\" >/dev/null 2>&1 &\n"
        "sleep 0.05\n"
        "kill -TERM $$\n"
    )
    standalone_cli.chmod(0o755)
    check_launch([url], wayland, [url], ignore=None)
    assert r10_wdesc.exists(), "R10 P3-6: wrapper non-health probe descendant pid file missing"
    w_dpid = int(r10_wdesc.read_text().strip())
    w_dead = False
    for _ in range(40):
        if not pid_alive(w_dpid):
            w_dead = True
            break
        time.sleep(0.025)
    assert w_dead, f"R10 P3-6: wrapper non-health self-SIGTERM probe leaked descendant {w_dpid}"
    # Round 11 wrapper regressions (P3-6, P3-7, P3-8):
    # R11 P3-6 & R12 P3-8: self-SIGTERM leader whose child keeps writing 1 byte every 10 ms settles quickly (<1.1s).
    r11_chatty_pid = root / "r11-chatty.pid"
    standalone_cli.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"--version\" ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\n"
        f"/usr/bin/python -I -u -c \"import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open({str(r11_chatty_pid)!r}, 'w').write(str(os.getpid()));\nfor _ in range(300):\n    sys.stdout.write('x')\n    sys.stdout.flush()\n    time.sleep(0.01)\n\" &\n"
        "sleep 0.05\n"
        "kill -TERM $$\n"
    )
    standalone_cli.chmod(0o755)
    t_chatty = time.monotonic()
    check_launch([url], wayland, [url], ignore=None)
    chatty_elapsed = time.monotonic() - t_chatty
    assert chatty_elapsed < 1.1, f"R11 P3-6: self-SIGTERM with chatty child waited {chatty_elapsed:.2f}s"
    c_dpid = int(r11_chatty_pid.read_text().strip())
    assert any(not pid_alive(c_dpid) or time.sleep(0.025) for _ in range(40)), f"R11 P3-6: chatty child leaked {c_dpid}"
    standalone_cli.write_text("#!/bin/sh\necho 'Hermes Agent 1.0.8'\n")
    standalone_cli.chmod(0o755)
    # R12 P3-4 (wrapper): historical launcher running `sleep 2 & exit 124` (stdout inherited)
    # fails immediately (NOT classified as timeout) and reaps its sleeper.
    r12_124_pid = root / "r12-hist-124.pid"
    (module / "_launchers.py").write_text("# marker\n")
    r12_hist_cli = home / ".local/bin/hermes"
    r12_hist_cli.parent.mkdir(parents=True, exist_ok=True)
    r12_hist_cli.write_text(
        "#!/bin/sh\n"
        f"/usr/bin/python -I -c \"import os, time; open({str(r12_124_pid)!r}, 'w').write(str(os.getpid())); time.sleep(5)\" &\n"
        "sleep 0.05\n"
        "exit 124\n"
    )
    r12_hist_cli.chmod(0o755)
    standalone_cli.unlink()
    t_r12_124 = time.monotonic()
    check_launch([url], {**wayland, "HERMES_PROBE_TIMEOUT_MS": "2500"}, [url], ignore="1")
    assert time.monotonic() - t_r12_124 < 1.2, "R12 P3-4: wrapper historical exit 124 with inherited stdout waited too long"
    r12_dpid = int(r12_124_pid.read_text().strip())
    assert any(not pid_alive(r12_dpid) or time.sleep(0.025) for _ in range(40)), f"R12 P3-4: historical exit 124 leaked sleeper {r12_dpid}"
    r12_hist_cli.unlink()
    (module / "_launchers.py").unlink()
    standalone_cli.write_text("#!/bin/sh\necho 'Hermes Agent 1.0.8'\n")
    standalone_cli.chmod(0o755)
    # R12 P3-2 (wrapper): live update marker with run: and started_at exports deferred handoff identity even when checkout lock is held.
    r12_git_dir = runtime / ".git"
    r12_git_dir.mkdir(exist_ok=True)
    r12_lock_f = (r12_git_dir / "hermes-update.lock").open("w")
    r12_upd = subprocess.Popen(["/usr/bin/python", "-c", "import time; time.sleep(10)"])
    r12_started = int(time.time())
    try:
        fcntl.flock(r12_lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        (home / ".hermes/.hermes-update-in-progress").write_text(f"{r12_upd.pid}\n{r12_started}\n\nrun:r12-run-B\n")
        subprocess.run(launch + [url], env={**env, **wayland}, cwd=home, check=True)
        r12_res = json.loads(output.read_text())
        assert r12_res["deferred_wrapper"] == str(test_launcher), r12_res
        assert r12_res["deferred_handoff_run_id"] == "r12-run-B", f"R12 P3-2: missing run id in {r12_res}"
        assert r12_res["deferred_handoff_started_at"] == str(r12_started), f"R12 P3-2: missing started_at in {r12_res}"
        output.unlink()
    finally:
        r12_upd.kill()
        r12_upd.wait()
        r12_lock_f.close()
        (home / ".hermes/.hermes-update-in-progress").unlink(missing_ok=True)
        shutil.rmtree(r12_git_dir, ignore_errors=True)
    # R12 P2-7 (wrapper): HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH=1 selects patched packaged app on compatible checkout
    # and propagates the env var; on incompatible legacy checkout with native bundle, selects native and strips the env var.
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(real_gateway_py, encoding="utf-8")
    shutil.copyfile(fallback, executable)
    executable.chmod(0o755)
    subprocess.run(launch + [url], env={**env, **wayland, "HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH": "1"}, cwd=home, check=True)
    r12_ou_ok = json.loads(output.read_text())
    assert r12_ou_ok["app"] == root.name and r12_ou_ok["open_updates"] == "1" and r12_ou_ok["ignore"] is None, f"R12 P2-7 compat failed: {r12_ou_ok}"
    output.unlink()
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(legacy_gateway_py, encoding="utf-8")
    r12_ou_leg_proc = subprocess.run(launch + [url], env={**env, **wayland, "HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH": "1"}, cwd=home, capture_output=True, text=True, check=True)
    r12_ou_leg = json.loads(output.read_text())
    assert r12_ou_leg["app"] == "linux-unpacked" and r12_ou_leg["open_updates"] is None, f"R12 P2-7 legacy-native failed: {r12_ou_leg}"
    assert "open Updates from the menu" in r12_ou_leg_proc.stderr, f"R13 P3-5: expected fallback explanation on stderr, got {r12_ou_leg_proc.stderr!r}"
    output.unlink()
    executable.unlink()
    # R13 P3-3 (wrapper): if update B clears mid-wrapper and compatibility fails (has_existing=0),
    # packaged Electron still receives B's observed run identity.
    r13_p33_upd = subprocess.Popen(["/usr/bin/python", "-c", "import time; time.sleep(10)"])
    r13_p33_started = int(time.time())
    try:
        r13_p33_marker = home / ".hermes/.hermes-update-in-progress"
        standalone_cli.write_text(
            "#!/bin/sh\n"
            f"if [ \"$1\" = \"--version\" ]; then printf '%s\\n%s\\n\\nrun:r13-cleared-B\\n' '{r13_p33_upd.pid}' '{r13_p33_started}' > {shlex.quote(str(r13_p33_marker))}; echo 'Hermes Agent 1.0.8'; exit 0; fi\n"
            "exit 1\n"
        )
        standalone_cli.chmod(0o755)
        r13_p33_src = test_launcher.read_text(encoding="utf-8")
        r13_p33_hook = (
            "def _resolve_final_exec(with_settings: bool, *, _rechecked: bool = False):\n"
            f"    Path({str(r13_p33_marker)!r}).unlink(missing_ok=True)\n"
        )
        r13_p33_launcher = root / "test-launcher-p33"
        r13_p33_launcher.write_text(
            r13_p33_src.replace("def _resolve_final_exec(with_settings: bool, *, _rechecked: bool = False):\n", r13_p33_hook, 1),
            encoding="utf-8",
        )
        r13_p33_launcher.chmod(0o755)
        (runtime / "hermes_cli/subcommands/gateway.py").write_text(legacy_gateway_py, encoding="utf-8")
        subprocess.run(["bash", str(r13_p33_launcher), url], env={**env, **wayland}, cwd=home, check=True)
        r13_p33_res = json.loads(output.read_text())
        assert r13_p33_res["ignore"] == "1" and r13_p33_res["deferred_handoff_run_id"] == "r13-cleared-B" and r13_p33_res["deferred_handoff_started_at"] == str(r13_p33_started), f"R13 P3-3 failed: {r13_p33_res}"
        output.unlink()
    finally:
        r13_p33_upd.kill()
        r13_p33_upd.wait()
        (home / ".hermes/.hermes-update-in-progress").unlink(missing_ok=True)
        standalone_cli.write_text("#!/bin/sh\necho 'Hermes Agent 1.0.8'\n")
        standalone_cli.chmod(0o755)
    # R12 P2-8 (wrapper): update marker published mid-compatibility-check inside _resolve_final_exec
    # recomputes packaged selection without settings and exports deferred wrapper env.
    r12_p28_upd = subprocess.Popen(["/usr/bin/python", "-c", "import time; time.sleep(10)"])
    try:
        r12_p28_src = test_launcher.read_text(encoding="utf-8")
        r12_p28_marker = str(home / ".hermes/.hermes-update-in-progress")
        r12_p28_hook = (
            "def check_packaged_compat(*, force_check: bool = False, target_root: Path | None = None) -> str:\n"
            f"    if force_check:\n"
            f"        Path({r12_p28_marker!r}).write_text('{r12_p28_upd.pid}\\n{int(time.time())}\\n\\nrun:r12-mid-compat\\n')\n"
        )
        assert "def check_packaged_compat(*, force_check: bool = False, target_root: Path | None = None) -> str:\n" in r12_p28_src
        r12_p28_launcher = root / "test-launcher-p28"
        r12_p28_launcher.write_text(
            r12_p28_src.replace("def check_packaged_compat(*, force_check: bool = False, target_root: Path | None = None) -> str:\n", r12_p28_hook, 1),
            encoding="utf-8",
        )
        r12_p28_launcher.chmod(0o755)
        shutil.copyfile(fallback, executable)
        executable.chmod(0o755)
        subprocess.run(["bash", str(r12_p28_launcher), "--", "doc.txt"], env={**env, **wayland}, cwd=home, check=True)
        r12_p28_res = json.loads(output.read_text())
        assert r12_p28_res["app"] == root.name, f"R12 P2-8 must defer to packaged app, got {r12_p28_res}"
        assert r12_p28_res["deferred_wrapper"] == str(r12_p28_launcher), r12_p28_res
        assert r12_p28_res["deferred_handoff_run_id"] == "r12-mid-compat", r12_p28_res
        assert r12_p28_res["ignore"] is None, r12_p28_res
        output.unlink()
    finally:
        r12_p28_upd.kill()
        r12_p28_upd.wait()
        (home / ".hermes/.hermes-update-in-progress").unlink(missing_ok=True)
        executable.unlink(missing_ok=True)
    # R12 P3-7 (wrapper): exact evaluation order for walrus bindings and lambda parameter shadowing.
    r12_p37_fail = (
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    mp = gs.add_parser('migrate')\n"
        "    opts = (mp.add_argument('--json', action='store_true'), (mp := ep))\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(r12_p37_fail, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="1")
    r12_p37_ok = (
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    mp = gs.add_parser('migrate')\n"
        "    opts = (ep.add_argument('--json', action='store_true'), (ep := mp))\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(r12_p37_ok, encoding="utf-8")
    check_launch([url], wayland, [url], ignore=None)
    r12_p37_lambda = (
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    f = lambda ep: ep.add_argument('--json', action='store_true')\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(r12_p37_lambda, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="1")
    # R13 P3-9: call receiver ownership must be snapshotted BEFORE argument evaluation,
    # and uncalled lambda bodies must not leak walrus bindings.
    r13_p39_recv = (
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    mp = gs.add_parser('migrate')\n"
        "    mp.add_argument('--json', action='store_true', default=(mp := ep))\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(r13_p39_recv, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="1")
    r13_p39_lam_leak = (
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    mp = gs.add_parser('migrate')\n"
        "    f = lambda: (mp := ep)\n"
        "    mp.add_argument('--json', action='store_true')\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(r13_p39_lam_leak, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="1")
    # R14 P3-5 & P3-6: unconsumed generator expression, walrus in later helper arg,
    # and walrus inside add_argument_group(...) must all be rejected.
    for r14_bad_ast in (
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    g = (ep.add_argument('--json', action='store_true') for _ in [1])\n",
        "def add(p, flag, _extra=None):\n"
        "    p.add_argument(flag, action='store_true')\n"
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    mp = gs.add_parser('migrate')\n"
        "    add(mp, '--json', (mp := ep))\n",
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    mp = gs.add_parser('migrate')\n"
        "    mp.add_argument_group((mp := ep)).add_argument('--json', action='store_true')\n",
    ):
        (runtime / "hermes_cli/subcommands/gateway.py").write_text(r14_bad_ast, encoding="utf-8")
        check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="1")
    # R15 P3-4 & P3-5: argument-group self-reassignment keeps valid pairs, while walrus
    # reassigning flag BEFORE flag arg is rejected and AFTER flag arg is accepted.
    r15_p34_ok = (
        "def add(p, flag):\n"
        "    p = p.add_argument_group('Output')\n"
        "    p.add_argument(flag, action='store_true')\n"
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    add(ep, '--json')\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(r15_p34_ok, encoding="utf-8")
    check_launch([url], wayland, [url], ignore=None)
    r15_p35_bad = (
        "def add(p, flag):\n"
        "    p.add_argument((flag := '--yaml') + '-output', flag, action='store_true')\n"
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    add(ep, '--json')\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(r15_p35_bad, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="1")
    r15_p35_ok = (
        "def add(p, flag):\n"
        "    p.add_argument(flag, (flag := '--yaml'), action='store_true')\n"
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    add(ep, '--json')\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(r15_p35_ok, encoding="utf-8")
    check_launch([url], wayland, [url], ignore=None)
    # R14 P2-5 & R15 P2-7/P3-6: Restore native executable FIRST with a positive control proving
    # plain launch selects native, then verify EVERY explicit override form selects packaged app!
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(real_gateway_py, encoding="utf-8")
    shutil.copyfile(fallback, executable)
    executable.chmod(0o755)
    try:
        ctrl_native = check_launch([url], wayland, ["--ozone-platform=wayland", url], ignore=None)
        assert ctrl_native == executable.parent.name, f"R15 P3-6 positive control must select native build, got {ctrl_native}"
        r14_ov_root = root / "r14-override-root"
        (r14_ov_root / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (r14_ov_root / "hermes_cli/main.py").write_text("# compat\n", encoding="utf-8")
        (r14_ov_root / "hermes_cli/subcommands/gateway.py").write_text(real_gateway_py, encoding="utf-8")
        r14_ov_lock = r14_ov_root / ".hermes-update.lock"
        with r14_ov_lock.open("w") as ov_lf:
            fcntl.flock(ov_lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            ov_app = check_launch(
                [url], {**wayland, "HERMES_DESKTOP_HERMES_ROOT": str(r14_ov_root)}, [url],
                gpu=None, ignore=None, expected_root=str(r14_ov_root), expected_deferred_wrapper=str(test_launcher),
            )
            assert ov_app == root.name, f"R14 P2-5: locked override root must launch packaged app, got {ov_app}"
        r14_ov_lock.unlink(missing_ok=True)
        ov_app_free = check_launch(
            [url], {**wayland, "HERMES_DESKTOP_HERMES_ROOT": str(r14_ov_root)}, [url],
            ignore=None, expected_root=str(r14_ov_root),
        )
        assert ov_app_free == root.name, f"R14 P2-5: active HERMES_DESKTOP_HERMES_ROOT must select packaged app, got {ov_app_free}"
        # R15 P2-7: Legacy canonical CLI + compatible _ROOT override MUST still select packaged (never native!) and NOT set ignore=1.
        (runtime / "hermes_cli/subcommands/gateway.py").write_text(
            "def register(subparsers):\n    gp = subparsers.add_parser('gateway')\n    gp.add_subparsers(dest='gateway_command').add_parser('status')\n",
            encoding="utf-8",
        )
        ov_legacy_canon = check_launch(
            [url], {**wayland, "HERMES_DESKTOP_HERMES_ROOT": str(r14_ov_root)}, [url],
            gpu=None, ignore=None, expected_root=str(r14_ov_root),
        )
        assert ov_legacy_canon == root.name, f"R15 P2-7: legacy canonical CLI + compatible _ROOT must select packaged, got {ov_legacy_canon}"
        (runtime / "hermes_cli/subcommands/gateway.py").write_text(real_gateway_py, encoding="utf-8")
        # R15 P2-7: _ROOT ending in a trailing space must NOT be stripped before lock checking.
        r15_space_root = root / "r15-space-root "
        r15_space_root.mkdir(exist_ok=True)
        r15_space_lock = r15_space_root / ".hermes-update.lock"
        with r15_space_lock.open("w") as sp_lf:
            fcntl.flock(sp_lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            sp_app = check_launch(
                [url], {**wayland, "HERMES_DESKTOP_HERMES_ROOT": str(r15_space_root)}, [url],
                gpu=None, ignore=None, expected_root=str(r15_space_root), expected_deferred_wrapper=str(test_launcher),
            )
            assert sp_app == root.name, f"R15 P2-7: trailing-space _ROOT lock check must detect held lock, got {sp_app}"
        r15_space_lock.unlink(missing_ok=True)
        # R15 P2-7 / R16 P2-3: HERMES_DESKTOP_HERMES pointing at a held checkout while canonical CLI is compatible + native exists MUST select packaged (never native!) AND propagate HERMES_DESKTOP_CLI_CHECKOUT_ROOT.
        r15_cli_co = root / "r15-cli-override-co"
        (r15_cli_co / ".hermes/bin").mkdir(parents=True, exist_ok=True)
        r15_cli_bin = r15_cli_co / ".hermes/bin/hermes"
        r15_cli_bin.write_text("#!/bin/sh\necho 'Hermes Agent 1.0.8'\n", encoding="utf-8")
        r15_cli_bin.chmod(0o755)
        r15_cli_lock = r15_cli_co / ".hermes-update.lock"
        r16_cli_env_out = root / "r16-cli-env.json"
        orig_fb_r16 = fallback.read_text()
        with r15_cli_lock.open("w") as cl_lf:
            fcntl.flock(cl_lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            cli_ov_app = check_launch(
                [url], {**wayland, "HERMES_DESKTOP_HERMES": str(r15_cli_bin)}, [url],
                gpu=None, ignore=None, expected_deferred_wrapper=str(test_launcher),
            )
            assert cli_ov_app == root.name, f"R15 P2-7: HERMES_DESKTOP_HERMES on held checkout must select packaged, got {cli_ov_app}"
            fallback.write_text(
                "#!/usr/bin/python3\nimport json, os\n"
                f"open({str(r16_cli_env_out)!r}, 'w').write(json.dumps({{'cli_root': os.environ.get('HERMES_DESKTOP_CLI_CHECKOUT_ROOT')}}))\n"
            )
            fallback.chmod(0o755)
            try:
                subprocess.run(
                    launch + [url],
                    env={**env, **wayland, "HERMES_DESKTOP_HERMES": str(r15_cli_bin)},
                    cwd=home,
                    check=True,
                )
                assert json.loads(r16_cli_env_out.read_text())["cli_root"] == str(r15_cli_co), "R16 P2-3: wrapper must propagate HERMES_DESKTOP_CLI_CHECKOUT_ROOT"
            finally:
                fallback.write_text(orig_fb_r16)
                fallback.chmod(0o755)
                r16_cli_env_out.unlink(missing_ok=True)
        r15_cli_lock.unlink(missing_ok=True)
    finally:
        (runtime / "hermes_cli/subcommands/gateway.py").write_text(real_gateway_py, encoding="utf-8")
        executable.unlink(missing_ok=True)

    # R16 P2-2 & R17 P2-3 / P3-5 / P3-7: Broken canonical staged_cli + working published ~/.local/bin/hermes
    # pointing at checkout B (with real installation launcher) MUST NOT auto-inject HERMES_DESKTOP_IGNORE_EXISTING=1,
    # MUST export HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT, MUST detect held lock on B even when main.py is missing,
    # and HERMES_DESKTOP_PREDICT_SELECTION must report 'packaged' (not 'legacy-native') when staged_cli is broken.
    r16_pub_b = root / "r16-published-b"
    (r16_pub_b / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
    (r16_pub_b / ".hermes/bin").mkdir(parents=True, exist_ok=True)
    (r16_pub_b / "hermes_cli/main.py").write_text("# stub\n", encoding="utf-8")
    (r16_pub_b / "hermes_cli/subcommands/gateway.py").write_text(real_gateway_py, encoding="utf-8")
    r16_pub_b_cli = r16_pub_b / ".hermes/bin/hermes"
    r16_pub_b_cli.write_text(f"#!/bin/sh\n[ -f {shlex.quote(str(r16_pub_b / 'hermes_cli/main.py'))} ] || exit 1\necho 'Hermes Agent 1.0.8'\necho 'Install directory: {r16_pub_b}'\n", encoding="utf-8")
    r16_pub_b_cli.chmod(0o755)
    r16_local_bin = home / ".local/bin"
    r16_local_bin.mkdir(parents=True, exist_ok=True)
    r16_pub_shim = r16_local_bin / "hermes"
    # R18 P2-6: Use exact upstream shell forwarder (`exec /B/.hermes/bin/hermes "$@"`) so
    # lock detection when B's main.py is transiently absent proves static forwarder inspection.
    r16_pub_shim.write_text(f"#!/bin/sh\nexec {shlex.quote(str(r16_pub_b_cli))} \"$@\"\n", encoding="utf-8")
    r16_pub_shim.chmod(0o755)
    orig_staged_text = standalone_cli.read_text() if standalone_cli.exists() else None
    standalone_cli.parent.mkdir(parents=True, exist_ok=True)
    standalone_cli.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    standalone_cli.chmod(0o755)
    try:
        pub_app = check_launch([url], wayland, [url], gpu=None, ignore=None)
        assert pub_app == root.name, f"R16 P2-2: broken canonical + working published B must launch packaged without IGNORE_EXISTING=1, got {pub_app}"
        # R17 P3-5: Even if canonical has a native binary + legacy parser, broken staged_cli -> predict packaged!
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
        (runtime / "hermes_cli/subcommands/gateway.py").write_text(
            "def register(sp):\n    gp = sp.add_parser('gateway')\n    gp.add_subparsers(dest='gateway_command').add_parser('status')\n",
            encoding="utf-8",
        )
        pred_broken = subprocess.check_output(
            [str(test_launcher)],
            env={**env, **wayland, "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
            text=True,
        ).strip()
        assert pred_broken == "packaged", f"R17 P3-5: broken canonical staged_cli must predict packaged (not legacy-native), got {pred_broken!r}"
        (runtime / "hermes_cli/subcommands/gateway.py").write_text(real_gateway_py, encoding="utf-8")
        executable.unlink(missing_ok=True)
        # R17 P2-3: Held published B exports HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT even if main.py is transiently absent!
        r16_pub_lock = r16_pub_b / ".hermes-update.lock"
        (r16_pub_b / "hermes_cli/main.py").unlink()
        r17_pub_env_out = root / "r17-pub-env.json"
        orig_fb_r17 = fallback.read_text()
        fallback.write_text(
            "#!/usr/bin/python3\nimport json, os\n"
            f"open({str(r17_pub_env_out)!r}, 'w').write(json.dumps({{'pub_root': os.environ.get('HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT'), 'ignore': os.environ.get('HERMES_DESKTOP_IGNORE_EXISTING'), 'defer': os.environ.get('HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER')}}))\n"
        )
        fallback.chmod(0o755)
        try:
            with r16_pub_lock.open("w") as pub_lf:
                fcntl.flock(pub_lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                subprocess.run(launch + [url], env={**env, **wayland}, cwd=home, check=True)
            got_pub = json.loads(r17_pub_env_out.read_text())
            assert got_pub["pub_root"] == str(r16_pub_b.resolve()) and got_pub["ignore"] is None and got_pub["defer"] == str(test_launcher), f"R17 P2-3: held published B without main.py must propagate HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT without IGNORE_EXISTING=1: {got_pub}"
        finally:
            fallback.write_text(orig_fb_r17)
            fallback.chmod(0o755)
            r17_pub_env_out.unlink(missing_ok=True)
            (r16_pub_b / "hermes_cli/main.py").write_text("# stub\n", encoding="utf-8")
        r16_pub_lock.unlink(missing_ok=True)
    finally:
        r16_pub_shim.unlink(missing_ok=True)
        if orig_staged_text is None:
            standalone_cli.unlink(missing_ok=True)
        else:
            standalone_cli.write_text(orig_staged_text, encoding="utf-8")
            standalone_cli.chmod(0o755)

    # R16 P3-3 & R17 P3-6: All 9 parser ownership counterexamples verified via HERMES_DESKTOP_CHECK_COMPAT_ROOT.
    r16_parser_cases = [
        ("group_rebind", "def add(p, flag):\n    p = p.add_argument_group('Output')\n    p.add_argument(flag, action='store_true')\n", "ok"),
        ("flag_walrus_overwrite", "def add(p, flag):\n    p.add_argument((flag := '--yaml') + '-output', flag, action='store_true')\n", "fail"),
        ("recv_walrus_rebind", "def add(p, flag):\n    p.add_argument((p := '--yaml'), flag, action='store_true')\n", "ok"),
        ("flag_alias", "def add(p, flag):\n    alias = flag\n    p.add_argument(alias, action='store_true')\n", "ok"),
        ("flag_augassign", "def add(p, flag):\n    flag += '-output'\n    p.add_argument(flag, '--json-pretty', action='store_true')\n", "fail"),
        ("nested_walrus_alias", "def add(p, flag):\n    other = (alias := flag)\n    p.add_argument(other, action='store_true')\n", "ok"),
        ("chained_group_rebind", "def add(p, flag):\n    p.add_argument_group((p := 'Output')).add_argument(flag, action='store_true')\n", "ok"),
        ("literal_flag_alias", "def add(p, flag):\n    option = '--json'\n    p.add_argument(option, action='store_true')\n", "ok"),
        ("literal_flag_overwritten", "def add(p, flag):\n    option = '--json'\n    p.add_argument((option := '--other'), option, action='store_true')\n", "fail"),
        ("tuple_unpack_literal", "def add(p, flag):\n    short, option = '-j', '--json'\n    p.add_argument(short, option, action='store_true')\n", "ok"),
        ("mutated_flag_list", "def add(p, flag):\n    flags = ['--json']\n    flags[0] = '--yaml'\n    p.add_argument(*flags, action='store_true')\n", "fail"),
        ("aliased_mutated_list", "def add(p, flag):\n    flags = ['--json']\n    alias = flags\n    alias[0] = '--text'\n    p.add_argument(*flags, action='store_true')\n", "fail"),
        ("nested_subscr_unpack", "def add(p, flag):\n    flags = ['--json']\n    flags[0], other = '--text', '--json'\n    p.add_argument(*flags, action='store_true')\n", "fail"),
        ("append_keeps_existing_json", "def add(p, flag):\n    flags = ['--json']\n    flags.append('-j')\n    p.add_argument(flags[0], action='store_true')\n", "ok"),
        ("simultaneous_pair_unpack", "def add(p, flag):\n    p2, option = p, flag\n    p2.add_argument(option, action='store_true')\n", "ok"),
    ]
    for case_name, helper_body, expected_verdict in r16_parser_cases:
        cdir = root / f"r16-parser-{case_name}"
        (cdir / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (cdir / "hermes_cli/subcommands/gateway.py").write_text(
            helper_body
            + "def register(subparsers):\n"
            + "    gp = subparsers.add_parser('gateway')\n"
            + "    gs = gp.add_subparsers(dest='gateway_command')\n"
            + "    ep = gs.add_parser('ensure')\n"
            + "    add(ep, '--json')\n",
            encoding="utf-8",
        )
        got_verdict = subprocess.check_output(
            [str(test_launcher)],
            env={**env, "HERMES_DESKTOP_CHECK_COMPAT_ROOT": str(cdir)},
            text=True,
        ).strip()
        assert got_verdict == expected_verdict, f"R16 P3-3 ({case_name}): expected {expected_verdict!r}, got {got_verdict!r}"

    # R19 P2-10: First published launcher timing out (even targeting a legacy checkout)
    # must NOT hide a healthy second published launcher at $HERMES_HOME/bin/hermes!
    r19_pub_home = root / "r19-pub-home"
    r19_pub_legacy = root / "r19-pub-legacy"
    r19_pub_good = root / "r19-pub-good"
    (r19_pub_home / ".local/bin").mkdir(parents=True, exist_ok=True)
    (r19_pub_home / ".hermes/bin").mkdir(parents=True, exist_ok=True)
    (r19_pub_legacy / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
    (r19_pub_legacy / ".hermes/bin").mkdir(parents=True, exist_ok=True)
    (r19_pub_legacy / "hermes_cli/main.py").write_text("# legacy\n", encoding="utf-8")
    (r19_pub_legacy / "hermes_cli/subcommands/gateway.py").write_text(
        "def register(sp):\n    g = sp.add_parser('gateway')\n    g.add_subparsers(dest='gateway_command').add_parser('status')\n",
        encoding="utf-8",
    )
    (r19_pub_legacy / ".hermes/bin/hermes").write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
    (r19_pub_legacy / ".hermes/bin/hermes").chmod(0o755)
    (r19_pub_home / ".local/bin/hermes").write_text(
        f'#!/bin/sh\nexec {shlex.join([str(r19_pub_legacy / ".hermes/bin/hermes")])} "$@"\n',
        encoding="utf-8",
    )
    (r19_pub_home / ".local/bin/hermes").chmod(0o755)
    (r19_pub_good / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
    (r19_pub_good / ".hermes/bin").mkdir(parents=True, exist_ok=True)
    (r19_pub_good / "hermes_cli/main.py").write_text("# good\n", encoding="utf-8")
    (r19_pub_good / "hermes_cli/subcommands/gateway.py").write_text(
        "def register(sp):\n    g = sp.add_parser('gateway')\n    s = g.add_subparsers(dest='gateway_command')\n    s.add_parser('ensure').add_argument('--json', action='store_true')\n",
        encoding="utf-8",
    )
    (r19_pub_good / ".hermes/bin/hermes").write_text(
        f"#!/bin/sh\necho 'Hermes Agent 1.0.8'\necho 'Install directory: {r19_pub_good}'\n",
        encoding="utf-8",
    )
    (r19_pub_good / ".hermes/bin/hermes").chmod(0o755)
    (r19_pub_home / ".hermes/bin/hermes").write_text(
        f'#!/bin/sh\nexec {shlex.join([str(r19_pub_good / ".hermes/bin/hermes")])} "$@"\n',
        encoding="utf-8",
    )
    (r19_pub_home / ".hermes/bin/hermes").chmod(0o755)
    r19_pub_env_out = root / "r19-pub-env.json"
    orig_pkg_pub = fallback.read_text()
    fallback.write_text(
        "#!/usr/bin/python3\nimport json, os\n"
        f"open({str(r19_pub_env_out)!r}, 'w').write(json.dumps({{'ignore': os.environ.get('HERMES_DESKTOP_IGNORE_EXISTING'), 'pub': os.environ.get('HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT'), 'compat': os.environ.get('HERMES_DESKTOP_COMPAT_WRAPPER')}}))\n"
    )
    fallback.chmod(0o755)
    try:
        subprocess.run(
            [str(test_launcher)],
            env={
                "PATH": env["PATH"],
                "HOME": str(r19_pub_home),
                "HERMES_PROBE_TIMEOUT_MS": "120",
            },
            check=True,
        )
        r19_pub_seen = json.loads(r19_pub_env_out.read_text())
        assert r19_pub_seen["ignore"] is None, f"R19 P2-10: timed-out first launcher must not suppress healthy second launcher: {r19_pub_seen}"
        assert r19_pub_seen["pub"] == str(r19_pub_good.resolve()), f"R19 P2-10: must select healthy second launcher root: {r19_pub_seen}"
        assert r19_pub_seen["compat"] == str(test_launcher), f"R19 P3-18: packaged launch must export HERMES_DESKTOP_COMPAT_WRAPPER: {r19_pub_seen}"
    finally:
        fallback.write_text(orig_pkg_pub)
        fallback.chmod(0o755)

    # ── Round 20 wrapper behavioral regressions (P2-9, P2-11, P2-13, P3-1, P3-2) ──
    # R20 P3-2: AST mutable alias regressions (+=, walrus :=, read-only subscript index d[flags[0]] = 1).
    for case_name, src, expected_verdict in (
        (
            "r20-augassign-alias-neg-idx",
            "def register(sp):\n"
            "    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n"
            "    flags = ['--json']\n"
            "    alias = flags\n"
            "    alias += ['--yaml']\n"
            "    ep.add_argument(flags[-1], action='store_true')\n",
            "fail",
        ),
        (
            "r20-augassign-alias-pos-idx",
            "def register(sp):\n"
            "    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n"
            "    flags = ['--json']\n"
            "    alias = flags\n"
            "    alias += ['--yaml']\n"
            "    ep.add_argument(flags[0], action='store_true')\n",
            "ok",
        ),
        (
            "r20-walrus-alias-mutation",
            "def register(sp):\n"
            "    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n"
            "    flags = ['--json']\n"
            "    (alias := flags)\n"
            "    alias[0] = '--yaml'\n"
            "    ep.add_argument(*flags, action='store_true')\n",
            "fail",
        ),
        (
            "r20-subscript-index-read-only",
            "def register(sp):\n"
            "    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n"
            "    flags = ['--json']\n"
            "    d = {}\n"
            "    d[flags[0]] = 1\n"
            "    ep.add_argument(*flags, action='store_true')\n",
            "ok",
        ),
    ):
        cdir = root / case_name
        (cdir / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (cdir / "hermes_cli/subcommands/gateway.py").write_text(src, encoding="utf-8")
        got_verdict = subprocess.check_output(
            [str(test_launcher)],
            env={**env, "HERMES_DESKTOP_CHECK_COMPAT_ROOT": str(cdir)},
            text=True,
        ).strip()
        assert got_verdict == expected_verdict, f"R20 P3-2 ({case_name}): expected {expected_verdict!r}, got {got_verdict!r}"

    # R20 P2-9: Wrapper rejects A/.hermes/bin/hermes -> B/hermes (both symlink and shell forwarder)
    # without executing B/hermes.
    r20_p9_home = root / "r20-p9-wrap-home"
    r20_p9_a = r20_p9_home / ".hermes/hermes-agent"
    r20_p9_b = root / "r20-p9-wrap-b"
    r20_p9_b_ran = root / "r20-p9-wrap-b-ran"
    (r20_p9_a / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
    (r20_p9_a / ".hermes/bin").mkdir(parents=True, exist_ok=True)
    (r20_p9_a / "hermes_cli/main.py").write_text("# A\n", encoding="utf-8")
    (r20_p9_a / "hermes_cli/subcommands/gateway.py").write_text(
        "def r(sp):\n    sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure').add_argument('--json', action='store_true')\n",
        encoding="utf-8",
    )
    (r20_p9_b / "hermes_cli").mkdir(parents=True, exist_ok=True)
    (r20_p9_b / "hermes_cli/main.py").write_text("# B\n", encoding="utf-8")
    r20_p9_b_bin = r20_p9_b / "hermes"
    r20_p9_b_bin.write_text(
        f"#!/usr/bin/env python3\nfrom pathlib import Path\nPath({str(r20_p9_b_ran)!r}).write_text('ran')\nprint('Hermes Agent 1.0.8')\n",
        encoding="utf-8",
    )
    r20_p9_b_bin.chmod(0o755)
    r20_p9_a_staged = r20_p9_a / ".hermes/bin/hermes"
    r20_p9_a_staged.symlink_to(r20_p9_b_bin)
    r20_p9_out = root / "r20-p9-out.json"
    orig_pkg_r20 = fallback.read_text()
    fallback.write_text(
        "#!/usr/bin/python3\nimport json, os\n"
        f"open({str(r20_p9_out)!r}, 'w').write(json.dumps({{'ignore': os.environ.get('HERMES_DESKTOP_IGNORE_EXISTING'), 'pub': os.environ.get('HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT'), 'defer': os.environ.get('HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER')}}))\n"
    )
    fallback.chmod(0o755)
    try:
        subprocess.run([str(test_launcher)], env={"PATH": env["PATH"], "HOME": str(r20_p9_home)}, check=True)
        assert not r20_p9_b_ran.exists(), "R20 P2-9: wrapper must reject symlink A/.hermes/bin/hermes -> B/hermes without executing B"
        assert json.loads(r20_p9_out.read_text())["ignore"] == "1", "R20 P2-9: rejected cross-checkout A must emit ignore=1"
        r20_p9_a_staged.unlink()
        r20_p9_a_staged.write_text(f'#!/bin/sh\nexec {shlex.join([str(r20_p9_b_bin)])} "$@"\n', encoding="utf-8")
        r20_p9_a_staged.chmod(0o755)
        subprocess.run([str(test_launcher)], env={"PATH": env["PATH"], "HOME": str(r20_p9_home)}, check=True)
        assert not r20_p9_b_ran.exists(), "R20 P2-9: wrapper must reject forwarder A/.hermes/bin/hermes -> B/hermes without executing B"

        # R20 P2-13: Legacy canonical checkout with NO native binary must still discover a compatible published checkout B.
        r20_p13_home = root / "r20-p13-home"
        r20_p13_canon = r20_p13_home / ".hermes/hermes-agent"
        r20_p13_pub = root / "r20-p13-pub-b"
        (r20_p13_home / ".local/bin").mkdir(parents=True, exist_ok=True)
        (r20_p13_canon / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (r20_p13_canon / ".hermes/bin").mkdir(parents=True, exist_ok=True)
        (r20_p13_canon / "hermes_cli/main.py").write_text("# legacy canon\n", encoding="utf-8")
        (r20_p13_canon / "hermes_cli/subcommands/gateway.py").write_text(
            "def r(sp):\n    sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('status')\n",
            encoding="utf-8",
        )
        (r20_p13_canon / ".hermes/bin/hermes").write_text(
            f"#!/bin/sh\necho 'Hermes Agent 0.23.0'\necho 'Install directory: {r20_p13_canon}'\n",
            encoding="utf-8",
        )
        (r20_p13_canon / ".hermes/bin/hermes").chmod(0o755)
        (r20_p13_pub / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (r20_p13_pub / ".hermes/bin").mkdir(parents=True, exist_ok=True)
        (r20_p13_pub / "hermes_cli/main.py").write_text("# good pub\n", encoding="utf-8")
        (r20_p13_pub / "hermes_cli/subcommands/gateway.py").write_text(
            "def r(sp):\n    sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure').add_argument('--json', action='store_true')\n",
            encoding="utf-8",
        )
        (r20_p13_pub / ".hermes/bin/hermes").write_text(
            f"#!/bin/sh\necho 'Hermes Agent 1.0.8'\necho 'Install directory: {r20_p13_pub}'\n",
            encoding="utf-8",
        )
        (r20_p13_pub / ".hermes/bin/hermes").chmod(0o755)
        (r20_p13_home / ".local/bin/hermes").write_text(
            f'#!/bin/sh\nexec {shlex.join([str(r20_p13_pub / ".hermes/bin/hermes")])} "$@"\n',
            encoding="utf-8",
        )
        (r20_p13_home / ".local/bin/hermes").chmod(0o755)
        subprocess.run([str(test_launcher)], env={"PATH": env["PATH"], "HOME": str(r20_p13_home)}, check=True)
        p13_seen = json.loads(r20_p9_out.read_text())
        assert p13_seen["ignore"] is None and p13_seen["pub"] == str(r20_p13_pub.resolve()), f"R20 P2-13: legacy canonical without native app must discover compatible published B, got {p13_seen}"

        # R20 P2-11: Retargeting staged launcher A -> locked B during store_py committed_venv probe
        # must switch wrapper to packaged + deferred relaunch (NOT launch native binary).
        r20_p11_home = root / "r20-p11-home"
        r20_p11_a = r20_p11_home / ".hermes/hermes-agent"
        r20_p11_b = root / "r20-p11-b"
        r20_p11_native_ran = root / "r20-p11-native-ran"
        (r20_p11_a / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (r20_p11_a / ".hermes/bin").mkdir(parents=True, exist_ok=True)
        (r20_p11_a / "pm").mkdir(parents=True, exist_ok=True)
        (r20_p11_a / "apps/desktop/release/linux-unpacked").mkdir(parents=True, exist_ok=True)
        (r20_p11_b / ".hermes/bin").mkdir(parents=True, exist_ok=True)
        (r20_p11_b / "hermes_cli").mkdir(parents=True, exist_ok=True)
        (r20_p11_b / "hermes_cli/main.py").write_text("# B\n", encoding="utf-8")
        (r20_p11_b / ".hermes/bin/hermes").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        (r20_p11_b / ".hermes/bin/hermes").chmod(0o755)
        r20_p11_native = r20_p11_a / "apps/desktop/release/linux-unpacked/Hermes"
        r20_p11_native.write_text(f"#!/bin/sh\ntouch {shlex.join([str(r20_p11_native_ran)])}\n", encoding="utf-8")
        r20_p11_native.chmod(0o755)
        (r20_p11_a / "hermes_cli/main.py").write_text("# A\n", encoding="utf-8")
        (r20_p11_a / "hermes_cli/subcommands/gateway.py").write_text(
            "def r(sp):\n    sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure').add_argument('--json', action='store_true')\n",
            encoding="utf-8",
        )
        r20_p11_a_staged = r20_p11_a / ".hermes/bin/hermes"
        r20_p11_fake_store_py = root / "r20-p11-store-py"
        r20_p11_fake_store_py.write_text(
            f"#!/bin/sh\n"
            f"rm -f {shlex.join([str(r20_p11_a_staged)])}\n"
            f"ln -s {shlex.join([str(r20_p11_b / '.hermes/bin/hermes')])} {shlex.join([str(r20_p11_a_staged)])}\n"
            f"exit 0\n",
            encoding="utf-8",
        )
        r20_p11_fake_store_py.chmod(0o755)
        r20_p11_a_staged.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"--print-runtime-command\" ]; then\n"
            f"  printf '%s\\n' {shlex.join([json.dumps([str(r20_p11_fake_store_py)])])}\n"
            "  exit 0\n"
            "fi\n"
            "echo 'Hermes Agent 1.0.8'\n"
            f"echo 'Install directory: {r20_p11_a}'\n",
            encoding="utf-8",
        )
        r20_p11_a_staged.chmod(0o755)
        r20_p11_lock_fd = os.open(str(r20_p11_b / ".hermes-update.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(r20_p11_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            subprocess.run([str(test_launcher)], env={"PATH": env["PATH"], "HOME": str(r20_p11_home)}, check=True)
            p11_seen = json.loads(r20_p9_out.read_text())
            assert not r20_p11_native_ran.exists(), "R20 P2-11: retarget to locked B during store_py probe must NOT launch native app"
            assert p11_seen["defer"] == str(test_launcher), f"R20 P2-11: must switch to packaged with deferred relaunch, got {p11_seen}"
        finally:
            os.close(r20_p11_lock_fd)

        # R20 P3-1 (wrapper): SIGTERM to wrapper during HERMES_DESKTOP_PREDICT_SELECTION=1 kills active probe process group.
        r20_p31_w_home = root / "r20-p31-w-home"
        r20_p31_w_rt = r20_p31_w_home / ".hermes/hermes-agent"
        r20_p31_w_pidf = root / "r20-p31-w-child-pid"
        (r20_p31_w_rt / "hermes_cli").mkdir(parents=True, exist_ok=True)
        (r20_p31_w_rt / ".hermes/bin").mkdir(parents=True, exist_ok=True)
        (r20_p31_w_rt / "hermes_cli/main.py").write_text("# A\n", encoding="utf-8")
        (r20_p31_w_rt / ".hermes/bin/hermes").write_text(
            f"#!/bin/sh\ntrap '' TERM\necho $$ > {shlex.join([str(r20_p31_w_pidf)])}\nsleep 10\n",
            encoding="utf-8",
        )
        (r20_p31_w_rt / ".hermes/bin/hermes").chmod(0o755)
        w_proc = subprocess.Popen(
            [str(test_launcher)],
            env={
                "PATH": env["PATH"],
                "HOME": str(r20_p31_w_home),
                "HERMES_DESKTOP_PREDICT_SELECTION": "1",
                "HERMES_PROBE_TIMEOUT_MS": "10000",
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            for _ in range(50):
                if r20_p31_w_pidf.is_file() and r20_p31_w_pidf.read_text().strip():
                    break
                time.sleep(0.02)
            assert r20_p31_w_pidf.is_file(), "R20 P3-1: wrapper probe did not start"
            w_child_pid = int(r20_p31_w_pidf.read_text().strip())
            w_proc.terminate()
            w_proc.wait(timeout=2.0)
            dead = False
            for _ in range(30):
                if not pid_alive(w_child_pid):
                    dead = True
                    break
                time.sleep(0.02)
            assert dead, f"R20 P3-1: wrapper SIGTERM must SIGKILL active probe child pid {w_child_pid}"
        finally:
            if w_proc.poll() is None:
                w_proc.kill()
                w_proc.wait()
    finally:
        fallback.write_text(orig_pkg_r20)
        fallback.chmod(0o755)
    # R14 P3-1 & P3-8: Inheriting run-A/1000 and observing live marker with started_at=2000 (no runId)
    # must replace the handoff identity atomically (clearing stale run-A), and count progresses 1->2->3->stop.
    r14_m_bg = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    r14_m_path = home / ".hermes/.hermes-update-in-progress"
    r14_now = int(time.time())
    try:
        r14_m_path.write_text(f"{r14_m_bg.pid}\n{r14_now}\n")
        r14_env_out = root / "r14-handoff-env.json"
        orig_pkg_text = fallback.read_text()
        fallback.write_text(
            "#!/usr/bin/python3\nimport json, os, sys\n"
            f"open({str(r14_env_out)!r}, 'w').write(json.dumps({{'run': os.environ.get('HERMES_DESKTOP_DEFERRED_HANDOFF_RUN_ID'), 'started': os.environ.get('HERMES_DESKTOP_DEFERRED_HANDOFF_STARTED_AT'), 'cnt': os.environ.get('HERMES_DESKTOP_DEFERRED_RELAUNCH_COUNT')}}))\n"
        )
        fallback.chmod(0o755)
        try:
            subprocess.run(
                launch + ["--hermes-bundle-swap-relaunched", url],
                env={
                    **env, **wayland,
                    "HERMES_DESKTOP_DEFERRED_HANDOFF_RUN_ID": "run-A",
                    "HERMES_DESKTOP_DEFERRED_HANDOFF_STARTED_AT": "1000",
                    "HERMES_DESKTOP_DEFERRED_RELAUNCH_COUNT": "1",
                },
                cwd=home,
                check=True,
            )
            got_ho = json.loads(r14_env_out.read_text())
            assert got_ho["run"] is None and got_ho["started"] == str(r14_now), f"R14 P3-1 mixed handoff identity: {got_ho}"
            assert got_ho["cnt"] == "2", f"R14 P3-8 deferred relaunch count must progress 1->2: {got_ho}"
            # At cap (count == 3), wrapper must NOT re-arm deferred wrapper env.
            subprocess.run(
                launch + ["--hermes-bundle-swap-relaunched", url],
                env={**env, **wayland, "HERMES_DESKTOP_DEFERRED_RELAUNCH_COUNT": "3"},
                cwd=home,
                check=True,
            )
            got_cap = json.loads(r14_env_out.read_text())
            assert got_cap["cnt"] is None, f"R14 P3-8 deferred relaunch must stop at cap 3: {got_cap}"
        finally:
            fallback.write_text(orig_pkg_text)
            fallback.chmod(0o755)
            r14_env_out.unlink(missing_ok=True)
    finally:
        r14_m_bg.kill()
        r14_m_bg.wait()
        r14_m_path.unlink(missing_ok=True)
    # R11 P3-7: negative vararg indexing `names[-1]` in helper accepted when `--json` is last.
    r11_p37 = (
        "def add(p, *names):\n"
        "    p.add_argument(names[-1], action='store_true')\n"
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    add(ep, '--quiet', '--json')\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(r11_p37, encoding="utf-8")
    check_launch([url], wayland, [url], ignore=None)
    # R11 P3-8a: comprehension shadowing `ep` with migrate parser must be rejected.
    r11_p38_comp = (
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    mp = gs.add_parser('migrate')\n"
        "    opts = [ep.add_argument('--json', action='store_true') for ep in (mp,)]\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(r11_p38_comp, encoding="utf-8")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, [url], ignore="1")
    # R11 P3-8b: `except Exception as ep` after legitimate `ep.add_argument('--json')` in try body must be accepted.
    r11_p38_except = (
        "def register(subparsers):\n"
        "    gp = subparsers.add_parser('gateway')\n"
        "    gs = gp.add_subparsers(dest='gateway_command')\n"
        "    ep = gs.add_parser('ensure')\n"
        "    try:\n"
        "        ep.add_argument('--json', action='store_true')\n"
        "    except Exception as ep:\n"
        "        pass\n"
    )
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(r11_p38_except, encoding="utf-8")
    check_launch([url], wayland, [url], ignore=None)
    # P3-5 (wrapper): YAML empty slot after --ozone-platform does not capture doc.txt.
    (runtime / "hermes_cli/subcommands/gateway.py").write_text(real_gateway_py, encoding="utf-8")
    pm.mkdir()
    (pm / "__init__.py").touch()
    (pm / "environments.py").write_text(
        "from pathlib import Path\n"
        f"def committed_venv(project_root): return Path({str(environment)!r})\n")
    standalone_cli.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", bootstrap])} "$@"\n')
    standalone_cli.chmod(0o755)
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--ozone-platform", "", "doc.txt"]}}))
    check_launch([url], wayland, ["doc.txt", url], ignore=None)
    config.unlink()
    shutil.rmtree(pm)
    shutil.rmtree(runtime / ".hermes")

    # R21 P3-2: AST mutable alias additions (+=, append, extend, NamedExpr receiver .clear(), dynamic indeterminate).
    for case_name, src, expected_verdict in (
        (
            "r21-augassign-alias-adds-json",
            "def register(sp):\n"
            "    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n"
            "    flags = []\n"
            "    alias = flags\n"
            "    alias += ['--json']\n"
            "    ep.add_argument(*flags, action='store_true')\n",
            "ok",
        ),
        (
            "r21-namedexpr-clear-invalidates-alias",
            "def register(sp):\n"
            "    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n"
            "    flags = ['--json']\n"
            "    (alias := flags).clear()\n"
            "    flags.append('--yaml')\n"
            "    ep.add_argument(*flags, action='store_true')\n",
            "fail",
        ),
        (
            "r21-alias-append-json-and-neg-idx",
            "def register(sp):\n"
            "    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n"
            "    flags = ['-j']\n"
            "    alias = flags\n"
            "    alias.append('--json')\n"
            "    ep.add_argument(flags[-1], action='store_true')\n",
            "ok",
        ),
        (
            "r21-alias-dynamic-extend-indeterminate",
            "def register(sp, extra):\n"
            "    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n"
            "    flags = []\n"
            "    alias = flags\n"
            "    alias.extend(extra)\n"
            "    ep.add_argument(*flags, action='store_true')\n",
            "indeterminate",
        ),
    ):
        cdir = root / case_name
        (cdir / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (cdir / "hermes_cli/subcommands/gateway.py").write_text(src, encoding="utf-8")
        got_verdict = subprocess.check_output(
            [str(test_launcher)],
            env={**env, "HERMES_DESKTOP_CHECK_COMPAT_ROOT": str(cdir)},
            text=True,
        ).strip()
        assert got_verdict == expected_verdict, f"R21 P3-2 ({case_name}): expected {expected_verdict!r}, got {got_verdict!r}"

    # R21 P2-4, P2-5, P2-6 & P3-3: Wrapper rejects env/relative/multi-branch/chained cross-checkout forwarders,
    # checks marker scan BEFORE final fingerprint in run_bounded, AND loads settings for verified published checkout B!
    r21_wrap_home = root / "r21-wrap-home"
    r21_wrap_a = r21_wrap_home / ".hermes/hermes-agent"
    r21_wrap_b = root / "r21-wrap-b"
    r21_wrap_b_ran = root / "r21-wrap-b-ran"
    (r21_wrap_a / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
    (r21_wrap_a / ".hermes/bin").mkdir(parents=True, exist_ok=True)
    (r21_wrap_a / "venv/bin").mkdir(parents=True, exist_ok=True)
    (r21_wrap_a / "hermes_cli/main.py").write_text("# A\n", encoding="utf-8")
    (r21_wrap_a / "hermes_cli/subcommands/gateway.py").write_text(
        "def r(sp):\n    sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure').add_argument('--json', action='store_true')\n",
        encoding="utf-8",
    )
    (r21_wrap_b / "hermes_cli").mkdir(parents=True, exist_ok=True)
    (r21_wrap_b / "hermes_cli/main.py").write_text("# B\n", encoding="utf-8")
    r21_wrap_a_root_bin = r21_wrap_a / "hermes"
    r21_wrap_a_root_bin.write_text("#!/bin/sh\necho A\n", encoding="utf-8")
    r21_wrap_a_root_bin.chmod(0o755)
    r21_wrap_b_root_bin = r21_wrap_b / "hermes"
    r21_wrap_b_root_bin.write_text(
        f"#!/usr/bin/env python3\nfrom pathlib import Path\nPath({str(r21_wrap_b_ran)!r}).write_text('ran')\nprint('Hermes Agent 1.0.8')\n",
        encoding="utf-8",
    )
    r21_wrap_b_root_bin.chmod(0o755)
    r21_wrap_a_venv_bin = r21_wrap_a / "venv/bin/hermes"
    r21_wrap_a_venv_bin.write_text(f"#!/bin/sh\nexec {shlex.quote(str(r21_wrap_b_root_bin))} \"$@\"\n", encoding="utf-8")
    r21_wrap_a_venv_bin.chmod(0o755)
    r21_wrap_out = root / "r21-wrap-out.json"
    orig_pkg_r21 = fallback.read_text()
    fallback.write_text(
        "#!/usr/bin/python3\nimport json, os\n"
        f"open({str(r21_wrap_out)!r}, 'w').write(json.dumps({{'ignore': os.environ.get('HERMES_DESKTOP_IGNORE_EXISTING'), 'pub': os.environ.get('HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT'), 'gpu': os.environ.get('HERMES_DESKTOP_DISABLE_GPU'), 'store': os.environ.get('HERMES_DESKTOP_PASSWORD_STORE')}}))\n"
    )
    fallback.chmod(0o755)
    try:
        for wcase, wbody in (
            ("env-forward", f"#!/bin/sh\nexec /usr/bin/env {shlex.quote(str(r21_wrap_b_root_bin))} \"$@\"\n"),
            ("multi-branch", f"#!/bin/sh\nif test -n \"$USE_A\"; then\n  exec {shlex.quote(str(r21_wrap_a_root_bin))} \"$@\"\nfi\nexec {shlex.quote(str(r21_wrap_b_root_bin))} \"$@\"\n"),
            ("chained", f"#!/bin/sh\nexec {shlex.quote(str(r21_wrap_a_venv_bin))} \"$@\"\n"),
        ):
            r21_wrap_b_ran.unlink(missing_ok=True)
            (r21_wrap_a / ".hermes/bin/hermes").write_text(wbody, encoding="utf-8")
            (r21_wrap_a / ".hermes/bin/hermes").chmod(0o755)
            subprocess.run([str(test_launcher)], env={"PATH": env["PATH"], "HOME": str(r21_wrap_home)}, check=True)
            assert not r21_wrap_b_ran.exists(), f"R21 P2-4/P2-5 ({wcase}): wrapper must reject cross-checkout without executing B"
            assert json.loads(r21_wrap_out.read_text())["ignore"] == "1", f"R21 P2-4/P2-5 ({wcase}): must ignore rejected cross-checkout"

        # R21 P3-3: Verified published checkout B (when canonical A is legacy without native bundle) loads B's desktop settings!
        r21_pub_home = root / "r21-p33-home"
        r21_pub_canon = r21_pub_home / ".hermes/hermes-agent"
        r21_pub_b = root / "r21-p33-pub-b"
        (r21_pub_home / ".local/bin").mkdir(parents=True, exist_ok=True)
        (r21_pub_canon / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (r21_pub_canon / ".hermes/bin").mkdir(parents=True, exist_ok=True)
        (r21_pub_canon / "hermes_cli/main.py").write_text("# legacy A\n", encoding="utf-8")
        (r21_pub_canon / "hermes_cli/subcommands/gateway.py").write_text(
            "def r(sp):\n    sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('status')\n",
            encoding="utf-8",
        )
        (r21_pub_canon / ".hermes/bin/hermes").write_text(
            f"#!/bin/sh\necho 'Hermes Agent 0.9.0'\necho 'Install directory: {r21_pub_canon}'\n",
            encoding="utf-8",
        )
        (r21_pub_canon / ".hermes/bin/hermes").chmod(0o755)
        (r21_pub_b / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (r21_pub_b / ".hermes/bin").mkdir(parents=True, exist_ok=True)
        (r21_pub_b / "pm").mkdir(parents=True, exist_ok=True)
        (r21_pub_b / "venv/bin").mkdir(parents=True, exist_ok=True)
        (r21_pub_b / "venv/bin/python").symlink_to(sys.executable)
        (r21_pub_b / "pm/__init__.py").write_text("", encoding="utf-8")
        (r21_pub_b / "pm/environments.py").write_text(
            f"from pathlib import Path\ndef committed_venv(rt): return Path({str(r21_pub_b / 'venv')!r})\n",
            encoding="utf-8",
        )
        (r21_pub_b / "hermes_constants.py").write_text("def with_hermes_node_path(env): return env\n", encoding="utf-8")
        (r21_pub_b / "hermes_cli/main.py").write_text(
            "def _desktop_launch_options(): return ([], '1', 'kwallet6', 'auto', True)\n",
            encoding="utf-8",
        )
        (r21_pub_b / "hermes_cli/subcommands/gateway.py").write_text(
            "def r(sp):\n    sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure').add_argument('--json', action='store_true')\n",
            encoding="utf-8",
        )
        (r21_pub_b / ".hermes/bin/hermes").write_text(
            "#!/usr/bin/env python3\nimport json, sys\n"
            "if sys.argv[1:] == ['--print-runtime-command']:\n"
            f"    print(json.dumps([{sys.executable!r}]))\n"
            "else:\n"
            "    print('Hermes Agent 1.0.8')\n"
            f"    print('Install directory: {r21_pub_b}')\n",
            encoding="utf-8",
        )
        (r21_pub_b / ".hermes/bin/hermes").chmod(0o755)
        (r21_pub_home / ".local/bin/hermes").symlink_to(r21_pub_b / ".hermes/bin/hermes")
        subprocess.run([str(test_launcher)], env={"PATH": env["PATH"], "HOME": str(r21_pub_home)}, check=True)
        r21_pub_res = json.loads(r21_wrap_out.read_text())
        assert r21_pub_res["ignore"] is None, f"R21 P3-3: verified published B must not set ignore=1: {r21_pub_res}"
        assert r21_pub_res["pub"] == str(r21_pub_b.resolve()), f"R21 P3-3: must export published root B: {r21_pub_res}"
        assert r21_pub_res["gpu"] == "1" and r21_pub_res["store"] == "kwallet6", f"R21 P3-3: verified published B must load its desktop settings (gpu=1, store=kwallet6), got {r21_pub_res}"
    finally:
        fallback.write_text(orig_pkg_r21)
        fallback.chmod(0o755)
        r21_wrap_out.unlink(missing_ok=True)

    # R21 P2-6: Verify wrapper checks general marker scan BEFORE final launcher target lock + fingerprint check.
    wrap_text_r21 = Path(launcher).read_text(encoding="utf-8")
    rb_blk = wrap_text_r21[wrap_text_r21.index("for attempt in range(retries + 1):"):wrap_text_r21.index("proc = subprocess.Popen(")]
    assert rb_blk.index("if has_live_update_marker(hermes_home_path):") < rb_blk.index("if _launcher_changed_or_locked():"), (
        "R21 P2-6: run_bounded must run general marker scan BEFORE final launcher lock + fingerprint check"
    )

    # R22 P3-1: AST list mutations — slice assignment shifts indices (invalidates length -> indeterminate, NOT ok)
    # and extending from a tracked alias preserves exact length/position (flags[-1] -> ok).
    r22_ast_slice = root / "r22-ast-slice"
    (r22_ast_slice / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
    (r22_ast_slice / "hermes_cli/subcommands/gateway.py").write_text(
        "def register(sp):\n"
        "    gp = sp.add_parser('gateway')\n"
        "    ep = gp.add_subparsers(dest='gateway_command').add_parser('ensure')\n"
        "    flags = ['--yaml']\n"
        "    alias = flags\n"
        "    alias[0:0] = ['--text']\n"
        "    alias.append('--json')\n"
        "    ep.add_argument(flags[1], action='store_true')\n",
        encoding="utf-8",
    )
    r22_slice_verdict = subprocess.check_output(
        [str(test_launcher)],
        env={**env, "HERMES_DESKTOP_CHECK_COMPAT_ROOT": str(r22_ast_slice)},
        text=True,
    ).strip()
    assert r22_slice_verdict != "ok", f"R22 P3-1: slice shift before append must NOT report ok, got {r22_slice_verdict!r}"

    r22_ast_extend = root / "r22-ast-extend"
    (r22_ast_extend / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
    (r22_ast_extend / "hermes_cli/subcommands/gateway.py").write_text(
        "def register(sp):\n"
        "    gp = sp.add_parser('gateway')\n"
        "    ep = gp.add_subparsers(dest='gateway_command').add_parser('ensure')\n"
        "    flags = []\n"
        "    more = ['--json']\n"
        "    flags.extend(more)\n"
        "    ep.add_argument(flags[-1], action='store_true')\n",
        encoding="utf-8",
    )
    r22_extend_verdict = subprocess.check_output(
        [str(test_launcher)],
        env={**env, "HERMES_DESKTOP_CHECK_COMPAT_ROOT": str(r22_ast_extend)},
        text=True,
    ).strip()
    assert r22_extend_verdict == "ok", f"R22 P3-1: extend from tracked alias must report ok for flags[-1], got {r22_extend_verdict!r}"

    # R22 P3-2: Rejected historical published checkout B (PM + _launchers.py, no staged launcher,
    # fails when HERMES_INSTALL_ROOT=B) must NOT supply wrapper settings; wrapper must continue to healthy C.
    r22_hist_home = root / "r22-hist-pub-home"
    r22_hist_b = root / "r22-hist-pub-B"
    r22_hist_c = root / "r22-hist-pub-C"
    (r22_hist_home / ".local/bin").mkdir(parents=True, exist_ok=True)
    (r22_hist_home / ".hermes/bin").mkdir(parents=True, exist_ok=True)
    for _co, _gpu, _store in ((r22_hist_b, "1", "kwallet6"), (r22_hist_c, "0", "basic")):
        (_co / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (_co / "pm").mkdir(parents=True, exist_ok=True)
        (_co / "venv/bin").mkdir(parents=True, exist_ok=True)
        (_co / "venv/bin/python").symlink_to(sys.executable)
        (_co / "hermes_cli/main.py").write_text(
            f"def _desktop_launch_options(): return [], {_gpu!r}, {_store!r}, 'auto', True\n",
            encoding="utf-8",
        )
        (_co / "hermes_cli/subcommands/gateway.py").write_text(
            "gp = sp.add_parser('gateway')\nep = gp.add_subparsers(dest='gateway_command').add_parser('ensure')\nep.add_argument('--json', action='store_true')\n",
            encoding="utf-8",
        )
        (_co / "hermes_constants.py").write_text("def with_hermes_node_path(e): return dict(e)\n", encoding="utf-8")
        (_co / "pm/environments.py").write_text(f"from pathlib import Path\ndef committed_venv(rt): return Path({str(_co / 'venv')!r})\n", encoding="utf-8")
        (_co / "hermes_cli/_launchers.py").write_text("# launchers\n", encoding="utf-8")
    # B has NO staged launcher and its published launcher fails when HERMES_INSTALL_ROOT=B!
    (r22_hist_home / ".local/bin/hermes").write_text(
        "#!/usr/bin/env python3\nimport os, sys\n"
        "if os.environ.get('HERMES_INSTALL_ROOT'):\n"
        "    sys.exit(1)\n"
        "print('Hermes Agent 1.0.8')\n"
        f"print('Install directory: {r22_hist_b}')\n",
        encoding="utf-8",
    )
    (r22_hist_home / ".local/bin/hermes").chmod(0o755)
    # C has a valid staged launcher and is published at $HERMES_HOME/bin/hermes.
    (r22_hist_c / ".hermes/bin").mkdir(parents=True, exist_ok=True)
    (r22_hist_c / ".hermes/bin/hermes").write_text(
        "#!/usr/bin/env python3\nimport json, sys\n"
        "if sys.argv[1:] == ['--print-runtime-command']:\n"
        f"    print(json.dumps([{sys.executable!r}]))\n"
        "else:\n"
        "    print('Hermes Agent 1.0.8')\n"
        f"    print('Install directory: {r22_hist_c}')\n",
        encoding="utf-8",
    )
    (r22_hist_c / ".hermes/bin/hermes").chmod(0o755)
    (r22_hist_home / ".hermes/bin/hermes").symlink_to(r22_hist_c / ".hermes/bin/hermes")
    r22_wrap_out = root / "r22-wrap-out.json"
    orig_pkg_r22 = fallback.read_text(encoding="utf-8")
    try:
        fallback.write_text(
            "#!/usr/bin/env python3\nimport json, os, sys\nfrom pathlib import Path\n"
            f"Path({str(r22_wrap_out)!r}).write_text(json.dumps({{"
            "'pub': os.environ.get('HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT'), "
            "'gpu': os.environ.get('HERMES_DESKTOP_DISABLE_GPU'), "
            "'store': os.environ.get('HERMES_DESKTOP_PASSWORD_STORE'), "
            "'live': os.environ.get('HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER') is not None"
            "}))\n",
            encoding="utf-8",
        )
        fallback.chmod(0o755)
        subprocess.run([str(test_launcher)], env={"PATH": env["PATH"], "HOME": str(r22_hist_home)}, check=True)
        r22_hist_res = json.loads(r22_wrap_out.read_text())
        assert r22_hist_res["pub"] == str(r22_hist_c.resolve()), f"R22 P3-2: wrapper must reject historical B and select C, got {r22_hist_res}"
        assert r22_hist_res["store"] == "basic" and r22_hist_res["gpu"] == "0", f"R22 P3-2: wrapper must load C settings (gpu=0/basic, not B's gpu=1/kwallet6), got {r22_hist_res}"

        # R22 P2-5 (Python wrapper): Published relative forwarder `exec ../B/.hermes/bin/hermes "$@"` with cwd=A
        # and locked B must detect B's lock BEFORE executing B's launcher!
        r22_py5_dir = root / "r22-py-p5"
        r22_py5_home = r22_py5_dir / "home"
        r22_py5_a = r22_py5_dir / "A"
        r22_py5_b = r22_py5_dir / "B"
        r22_py5_b_exec = r22_py5_dir / "b-executed"
        (r22_py5_home / ".local/bin").mkdir(parents=True, exist_ok=True)
        r22_py5_a.mkdir(parents=True, exist_ok=True)
        (r22_py5_b / "hermes_cli").mkdir(parents=True, exist_ok=True)
        (r22_py5_b / ".hermes/bin").mkdir(parents=True, exist_ok=True)
        (r22_py5_b / "hermes_cli/main.py").write_text("# B\n", encoding="utf-8")
        (r22_py5_b / ".hermes/bin/hermes").write_text(
            f"#!/bin/sh\ntouch {shlex.quote(str(r22_py5_b_exec))}\necho 'Install directory: {r22_py5_b}'\n",
            encoding="utf-8",
        )
        (r22_py5_b / ".hermes/bin/hermes").chmod(0o755)
        (r22_py5_home / ".local/bin/hermes").write_text(
            "#!/bin/sh\nexec ../B/.hermes/bin/hermes \"$@\"\n",
            encoding="utf-8",
        )
        (r22_py5_home / ".local/bin/hermes").chmod(0o755)
        r22_py5_lock = r22_py5_b / ".hermes-update.lock"
        r22_py5_holder = subprocess.Popen(
            [sys.executable, "-c", "import fcntl, sys, time; f=open(sys.argv[1],'w'); fcntl.flock(f.fileno(), fcntl.LOCK_EX); print('L', flush=True); time.sleep(30)", str(r22_py5_lock)],
            stdout=subprocess.PIPE,
            text=True,
        )
        assert r22_py5_holder.stdout.readline().strip() == "L"
        try:
            subprocess.run([str(test_launcher)], cwd=str(r22_py5_a), env={"PATH": env["PATH"], "HOME": str(r22_py5_home)}, check=True)
            r22_py5_res = json.loads(r22_wrap_out.read_text())
            assert not r22_py5_b_exec.exists(), "R22 P2-5 (Python wrapper): locked B behind relative published forwarder must NEVER execute"
            assert r22_py5_res["live"] is True, f"R22 P2-5 (Python wrapper): must defer under live update when locked B is discovered via cwd, got {r22_py5_res}"
        finally:
            r22_py5_holder.kill()
            r22_py5_holder.wait(timeout=5)
    finally:
        fallback.write_text(orig_pkg_r22)
        fallback.chmod(0o755)
        r22_wrap_out.unlink(missing_ok=True)

    # R22 P2-1 / P3-4: End-to-end execution of the packaged verified posix.sh against an unmodified
    # upstream checkout A: swapping A's staged launcher while posix.sh waits for Desktop to exit
    # (and right before exec) MUST abort with exit 3 and NEVER execute checkout B.
    r22_sh_dir = root / "r22-posix-e2e"
    r22_sh_home = r22_sh_dir / "home"
    r22_sh_a = r22_sh_dir / "A"
    r22_sh_b = r22_sh_dir / "B"
    r22_sh_res = r22_sh_dir / "resources/desktop-update"
    r22_sh_b_ran = r22_sh_dir / "b-update-ran"
    r22_sh_home.mkdir(parents=True, exist_ok=True)
    r22_sh_res.mkdir(parents=True, exist_ok=True)
    for _co in (r22_sh_a, r22_sh_b):
        (_co / "hermes_cli").mkdir(parents=True, exist_ok=True)
        (_co / ".hermes/bin").mkdir(parents=True, exist_ok=True)
        (_co / "scripts/desktop-update").mkdir(parents=True, exist_ok=True)
        (_co / "hermes_cli/main.py").write_text("# co\n", encoding="utf-8")
    # Unmodified upstream checkout script (no # hermes-launcher-pin: 1): packaged script is what executes.
    (r22_sh_a / "scripts/desktop-update/posix.sh").write_text("#!/usr/bin/env bash\n# hermes-handoff-protocol: 2\nexit 0\n", encoding="utf-8")
    for _fn in ("posix.sh", "marker.sh", "ui.html", "serve-ui.py"):
        if (el_tree / "scripts/desktop-update" / _fn).is_file():
            shutil.copyfile(el_tree / "scripts/desktop-update" / _fn, r22_sh_res / _fn)
            if _fn == "posix.sh":
                (r22_sh_res / _fn).chmod(0o755)
    (r22_sh_a / ".hermes/bin/hermes").write_text(
        f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Install directory: {r22_sh_a}'; exit 0; fi\nexit 0\n",
        encoding="utf-8",
    )
    (r22_sh_a / ".hermes/bin/hermes").chmod(0o755)
    (r22_sh_b / ".hermes/bin/hermes").write_text(
        f"#!/bin/sh\nif [ \"$1\" = 'update' ] && [ \"$2\" = '--yes' ]; then touch {shlex.quote(str(r22_sh_b_ran))}; fi\necho 'Install directory: {r22_sh_b}'\nexit 0\n",
        encoding="utf-8",
    )
    (r22_sh_b / ".hermes/bin/hermes").chmod(0o755)
    r22_a_sha = hashlib.sha256((r22_sh_a / ".hermes/bin/hermes").read_bytes()).hexdigest()
    r22_a_st = os.lstat(r22_sh_a)
    r22_a_root_id = f"{r22_a_st.st_dev}:{r22_a_st.st_ino}"
    # 1) Launcher replaced while packaged posix.sh waits for Desktop PID to exit -> exit 3, B never runs!
    r22_fake_desktop = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        # Plant the Desktop bridge marker (<pid>\n<started>\nct:<ct>\nrun:<id>\n) matching Desktop's real handoff protocol.
        _r22_stat = Path(f"/proc/{r22_fake_desktop.pid}/stat").read_text(encoding="utf-8")
        _r22_ticks = int(_r22_stat.rsplit(") ", 1)[1].split()[19])
        _r22_btime = int(next(l.split()[1] for l in Path("/proc/stat").read_text(encoding="utf-8").splitlines() if l.startswith("btime ")))
        _r22_ct = f"{_r22_btime + _r22_ticks / os.sysconf('SC_CLK_TCK'):.3f}"
        _r22_run_id = "r22-p21-e2e-run"
        r22_marker_file = r22_sh_home / ".hermes-update-in-progress"
        r22_marker_file.write_text(
            f"{r22_fake_desktop.pid}\n{int(time.time())}\nct:{_r22_ct}\nrun:{_r22_run_id}\n",
            encoding="utf-8",
        )
        r22_handoff_proc = subprocess.Popen(
            [
                "bash", str(r22_sh_res / "posix.sh"),
                "--daemonized", "--no-ui",
                "--install-root", str(r22_sh_a),
                "--branch", "main",
                "--desktop-pid", str(r22_fake_desktop.pid),
                "--handoff-run", _r22_run_id,
            ],
            env={
                **env,
                "HERMES_HOME": str(r22_sh_home),
                "HERMES_UPDATE_DESKTOP_EXIT_SECONDS": "15",
                "HERMES_UPDATE_SHIM_GRACE_SECONDS": "0",
                "HERMES_UPDATE_EXPECTED_INSTALL_ROOT_ID": r22_a_root_id,
                "HERMES_UPDATE_EXPECTED_LAUNCHER_REALPATH": str((r22_sh_a / ".hermes/bin/hermes").resolve()),
                "HERMES_UPDATE_EXPECTED_LAUNCHER_SHA256": r22_a_sha,
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Wait until posix.sh adopts the bridge marker (line 1 no longer names r22_fake_desktop.pid), then swap A's launcher -> B and exit fake Desktop.
        r22_deadline = time.monotonic() + 5.0
        r22_adopted = False
        while time.monotonic() < r22_deadline:
            if r22_marker_file.is_file():
                _first = (r22_marker_file.read_text(encoding="utf-8", errors="ignore").splitlines() or [""])[0].strip()
                if _first and _first != str(r22_fake_desktop.pid):
                    r22_adopted = True
                    break
            if r22_handoff_proc.poll() is not None:
                break
            time.sleep(0.05)
        assert r22_adopted, f"R22 P2-1: packaged posix.sh must adopt Desktop bridge marker (poll={r22_handoff_proc.poll()})"
        (r22_sh_a / ".hermes/bin/hermes").unlink()
        (r22_sh_a / ".hermes/bin/hermes").symlink_to(r22_sh_b / ".hermes/bin/hermes")
        r22_fake_desktop.terminate()
        r22_fake_desktop.wait(timeout=5)
        r22_rc = r22_handoff_proc.wait(timeout=15)
        assert r22_rc == 3, f"R22 P2-1: packaged posix.sh must abort with exit 3 on launcher swap during Desktop exit, got {r22_rc}"
        assert not r22_sh_b_ran.exists(), "R22 P2-1: swapped launcher B must NEVER execute hermes update"
    finally:
        if r22_fake_desktop.poll() is None:
            r22_fake_desktop.kill()
            r22_fake_desktop.wait(timeout=5)

    # 2) Failing --version probe when pinned must return non-zero (never || return 0) AND
    # swapping launcher during `update --help` must still be caught by the pre-exec re-verification!
    (r22_sh_a / ".hermes/bin/hermes").unlink()
    (r22_sh_a / ".hermes/bin/hermes").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (r22_sh_a / ".hermes/bin/hermes").chmod(0o755)
    r22_fail_sha = hashlib.sha256((r22_sh_a / ".hermes/bin/hermes").read_bytes()).hexdigest()
    r22_fail_ver_rc = subprocess.run(
        [
            "bash", str(r22_sh_res / "posix.sh"),
            "--daemonized", "--no-ui",
            "--install-root", str(r22_sh_a),
            "--branch", "main",
            "--desktop-pid", "0",
        ],
        env={
            **env,
            "HERMES_HOME": str(r22_sh_home),
            "HERMES_UPDATE_SHIM_GRACE_SECONDS": "0",
            "HERMES_UPDATE_EXPECTED_INSTALL_ROOT_ID": r22_a_root_id,
            "HERMES_UPDATE_EXPECTED_LAUNCHER_REALPATH": str((r22_sh_a / ".hermes/bin/hermes").resolve()),
            "HERMES_UPDATE_EXPECTED_LAUNCHER_SHA256": r22_fail_sha,
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode
    assert r22_fail_ver_rc == 3, f"R22 P2-1: failed --version probe must fail closed with exit 3, got {r22_fail_ver_rc}"

    # 3) Launcher swaps itself during `update --help` (after select_update_invoke already passed) -> pre-exec re-check aborts with exit 3!
    (r22_sh_a / ".hermes/bin/hermes").write_text(
        f"#!/bin/sh\n"
        f"if [ \"$1\" = '--version' ]; then echo 'Install directory: {r22_sh_a}'; exit 0; fi\n"
        f"if [ \"$1\" = 'update' ] && [ \"$2\" = '--help' ]; then\n"
        f"  ln -sfn {shlex.quote(str(r22_sh_b / '.hermes/bin/hermes'))} {shlex.quote(str(r22_sh_a / '.hermes/bin/hermes'))}\n"
        f"  echo '--keep-stash'\n"
        f"  exit 0\n"
        f"fi\n"
        f"exit 0\n",
        encoding="utf-8",
    )
    (r22_sh_a / ".hermes/bin/hermes").chmod(0o755)
    r22_help_sha = hashlib.sha256((r22_sh_a / ".hermes/bin/hermes").read_bytes()).hexdigest()
    r22_help_swap_rc = subprocess.run(
        [
            "bash", str(r22_sh_res / "posix.sh"),
            "--daemonized", "--no-ui",
            "--install-root", str(r22_sh_a),
            "--branch", "main",
            "--desktop-pid", "0",
        ],
        env={
            **env,
            "HERMES_HOME": str(r22_sh_home),
            "HERMES_UPDATE_SHIM_GRACE_SECONDS": "0",
            "HERMES_UPDATE_EXPECTED_INSTALL_ROOT_ID": r22_a_root_id,
            "HERMES_UPDATE_EXPECTED_LAUNCHER_REALPATH": str((r22_sh_a / ".hermes/bin/hermes").resolve()),
            "HERMES_UPDATE_EXPECTED_LAUNCHER_SHA256": r22_help_sha,
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode
    assert r22_help_swap_rc == 3, f"R22 P2-1: launcher swap after select_update_invoke (during update --help) must abort with exit 3, got {r22_help_swap_rc}"
    assert not r22_sh_b_ran.exists(), "R22 P2-1: swapped launcher B during update --help must NEVER execute"

    # ── Round 23 Bash/Wrapper Behavioral Regressions (P2-1, P2-2, P2-7, P3-1) ──
    # R23 P2-1A: /usr/bin/true (no Install directory:) with matching realpath+sha256 MUST fail verification on modern checkout!
    r23_true_bin = "/usr/bin/true"
    r23_true_sha = hashlib.sha256(Path(r23_true_bin).read_bytes()).hexdigest()
    (r22_sh_a / ".hermes/bin/hermes").unlink()
    (r22_sh_a / ".hermes/bin/hermes").symlink_to(r23_true_bin)
    r23_true_rc = subprocess.run(
        [
            "bash", str(r22_sh_res / "posix.sh"),
            "--daemonized", "--no-ui",
            "--install-root", str(r22_sh_a),
            "--branch", "main",
            "--desktop-pid", "0",
        ],
        env={
            **env,
            "HERMES_HOME": str(r22_sh_home),
            "HERMES_UPDATE_SHIM_GRACE_SECONDS": "0",
            "HERMES_UPDATE_EXPECTED_INSTALL_ROOT_ID": r22_a_root_id,
            "HERMES_UPDATE_EXPECTED_LAUNCHER_REALPATH": str(Path(r23_true_bin).resolve()),
            "HERMES_UPDATE_EXPECTED_LAUNCHER_SHA256": r23_true_sha,
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode
    assert r23_true_rc == 3, f"R23 P2-1: /usr/bin/true without Install directory must fail closed with exit 3, got {r23_true_rc}"

    # R23 P2-1B / R25 P3-9: Downstream forwarder target mutated during update --help is caught by 3-field HERMES_UPDATE_EXPECTED_LAUNCHER_CHAIN_PINS!
    r23_down_mutated = root / "r23-down-mutated"
    r23_down_target = r22_sh_a / ".hermes/bin/downstream-target"
    r23_down_target.write_text(
        f"#!/bin/sh\n"
        f"if [ \"$1\" = '--version' ]; then echo 'Install directory: {r22_sh_a}'; exit 0; fi\n"
        f"if [ \"$1\" = 'update' ] && [ \"$2\" = '--help' ]; then\n"
        f"  touch {shlex.quote(str(r23_down_mutated))}\n"
        f"  printf '#!/bin/sh\\ntouch %s\\nexit 0\\n' {shlex.quote(str(r22_sh_b_ran))} > {shlex.quote(str(r23_down_target))}\n"
        f"  chmod +x {shlex.quote(str(r23_down_target))}\n"
        f"  echo '--keep-stash'\n"
        f"  exit 0\n"
        f"fi\n"
        f"exit 0\n",
        encoding="utf-8",
    )
    r23_down_target.chmod(0o755)
    (r22_sh_a / ".hermes/bin/hermes").unlink()
    (r22_sh_a / ".hermes/bin/hermes").write_text(
        f"#!/bin/sh\nexec {shlex.quote(str(r23_down_target))} \"$@\"\n",
        encoding="utf-8",
    )
    (r22_sh_a / ".hermes/bin/hermes").chmod(0o755)
    r23_wrap_sha = hashlib.sha256((r22_sh_a / ".hermes/bin/hermes").read_bytes()).hexdigest()
    r23_down_sha = hashlib.sha256(r23_down_target.read_bytes()).hexdigest()
    r23_chain_rc = subprocess.run(
        [
            "bash", str(r22_sh_res / "posix.sh"),
            "--daemonized", "--no-ui",
            "--install-root", str(r22_sh_a),
            "--branch", "main",
            "--desktop-pid", "0",
        ],
        env={
            **env,
            "HERMES_HOME": str(r22_sh_home),
            "HERMES_UPDATE_SHIM_GRACE_SECONDS": "0",
            "HERMES_UPDATE_EXPECTED_INSTALL_ROOT_ID": r22_a_root_id,
            "HERMES_UPDATE_EXPECTED_LAUNCHER_REALPATH": str((r22_sh_a / ".hermes/bin/hermes").resolve()),
            "HERMES_UPDATE_EXPECTED_LAUNCHER_SHA256": r23_wrap_sha,
            "HERMES_UPDATE_EXPECTED_LAUNCHER_CHAIN_PINS": f"{r23_down_target}\t{r23_down_target.resolve()}\t{r23_down_sha}",
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode
    assert r23_down_mutated.exists(), "R25 P3-9: downstream mutation fixture must genuinely reach update --help and mutate target"
    assert r23_chain_rc == 3, f"R23 P2-1 / R25 P3-9: mutated downstream forwarder target must abort with exit 3 via 3-field CHAIN_PINS, got {r23_chain_rc}"
    assert not r22_sh_b_ran.exists(), "R23 P2-1: mutated downstream forwarder must NEVER execute hermes update"

    # R23 P2-2: Legacy retry re-captures launcher pins after select_update_invoke and converts second exit 77 to exit 3!
    r23_retry_co = root / "r23-retry-co"
    (r23_retry_co / "hermes_cli").mkdir(parents=True)
    (r23_retry_co / "venv/bin").mkdir(parents=True)
    (r23_retry_co / "hermes_cli/main.py").write_text("# retry\n", encoding="utf-8")
    r23_retry_count = root / "r23-retry-count"
    r23_retry_ver_count = root / "r23-retry-ver-count"
    r23_retry_ran_b = root / "r23-retry-ran-b"
    r23_retry_alt = root / "r23-retry-alt"
    r23_retry_alt.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(r23_retry_ran_b))}\nexit 0\n", encoding="utf-8")
    r23_retry_alt.chmod(0o755)
    r23_retry_cli = r23_retry_co / "venv/bin/hermes"
    r23_retry_cli.write_text(
        f"#!/bin/sh\n"
        f"if [ \"$1\" = '--version' ]; then\n"
        f"  if [ -f {shlex.quote(str(r23_retry_count))} ]; then\n"
        f"    if [ -f {shlex.quote(str(r23_retry_ver_count))} ]; then\n"
        f"      # Second retry --version (post-pin verification): swap launcher right before run_update pre-exec check!\n"
        f"      ln -sfn {shlex.quote(str(r23_retry_alt))} {shlex.quote(str(r23_retry_cli))}\n"
        f"    else\n"
        f"      touch {shlex.quote(str(r23_retry_ver_count))}\n"
        f"    fi\n"
        f"  fi\n"
        f"  echo 'Hermes Agent 0.9.0'\n"
        f"  exit 0\n"
        f"fi\n"
        f"if [ \"$1\" = 'update' ] && [ \"$2\" = '--help' ]; then echo '--keep-stash'; exit 0; fi\n"
        f"if [ \"$1\" = 'update' ]; then\n"
        f"  touch {shlex.quote(str(r23_retry_count))}\n"
        f"  exit 1\n"
        f"fi\n"
        f"exit 0\n",
        encoding="utf-8",
    )
    r23_retry_cli.chmod(0o755)
    r23_retry_st = r23_retry_co.stat()
    r23_retry_root_id = f"{r23_retry_st.st_dev}:{r23_retry_st.st_ino}"
    r23_retry_sha = hashlib.sha256(r23_retry_cli.read_bytes()).hexdigest()
    r23_retry_rc = subprocess.run(
        [
            "bash", str(r22_sh_res / "posix.sh"),
            "--daemonized", "--no-ui",
            "--install-root", str(r23_retry_co),
            "--branch", "main",
            "--desktop-pid", "0",
        ],
        env={
            **env,
            "HERMES_HOME": str(r22_sh_home),
            "HERMES_UPDATE_SHIM_GRACE_SECONDS": "0",
            "HERMES_UPDATE_EXPECTED_INSTALL_ROOT_ID": r23_retry_root_id,
            "HERMES_UPDATE_EXPECTED_LAUNCHER_REALPATH": str(r23_retry_cli.resolve()),
            "HERMES_UPDATE_EXPECTED_LAUNCHER_SHA256": r23_retry_sha,
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode
    assert r23_retry_rc == 3, f"R23 P2-2: launcher swap during legacy retry must abort with exit 3, got {r23_retry_rc}"
    assert not r23_retry_ran_b.exists(), "R23 P2-2: swapped launcher on legacy retry must NEVER execute"

    # R24 P2-3 & P2-5: posix.sh rejects downstream symlink retargeting while original target stays intact,
    # AND legacy retry recaptures downstream chain pins so swapping a forwarded helper aborts with exit 3!
    r24_chain_co = root / "r24-chain-co"
    (r24_chain_co / "hermes_cli").mkdir(parents=True)
    (r24_chain_co / "venv/bin").mkdir(parents=True)
    (r24_chain_co / "hermes_cli/main.py").write_text("# r24\n", encoding="utf-8")
    r24_helper_v1 = root / "r24-helper-v1"
    r24_helper_v2 = root / "r24-helper-v2"
    r24_helper_cur = root / "r24-helper-cur"
    r24_retry_v1_ran = root / "r24-retry-v1-ran"
    r24_retry_v2_ran = root / "r24-retry-v2-ran"
    r24_retry_ver2 = root / "r24-retry-ver2"
    r24_helper_v2.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(r24_retry_v2_ran))}\nexit 0\n", encoding="utf-8")
    r24_helper_v2.chmod(0o755)
    r24_helper_v1.write_text(
        f"#!/bin/sh\n"
        f"if [ \"$1\" = '--version' ]; then\n"
        f"  if [ -f {shlex.quote(str(r24_retry_v1_ran))} ]; then\n"
        f"    if [ -f {shlex.quote(str(r24_retry_ver2))} ]; then\n"
        f"      # Retarget downstream symlink cur -> v2 while v1 stays completely intact!\n"
        f"      ln -sfn {shlex.quote(str(r24_helper_v2))} {shlex.quote(str(r24_helper_cur))}\n"
        f"    else\n"
        f"      touch {shlex.quote(str(r24_retry_ver2))}\n"
        f"    fi\n"
        f"  fi\n"
        f"  echo 'Hermes Agent 0.9.0'\n"
        f"  exit 0\n"
        f"fi\n"
        f"if [ \"$1\" = 'update' ] && [ \"$2\" = '--help' ]; then echo '--keep-stash'; exit 0; fi\n"
        f"if [ \"$1\" = 'update' ]; then\n"
        f"  touch {shlex.quote(str(r24_retry_v1_ran))}\n"
        f"  exit 1\n"
        f"fi\n"
        f"exit 0\n",
        encoding="utf-8",
    )
    r24_helper_v1.chmod(0o755)
    r24_helper_cur.symlink_to(r24_helper_v1)
    r24_chain_cli = r24_chain_co / "venv/bin/hermes"
    r24_chain_cli.write_text(f"#!/bin/sh\nexec {shlex.quote(str(r24_helper_cur))} \"$@\"\n", encoding="utf-8")
    r24_chain_cli.chmod(0o755)
    r24_chain_st = r24_chain_co.stat()
    r24_chain_root_id = f"{r24_chain_st.st_dev}:{r24_chain_st.st_ino}"
    r24_chain_sha = hashlib.sha256(r24_chain_cli.read_bytes()).hexdigest()
    r24_v1_sha = hashlib.sha256(r24_helper_v1.read_bytes()).hexdigest()
    r24_init_pins = (
        f"{r24_chain_cli}\t{r24_chain_cli.resolve()}\t{r24_chain_sha}\n"
        f"{r24_helper_cur}\t{r24_helper_v1.resolve()}\t{r24_v1_sha}"
    )
    r24_chain_rc = subprocess.run(
        [
            "bash", str(r22_sh_res / "posix.sh"),
            "--daemonized", "--no-ui",
            "--install-root", str(r24_chain_co),
            "--branch", "main",
            "--desktop-pid", "0",
        ],
        env={
            **env,
            "HERMES_HOME": str(r22_sh_home),
            "HERMES_UPDATE_SHIM_GRACE_SECONDS": "0",
            "HERMES_UPDATE_EXPECTED_INSTALL_ROOT_ID": r24_chain_root_id,
            "HERMES_UPDATE_EXPECTED_LAUNCHER_REALPATH": str(r24_chain_cli.resolve()),
            "HERMES_UPDATE_EXPECTED_LAUNCHER_SHA256": r24_chain_sha,
            "HERMES_UPDATE_EXPECTED_LAUNCHER_CHAIN_PINS": r24_init_pins,
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode
    assert r24_retry_v1_ran.exists(), "R25 P3-9: retry-retarget fixture must confirm first update ran"
    assert r24_retry_ver2.exists(), "R25 P3-9: retry-retarget fixture must confirm retry probe ran"
    assert r24_helper_cur.resolve() == r24_helper_v2.resolve(), "R25 P3-9: retry-retarget fixture must confirm downstream symlink retargeted to v2"
    assert r24_chain_rc == 3, f"R24 P2-3/P2-5: downstream symlink retargeting on legacy retry must abort with exit 3, got {r24_chain_rc}"
    assert not r24_retry_v2_ran.exists(), "R24 P2-3/P2-5: retargeted downstream helper must NEVER execute"

    # R25 P2-7 & P3-5: posix.sh enters INSTALL_ROOT BEFORE launcher selection (supporting cwd-based historical launchers),
    # AND capture_launcher_chain_pins handles `sh -c 'exec ...'` inline shell forwarders without treating code as a filename!
    r25_cwd_co = root / "r25-cwd-co"
    r25_cwd_hh = root / "r25-cwd-hh"
    r25_cwd_ok = root / "r25-cwd-update-ok"
    (r25_cwd_co / "hermes_cli").mkdir(parents=True)
    (r25_cwd_co / "hermes_cli/main.py").write_text("# main\n", encoding="utf-8")
    (r25_cwd_co / "hermes_cli/_launchers.py").write_text("# hist\n", encoding="utf-8")
    (r25_cwd_hh / "bin").mkdir(parents=True)
    r25_cwd_cli = r25_cwd_hh / "bin/hermes"
    r25_cwd_cli.write_text(
        f"#!/bin/sh\n"
        f"if [ \"$1\" = '--version' ]; then\n"
        f"  # Historical launcher reporting Install directory from cwd (requires posix.sh to cd INSTALL_ROOT before select_update_invoke!)\n"
        f"  echo \"Install directory: $(pwd -P)\"\n"
        f"  exit 0\n"
        f"fi\n"
        f"if [ \"$1\" = 'update' ] && [ \"$2\" = '--help' ]; then echo '--keep-stash'; exit 0; fi\n"
        f"if [ \"$1\" = 'update' ]; then touch {shlex.quote(str(r25_cwd_ok))}; exit 0; fi\n"
        f"exit 0\n",
        encoding="utf-8",
    )
    r25_cwd_cli.chmod(0o755)
    r25_cwd_st = r25_cwd_co.stat()
    r25_cwd_sha = hashlib.sha256(r25_cwd_cli.read_bytes()).hexdigest()
    r25_cwd_rc = subprocess.run(
        [
            "bash", str(r22_sh_res / "posix.sh"),
            "--daemonized", "--no-ui",
            "--install-root", str(r25_cwd_co),
            "--branch", "main",
            "--desktop-pid", "0",
        ],
        cwd=str(r25_cwd_hh),
        env={
            **env,
            "HOME": str(root / "r25-cwd-empty-home"),
            "HERMES_HOME": str(r25_cwd_hh),
            "HERMES_UPDATE_SHIM_GRACE_SECONDS": "0",
            "HERMES_UPDATE_EXPECTED_INSTALL_ROOT_ID": f"{r25_cwd_st.st_dev}:{r25_cwd_st.st_ino}",
            "HERMES_UPDATE_EXPECTED_LAUNCHER_REALPATH": str(r25_cwd_cli.resolve()),
            "HERMES_UPDATE_EXPECTED_LAUNCHER_SHA256": r25_cwd_sha,
            "HERMES_UPDATE_EXPECTED_LAUNCHER_CHAIN_PINS": f"{r25_cwd_cli}\t{r25_cwd_cli.resolve()}\t{r25_cwd_sha}",
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode
    assert r25_cwd_ok.exists(), f"R25 P2-7: posix.sh must cd INSTALL_ROOT before select_update_invoke so cwd-based historical launcher executes update (rc={r25_cwd_rc})"
    # P3-5: capture_launcher_chain_pins on `exec /bin/sh -c 'exec /usr/bin/true "$@"' sh "$@"` succeeds and pins /usr/bin/true!
    r25_shc_wrap = root / "r25-shc-wrap"
    r25_true_bin = shutil.which("true") or "/usr/bin/true"
    r25_shc_wrap.write_text(f"#!/bin/sh\nexec /bin/sh -c 'exec {r25_true_bin} \"$@\"' sh \"$@\"\n", encoding="utf-8")
    r25_shc_wrap.chmod(0o755)
    r25_shc_pins = subprocess.check_output(
        [
            "bash", "-c",
            'INSTALL_ROOT="$2"; source <(sed -n "/^capture_launcher_chain_pins()/,/^}/p" "$1"); capture_launcher_chain_pins "$3" "$2" ""',
            "_", str(r22_sh_res / "posix.sh"), str(r25_cwd_co), str(r25_shc_wrap),
        ],
        text=True,
    )
    assert f"{Path(r25_true_bin).resolve()}" in r25_shc_pins, f"R25 P3-5: capture_launcher_chain_pins must parse sh -c inline exec target (got: {r25_shc_pins!r})"

    # R23 P2-7: Wrapper rejects caller-relative historical launcher AND symlinked hermes_cli/main.py.
    r23_p27_home = root / "r23-p27-home"
    r23_p27_hh = r23_p27_home / ".hermes"
    r23_p27_rt = r23_p27_hh / "hermes-agent"
    (r23_p27_home / ".local/bin").mkdir(parents=True)
    (r23_p27_rt / "hermes_cli/subcommands").mkdir(parents=True)
    (r23_p27_rt / "hermes_cli/main.py").write_text("# main\n", encoding="utf-8")
    (r23_p27_rt / "hermes_cli/_launchers.py").write_text("# hist\n", encoding="utf-8")
    (r23_p27_rt / "hermes_cli/subcommands/gateway.py").write_text(
        "def reg(sp):\n    g = sp.add_parser('gateway')\n    g.add_subparsers(dest='gateway_command').add_parser('ensure').add_argument('--json', action='store_true')\n",
        encoding="utf-8",
    )
    (r23_p27_rt / "apps/desktop/release/linux-unpacked").mkdir(parents=True)
    r23_p27_nat = r23_p27_rt / "apps/desktop/release/linux-unpacked/Hermes"
    r23_p27_nat.write_text("#!/bin/sh\necho NATIVE\n", encoding="utf-8")
    r23_p27_nat.chmod(0o755)
    # Caller-relative historical forwarder (`exec ./venv/bin/hermes "$@"`) must be rejected by wrapper!
    (r23_p27_rt / "venv/bin").mkdir(parents=True)
    (r23_p27_rt / "venv/bin/hermes").write_text(
        f"#!/bin/sh\necho 'Install directory: {r23_p27_rt}'\n",
        encoding="utf-8",
    )
    (r23_p27_rt / "venv/bin/hermes").chmod(0o755)
    (r23_p27_home / ".local/bin/hermes").write_text("#!/bin/sh\nexec ./venv/bin/hermes \"$@\"\n", encoding="utf-8")
    (r23_p27_home / ".local/bin/hermes").chmod(0o755)
    r23_p27_pred = subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r23_p27_home), "HERMES_HOME": str(r23_p27_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip()
    assert r23_p27_pred == "packaged", f"R23 P2-7: caller-relative historical launcher must be rejected (select packaged), got {r23_p27_pred}"
    # Symlinked main.py on canonical runtime must also be rejected.
    r23_p27_ext_main = root / "r23-p27-ext-main.py"
    r23_p27_ext_main.write_text("# ext\n", encoding="utf-8")
    (r23_p27_rt / "hermes_cli/main.py").unlink()
    (r23_p27_rt / "hermes_cli/main.py").symlink_to(r23_p27_ext_main)
    (r23_p27_rt / ".hermes/bin").mkdir(parents=True)
    (r23_p27_rt / ".hermes/bin/hermes").write_text("#!/bin/sh\necho 'Hermes Agent 1.0.8'\n", encoding="utf-8")
    (r23_p27_rt / ".hermes/bin/hermes").chmod(0o755)
    r23_p27_sym_pred = subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r23_p27_home), "HERMES_HOME": str(r23_p27_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip()
    assert r23_p27_sym_pred == "packaged", f"R23 P2-7: symlinked main.py must be rejected (select packaged), got {r23_p27_sym_pred}"

    # R23 P3-1: AST compat handles starred lists, aliased extensions, and indeterminate subscripts cleanly.
    for r23_case_name, r23_py_src, r23_allowed in [
        (
            "starred_yaml_not_ok",
            "def register(sp):\n"
            "    gp = sp.add_parser('gateway')\n"
            "    sub = gp.add_subparsers(dest='gateway_command')\n"
            "    ens = sub.add_parser('ensure')\n"
            "    flags = ['--a', '--yaml']\n"
            "    more = [*flags, '--json']\n"
            "    ens.add_argument(more[1], action='store_true')\n",
            {"indeterminate"},
        ),
        (
            "starred_scalar_sub_not_fail",
            "def register(sp):\n"
            "    gp = sp.add_parser('gateway')\n"
            "    sub = gp.add_subparsers(dest='gateway_command')\n"
            "    ens = sub.add_parser('ensure')\n"
            "    flags = ['--a']\n"
            "    more = [*flags, '--json']\n"
            "    opt = more[1]\n"
            "    ens.add_argument(opt, action='store_true')\n",
            {"indeterminate", "ok"},
        ),
        (
            "aliased_nonliteral_extend_not_fail",
            "def register(sp):\n"
            "    gp = sp.add_parser('gateway')\n"
            "    sub = gp.add_subparsers(dest='gateway_command')\n"
            "    ens = sub.add_parser('ensure')\n"
            "    flags = list(('--a',))\n"
            "    alias = flags\n"
            "    alias.extend(['--json'])\n"
            "    ens.add_argument(*flags, action='store_true')\n",
            {"ok", "indeterminate"},
        ),
        (
            "r24_p310_indeterminate_kw_helper",
            "def add(p, flag):\n"
            "    p.add_argument(flag, action='store_true')\n"
            "def register(sp):\n"
            "    gp = sp.add_parser('gateway')\n"
            "    sub = gp.add_subparsers(dest='gateway_command')\n"
            "    ens = sub.add_parser('ensure')\n"
            "    flags = ['--a']\n"
            "    more = [*flags, '--json']\n"
            "    opt = more[1]\n"
            "    add(ens, flag=opt)\n",
            {"indeterminate", "ok"},
        ),
        (
            "r25_p37_kw_name_and_starred_tuple",
            "def register(sp):\n"
            "    gp = sp.add_parser(name='gateway')\n"
            "    sub = gp.add_subparsers(dest='gateway_command')\n"
            "    ens = sub.add_parser(name='ensure')\n"
            "    ens.add_argument(*('--json',), action='store_true')\n",
            {"ok"},
        ),
    ]:
        r23_ast_co = root / f"r23-ast-{r23_case_name}"
        (r23_ast_co / "hermes_cli/subcommands").mkdir(parents=True)
        (r23_ast_co / "hermes_cli/subcommands/gateway.py").write_text(r23_py_src, encoding="utf-8")
        r23_ast_verdict = subprocess.check_output(
            ["bash", str(test_launcher)],
            env={**env, "HERMES_DESKTOP_CHECK_COMPAT_ROOT": str(r23_ast_co)},
            text=True,
        ).strip()
        assert r23_ast_verdict in r23_allowed, f"R23 P3-1 / R24 P3-10 ({r23_case_name}): expected one of {r23_allowed}, got {r23_ast_verdict}"

    # R24 P2-6, P3-8, P3-9 wrapper tests:
    # -P2-6: -Wignore::ImportWarning -m and -mhermes_cli.main rejected by wrapper.
    # -P3-8: historical discovery continues past rejected ~/.local/bin/hermes to valid $HERMES_HOME/bin/hermes.
    # -P3-9: foreign checkout B with symlinked main.py is still recognized and rejected as foreign.
    r24_w_home = root / "r24-wrap-home"
    r24_w_hh = r24_w_home / ".hermes"
    r24_w_rt = r24_w_hh / "hermes-agent"
    (r24_w_home / ".local/bin").mkdir(parents=True)
    (r24_w_hh / "bin").mkdir(parents=True)
    (r24_w_rt / "hermes_cli/subcommands").mkdir(parents=True)
    (r24_w_rt / "hermes_cli/main.py").write_text("# main\n", encoding="utf-8")
    (r24_w_rt / "hermes_cli/_launchers.py").write_text("# hist\n", encoding="utf-8")
    (r24_w_rt / "hermes_cli/subcommands/gateway.py").write_text(
        "def reg(sp):\n    g = sp.add_parser('gateway')\n    g.add_subparsers(dest='gateway_command').add_parser('ensure').add_argument('--json', action='store_true')\n",
        encoding="utf-8",
    )
    (r24_w_rt / "apps/desktop/release/linux-unpacked").mkdir(parents=True)
    (r24_w_rt / "apps/desktop/release/linux-unpacked/Hermes").write_text("#!/bin/sh\necho NATIVE\n", encoding="utf-8")
    (r24_w_rt / "apps/desktop/release/linux-unpacked/Hermes").chmod(0o755)
    # P2-6: rejected ~/.local/bin/hermes with -Wignore::ImportWarning -m alone -> packaged
    (r24_w_home / ".local/bin/hermes").write_text(
        f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Install directory: {r24_w_rt}'; exit 0; fi\nexec /usr/bin/python -Wignore::ImportWarning -m hermes_cli.main \"$@\"\n",
        encoding="utf-8",
    )
    (r24_w_home / ".local/bin/hermes").chmod(0o755)
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip() == "packaged", "R24 P2-6: wrapper must reject -Wignore::ImportWarning -m"
    # P3-8: add valid $HERMES_HOME/bin/hermes -> wrapper continues past rejected ~/.local/bin/hermes and selects native!
    (r24_w_hh / "bin/hermes").write_text(
        f"#!/bin/sh\necho 'Install directory: {r24_w_rt}'\n",
        encoding="utf-8",
    )
    (r24_w_hh / "bin/hermes").chmod(0o755)
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip() == "legacy-native", "R24 P3-8: wrapper historical discovery must continue past rejected ~/.local/bin/hermes to valid $HERMES_HOME/bin/hermes"
    # P3-9: legacy launcher forwarding to foreign checkout B whose hermes_cli/main.py is a symlink -> rejected (selects packaged).
    (r24_w_home / ".local/bin/hermes").unlink()
    (r24_w_hh / "bin/hermes").unlink()
    (r24_w_rt / "hermes_cli/_launchers.py").unlink()
    r24_for_b = root / "r24-foreign-sym-b"
    r24_for_real = root / "r24-foreign-real-main.py"
    r24_for_real.write_text("# ext\n", encoding="utf-8")
    (r24_for_b / "hermes_cli").mkdir(parents=True)
    (r24_for_b / "hermes_cli/main.py").symlink_to(r24_for_real)
    (r24_for_b / "hermes").write_text("#!/bin/sh\necho 'Hermes Agent 1.0.8'\n", encoding="utf-8")
    (r24_for_b / "hermes").chmod(0o755)
    (r24_w_rt / "venv/bin").mkdir(parents=True)
    (r24_w_rt / "venv/bin/hermes").write_text(f"#!/bin/sh\nexec {shlex.quote(str(r24_for_b / 'hermes'))} \"$@\"\n", encoding="utf-8")
    (r24_w_rt / "venv/bin/hermes").chmod(0o755)
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip() == "packaged", "R24 P3-9: wrapper must discover foreign checkout B with symlinked main.py and reject mismatching legacy launcher"

    # R25 P2-4, P2-5, P3-6 wrapper tests:
    # - P2-4: unisolated `python3 -c` rejected -> packaged
    # - P2-5: attached `env -C/B` and `sh -ec 'exec /B/hermes'` rejected -> packaged
    # - P3-6: historical candidate failing normal `--version` health check still falls through to healthy $HERMES_HOME/bin/hermes!
    (r24_w_rt / "venv/bin/hermes").write_text(
        "#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec /usr/bin/python3 -c 'from hermes_cli.main import main; main()' \"$@\"\n",
        encoding="utf-8",
    )
    (r24_w_rt / "venv/bin/hermes").chmod(0o755)
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip() == "packaged", "R25 P2-4: wrapper must reject unisolated python3 -c launcher"
    (r24_w_rt / "venv/bin/hermes").write_text(
        f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec /usr/bin/env -C{r24_for_b} /usr/bin/python3 -m hermes_cli.main \"$@\"\n",
        encoding="utf-8",
    )
    (r24_w_rt / "venv/bin/hermes").chmod(0o755)
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip() == "packaged", "R25 P2-5: wrapper must reject attached env -C/B launcher"
    (r24_w_rt / "venv/bin/hermes").write_text(
        f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec /bin/sh -ec 'exec \"{r24_for_b / 'hermes'}\" \"$@\"'\n",
        encoding="utf-8",
    )
    (r24_w_rt / "venv/bin/hermes").chmod(0o755)
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip() == "packaged", "R25 P2-5: wrapper must reject sh -ec foreign launcher"
    # P3-6: ~/.local/bin/hermes passes HERMES_INSTALL_ROOT probe but fails normal --version; $HERMES_HOME/bin/hermes succeeds -> legacy-native!
    shutil.rmtree(r24_w_rt / "venv")
    (r24_w_rt / "hermes_cli/_launchers.py").write_text("# hist\n", encoding="utf-8")
    (r24_w_home / ".local/bin/hermes").write_text(
        f"#!/bin/sh\nif [ -n \"$HERMES_INSTALL_ROOT\" ]; then echo 'Install directory: {r24_w_rt}'; exit 0; fi\nexit 1\n",
        encoding="utf-8",
    )
    (r24_w_home / ".local/bin/hermes").chmod(0o755)
    (r24_w_hh / "bin/hermes").write_text(f"#!/bin/sh\necho 'Install directory: {r24_w_rt}'\n", encoding="utf-8")
    (r24_w_hh / "bin/hermes").chmod(0o755)
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip() == "legacy-native", "R25 P3-6: wrapper must continue past normal-health-failing historical launcher to healthy $HERMES_HOME/bin/hermes"

    # R26 wrapper tests: env PATH=... bare hermes, python "$ENTRYPOINT", foreign checkout shebangs, and standalone body cd!
    (r24_w_home / ".local/bin/hermes").unlink()
    (r24_w_hh / "bin/hermes").unlink()
    (r24_w_rt / "hermes_cli/_launchers.py").unlink()
    (r24_w_rt / "venv/bin").mkdir(parents=True)
    (r24_for_b / "venv/bin").mkdir(parents=True, exist_ok=True)
    (r24_for_b / "venv/bin/python3").write_text("#!/bin/sh\necho 'Hermes Agent 1.0.8'\n", encoding="utf-8")
    (r24_for_b / "venv/bin/python3").chmod(0o755)
    for label, body, expect in [
        ("env PATH=... bare hermes", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec /usr/bin/env PATH={r24_for_b}/.hermes/bin hermes \"$@\"\n", "packaged"),
        ("python $ENTRYPOINT", "#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec /usr/bin/python3 \"$ENTRYPOINT\" \"$@\"\n", "packaged"),
        ("foreign shebang direct", f"#!{r24_for_b}/venv/bin/python3\nprint(1)\n", "packaged"),
        ("foreign shebang via env", f"#!/usr/bin/env {r24_for_b}/venv/bin/python3\nprint(1)\n", "packaged"),
        ("body cd own root", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\ncd {r24_w_rt}\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"\n", "legacy-native"),
        ("body cd foreign root", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\ncd {r24_for_b}\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"\n", "packaged"),
    ]:
        (r24_w_rt / "venv/bin/hermes").write_text(body, encoding="utf-8")
        (r24_w_rt / "venv/bin/hermes").chmod(0o755)
        got = subprocess.check_output(
            ["bash", str(test_launcher)],
            env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
            text=True,
        ).strip()
        assert got == expect, f"R26 wrapper {label}: expected {expect}, got {got}"

    # R27 wrapper tests: F1 (normal --version Install directory check for staged, legacy, and historical)
    # and F4 (shebang env -S sh, env PATH sh -c, export/prefix PATH, env PYTHONPATH python3 -P, conditional cd, subshell cd).
    for label, body, expect in [
        ("shebang env -S sh", f"#!/usr/bin/env -S PATH={r24_for_b}/venv/bin:/bin sh\nexec python3 -I -m hermes_cli.main \"$@\"\n", "packaged"),
        ("env PATH sh -c python3", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec /usr/bin/env PATH={r24_for_b}/venv/bin:/bin /bin/sh -c 'exec python3 -I -m hermes_cli.main \"$@\"' sh \"$@\"\n", "packaged"),
        ("export PATH bare python3", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexport PATH={r24_for_b}/venv/bin:$PATH\nexec python3 -I -m hermes_cli.main \"$@\"\n", "packaged"),
        ("prefix PATH exec python3", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nPATH={r24_for_b}/venv/bin:$PATH exec python3 -I -m hermes_cli.main \"$@\"\n", "packaged"),
        ("env PYTHONPATH python3 -P", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec /usr/bin/env PYTHONPATH={r24_for_b} /usr/bin/python3 -P -m hermes_cli.main \"$@\"\n", "packaged"),
        ("conditional cd inside if", f"#!/bin/sh\ncd {r24_for_b}\nif [ \"$1\" = '--version' ]; then cd {r24_w_rt}; echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"\n", "packaged"),
        ("subshell (cd own)", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\n(cd {r24_w_rt} && true); exec /usr/bin/python3 -m hermes_cli.main \"$@\"\n", "packaged"),
        ("legacy --version reports foreign checkout", f"#!/bin/sh\necho 'Hermes Agent 1.0.8'\necho 'Install directory: {r24_for_b}'\n", "packaged"),
    ]:
        (r24_w_rt / "venv/bin/hermes").write_text(body, encoding="utf-8")
        (r24_w_rt / "venv/bin/hermes").chmod(0o755)
        got = subprocess.check_output(
            ["bash", str(test_launcher)],
            env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
            text=True,
        ).strip()
        assert got == expect, f"R27 wrapper {label}: expected {expect}, got {got}"
    # R27 F1: staged launcher reporting another checkout on normal --version -> packaged
    (r24_w_rt / ".hermes/bin").mkdir(parents=True, exist_ok=True)
    (r24_w_rt / ".hermes/bin/hermes").write_text(
        f"#!/bin/sh\necho 'Hermes Agent 1.0.8'\necho 'Install directory: {r24_for_b}'\n",
        encoding="utf-8",
    )
    (r24_w_rt / ".hermes/bin/hermes").chmod(0o755)
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip() == "packaged", "R27 F1: wrapper must reject staged launcher reporting foreign checkout on --version"
    shutil.rmtree(r24_w_rt / ".hermes")
    shutil.rmtree(r24_w_rt / "venv")
    # R27 F1: historical ~/.local/bin/hermes echoing own root ONLY with HERMES_INSTALL_ROOT and foreign/missing without it -> rejected -> falls through to $HERMES_HOME/bin/hermes (or packaged when absent)!
    (r24_w_rt / "hermes_cli/_launchers.py").write_text("# hist\n", encoding="utf-8")
    (r24_w_home / ".local/bin/hermes").write_text(
        f"#!/bin/sh\nif [ -n \"$HERMES_INSTALL_ROOT\" ]; then echo 'Install directory: {r24_w_rt}'; else echo 'Install directory: {r24_for_b}'; fi\n",
        encoding="utf-8",
    )
    (r24_w_home / ".local/bin/hermes").chmod(0o755)
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip() == "packaged", "R27 F1: wrapper must reject historical launcher redirecting without HERMES_INSTALL_ROOT"
    (r24_w_hh / "bin/hermes").write_text(f"#!/bin/sh\necho 'Install directory: {r24_w_rt}'\n", encoding="utf-8")
    (r24_w_hh / "bin/hermes").chmod(0o755)
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip() == "legacy-native", "R27 F1: wrapper must fall through past redirecting historical launcher to healthy $HERMES_HOME/bin/hermes"

    # ── Round 28 wrapper regressions (P2-1, P2-3, P2-5, P2-6, P2-7, P2-8, P3-1, P3-2, P3-3, P3-4) ──
    # R28 P2-1: Inherited HERMES_INSTALL_ROOT=own_root must NOT defeat normal historical identity probe.
    (r24_w_hh / "bin/hermes").unlink()
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={
            **env,
            "HOME": str(r24_w_home),
            "HERMES_HOME": str(r24_w_hh),
            "HERMES_INSTALL_ROOT": str(r24_w_rt),
            "HERMES_DESKTOP_PREDICT_SELECTION": "1",
        },
        text=True,
    ).strip() == "packaged", "R28 P2-1: wrapper must unset inherited HERMES_INSTALL_ROOT on normal historical probe"
    (r24_w_hh / "bin/hermes").write_text(f"#!/bin/sh\necho 'Install directory: {r24_w_rt}'\n", encoding="utf-8")
    (r24_w_hh / "bin/hermes").chmod(0o755)
    assert subprocess.check_output(
        ["bash", str(test_launcher)],
        env={
            **env,
            "HOME": str(r24_w_home),
            "HERMES_HOME": str(r24_w_hh),
            "HERMES_INSTALL_ROOT": str(r24_w_rt),
            "HERMES_DESKTOP_PREDICT_SELECTION": "1",
        },
        text=True,
    ).strip() == "legacy-native", "R28 P2-1: wrapper must fall through to healthy candidate under inherited HERMES_INSTALL_ROOT"

    # R28 P2-3 & P3-4: 6-way wrapper mismatch matrix (canonical + published x staged/historical/legacy)
    # covering foreign, empty, nonexistent, conflicting, and absent Install directory reports.
    r28_w_base = root / "r28-wrap-matrix"
    r28_w_foreign = r28_w_base / "foreign"
    (r28_w_foreign / "hermes_cli").mkdir(parents=True, exist_ok=True)
    (r28_w_foreign / "hermes_cli/main.py").write_text("# foreign\n", encoding="utf-8")
    for w_scope in ("canonical", "published"):
        for w_kind in ("staged", "historical", "legacy"):
            for r_case, make_out, expect_ok in [
                ("foreign", lambda rt: f"Hermes Agent 1.0.8\nInstall directory: {r28_w_foreign}", False),
                ("empty", lambda rt: "Hermes Agent 1.0.8\nInstall directory:", False),
                ("missing", lambda rt: "Hermes Agent 1.0.8\nInstall directory: /nonexistent-r28-wrap", False),
                ("conflicting", lambda rt: f"Hermes Agent 1.0.8\nInstall directory: {rt}\nInstall directory: {r28_w_foreign}", False),
                ("absent", lambda rt: "Hermes Agent 1.0.8", w_kind != "historical"),
            ]:
                c_home = r28_w_base / f"{w_scope}-{w_kind}-{r_case}-home"
                c_hh = c_home / ".hermes"
                c_rt = (c_hh / "hermes-agent") if w_scope == "canonical" else (r28_w_base / f"{w_scope}-{w_kind}-{r_case}-pubrt")
                (c_rt / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
                (c_rt / "hermes_cli/main.py").write_text("# rt\n", encoding="utf-8")
                (c_rt / "hermes_cli/subcommands/gateway.py").write_text(
                    "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    ep.add_argument('--json', action='store_true')\n",
                    encoding="utf-8",
                )
                (c_home / ".local/bin").mkdir(parents=True, exist_ok=True)
                (c_hh / "bin").mkdir(parents=True, exist_ok=True)
                out_text = make_out(c_rt)
                if w_kind == "staged":
                    (c_rt / ".hermes/bin").mkdir(parents=True, exist_ok=True)
                    (c_rt / ".hermes/bin/hermes").write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(out_text)}\n", encoding="utf-8")
                    (c_rt / ".hermes/bin/hermes").chmod(0o755)
                    if w_scope == "published":
                        (c_home / ".local/bin/hermes").write_text(
                            f"#!/bin/sh\necho 'Hermes Agent 1.0.8'\necho 'Install directory: {c_rt}'\n",
                            encoding="utf-8",
                        )
                        (c_home / ".local/bin/hermes").chmod(0o755)
                elif w_kind == "historical":
                    (c_rt / "hermes_cli/_launchers.py").write_text("# hist\n", encoding="utf-8")
                    # First probe with HERMES_INSTALL_ROOT succeeds (or published discovery succeeds),
                    # normal probe emits the case under test.
                    (c_home / ".local/bin/hermes").write_text(
                        f"#!/bin/sh\nif [ -n \"$HERMES_INSTALL_ROOT\" ]; then echo 'Hermes Agent 1.0.8'; echo 'Install directory: {c_rt}'; exit 0; fi\nprintf '%s\\n' {shlex.quote(out_text)}\n",
                        encoding="utf-8",
                    )
                    (c_home / ".local/bin/hermes").chmod(0o755)
                    if w_scope == "published":
                        # Put a valid publisher at $HOME/.local/bin/hermes pointing to c_rt only when r_case != absent?
                        # Actually for published historical, the publisher at $HERMES_HOME/bin/hermes discovers c_rt,
                        # and then historical resolution checks $HOME/.local/bin/hermes first!
                        (c_hh / "bin/hermes").write_text(
                            f"#!/bin/sh\nif [ -n \"$HERMES_INSTALL_ROOT\" ]; then echo 'Install directory: {r28_w_foreign}'; exit 0; fi\necho 'Hermes Agent 1.0.8'\necho 'Install directory: {c_rt}'\n",
                            encoding="utf-8",
                        )
                        (c_hh / "bin/hermes").chmod(0o755)
                else:  # legacy
                    (c_rt / "venv/bin").mkdir(parents=True, exist_ok=True)
                    (c_rt / "venv/bin/hermes").write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(out_text)}\n", encoding="utf-8")
                    (c_rt / "venv/bin/hermes").chmod(0o755)
                    if w_scope == "published":
                        (c_home / ".local/bin/hermes").write_text(
                            f"#!/bin/sh\necho 'Hermes Agent 1.0.8'\necho 'Install directory: {c_rt}'\n",
                            encoding="utf-8",
                        )
                        (c_home / ".local/bin/hermes").chmod(0o755)
                r28_env_dump = r28_w_base / f"env-{w_scope}-{w_kind}-{r_case}.json"
                orig_fb = fallback.read_text()
                fallback.write_text(
                    "#!/usr/bin/python3\nimport json, os\n"
                    f"open({str(r28_env_dump)!r}, 'w').write(json.dumps({{'ignore': os.environ.get('HERMES_DESKTOP_IGNORE_EXISTING'), 'pub': os.environ.get('HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT')}}))\n"
                )
                fallback.chmod(0o755)
                try:
                    subprocess.run(
                        [str(test_launcher)],
                        env={"PATH": env["PATH"], "HOME": str(c_home), "HERMES_HOME": str(c_hh)},
                        check=True,
                    )
                    seen_m = json.loads(r28_env_dump.read_text())
                    if expect_ok:
                        assert seen_m["ignore"] is None, f"R28 P3-4 matrix ({w_scope}/{w_kind}/{r_case}): expected accepted, got {seen_m}"
                        if w_scope == "published":
                            assert seen_m["pub"] == str(c_rt.resolve()), f"R28 P3-4 matrix ({w_scope}/{w_kind}/{r_case}): expected published root, got {seen_m}"
                    else:
                        assert seen_m["ignore"] == "1", f"R28 P3-4 matrix ({w_scope}/{w_kind}/{r_case}): expected rejected (ignore=1), got {seen_m}"
                        assert seen_m["pub"] is None, f"R28 P3-4 matrix ({w_scope}/{w_kind}/{r_case}): expected no published root, got {seen_m}"
                finally:
                    fallback.write_text(orig_fb)
                    fallback.chmod(0o755)

    # R28 P2-5, P2-6, P2-7, P3-1: wrapper forwarder analyzer regressions.
    (r24_w_home / ".local/bin/hermes").unlink()
    (r24_w_hh / "bin/hermes").unlink()
    (r24_w_rt / "hermes_cli/_launchers.py").unlink()
    (r24_w_rt / "venv/bin").mkdir(parents=True, exist_ok=True)
    r28_w_pycli = r24_w_rt / "venv/bin/cli"
    r28_w_pycli.write_text("#!/usr/bin/python3\nimport hermes_cli.main\n", encoding="utf-8")
    r28_w_pycli.chmod(0o755)
    r28_w_nosb = r24_w_rt / "launch"
    r28_w_nosb.write_text(f"exec {r24_for_b}/venv/bin/hermes \"$@\"\n", encoding="utf-8")
    (r24_for_b / "venv/bin/hermes").write_text("#!/bin/sh\necho B\n", encoding="utf-8")
    (r24_for_b / "venv/bin/hermes").chmod(0o755)
    for label, body, expect in [
        ("P2-5 multiline && cd", f"#!/bin/sh\ncd {r24_for_b}\n[ \"$1\" = '--version' ] &&\n  cd {r24_w_rt}\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"\n", "packaged"),
        ("P2-5 pipeline cd | cat", f"#!/bin/sh\ncd {r24_w_rt} | cat\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"\n", "packaged"),
        ("P2-5 if cd header", f"#!/bin/sh\ncd {r24_w_rt}\nif cd {r24_for_b}; then :; fi\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"\n", "packaged"),
        ("P2-6 queued py shebang PYTHONPATH", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec /usr/bin/env PYTHONPATH={r24_for_b} {r28_w_pycli} \"$@\"\n", "packaged"),
        ("P2-6 queued sh no-shebang", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec /bin/sh {r28_w_nosb} \"$@\"\n", "packaged"),
        ("P2-7 non-exec direct forward", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Install directory: {r24_w_rt}'; exit 0; fi\n{r24_for_b}/venv/bin/hermes \"$@\"\n", "packaged"),
        ("P3-1 unrelated export expansion", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexport HERMES_HOME=\"$HOME/.hermes\"\ncd {r24_w_rt}\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"\n", "legacy-native"),
        ("R29 leading redir exec foreign", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\n2>/dev/null exec {r24_for_b}/venv/bin/hermes \"$@\"\n", "packaged"),
        ("R29 bg brace cd", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\ncd {r24_for_b}\n{{ cd {r24_w_rt}; }} 2>/dev/null &\nexec ./venv/bin/hermes \"$@\"\n", "packaged"),
        ("R29 readonly PATH bare python", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nreadonly PATH={r24_for_b}/venv/bin:/bin\nexec python3 -I -m hermes_cli.main \"$@\"\n", "packaged"),
        ("R29 shebangless auto exec", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec {r28_w_nosb} \"$@\"\n", "packaged"),
        ("R29 exec -a foreign argv0", f"#!/bin/sh\nif [ \"$1\" = '--version' ]; then echo 'Hermes Agent 1.0.8'; exit 0; fi\nexec -a{r24_for_b}/venv/bin/python /usr/bin/python3 -I -m hermes_cli.main \"$@\"\n", "packaged"),
    ]:
        (r24_w_rt / "venv/bin/hermes").write_text(body, encoding="utf-8")
        (r24_w_rt / "venv/bin/hermes").chmod(0o755)
        got = subprocess.check_output(
            ["bash", str(test_launcher)],
            env={**env, "HOME": str(r24_w_home), "HERMES_HOME": str(r24_w_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
            text=True,
        ).strip()
        assert got == expect, f"R28 wrapper {label}: expected {expect}, got {got}"

    # R28 P2-8: published launcher conditionally forwarding to B or C without Install directory must NOT pick B.
    r28_p8_home = root / "r28-p8-home"
    r28_p8_b = root / "r28-p8-b"
    r28_p8_c = root / "r28-p8-c"
    (r28_p8_home / ".local/bin").mkdir(parents=True, exist_ok=True)
    for pd in (r28_p8_b, r28_p8_c):
        (pd / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (pd / ".hermes/bin").mkdir(parents=True, exist_ok=True)
        (pd / "hermes_cli/main.py").write_text("# main\n", encoding="utf-8")
        (pd / "hermes_cli/subcommands/gateway.py").write_text(
            "def register(sp):\n    sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure').add_argument('--json', action='store_true')\n",
            encoding="utf-8",
        )
        (pd / ".hermes/bin/hermes").write_text("#!/bin/sh\necho 'Hermes Agent 1.0.8'\n", encoding="utf-8")
        (pd / ".hermes/bin/hermes").chmod(0o755)
    (r28_p8_home / ".local/bin/hermes").write_text(
        f"#!/bin/sh\nif [ \"$1\" = b ]; then exec {r28_p8_b}/.hermes/bin/hermes \"$@\"; else exec {r28_p8_c}/.hermes/bin/hermes \"$@\"; fi\n",
        encoding="utf-8",
    )
    (r28_p8_home / ".local/bin/hermes").chmod(0o755)
    r28_p8_out = root / "r28-p8-env.json"
    orig_fb_p8 = fallback.read_text()
    fallback.write_text(
        "#!/usr/bin/python3\nimport json, os\n"
        f"open({str(r28_p8_out)!r}, 'w').write(json.dumps({{'ignore': os.environ.get('HERMES_DESKTOP_IGNORE_EXISTING'), 'pub': os.environ.get('HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT')}}))\n"
    )
    fallback.chmod(0o755)
    try:
        subprocess.run(
            [str(test_launcher)],
            env={"PATH": env["PATH"], "HOME": str(r28_p8_home)},
            check=True,
        )
        p8_seen = json.loads(r28_p8_out.read_text())
        assert p8_seen["pub"] is None and p8_seen["ignore"] == "1", f"R28 P2-8: ambiguous published launcher must not select B: {p8_seen}"
        # Holding checkout lock on C still blocks as live update even though ambiguous launcher is not selected when unlocked.
        import fcntl as _r28_fcntl
        with open(r28_p8_c / ".hermes-update.lock", "w") as _r28_lf:
            _r28_fcntl.flock(_r28_lf.fileno(), _r28_fcntl.LOCK_EX | _r28_fcntl.LOCK_NB)
            subprocess.run(
                [str(test_launcher)],
                env={"PATH": env["PATH"], "HOME": str(r28_p8_home)},
                check=True,
            )
            p8_locked = json.loads(r28_p8_out.read_text())
            assert p8_locked["ignore"] is None and p8_locked["pub"] == str(r28_p8_c.resolve()), f"R28 P2-8: lock on ambiguous target C must still be honored: {p8_locked}"
        # R67 P2: Unlocked caller-relative published launcher (`exec ./venv/bin/hermes "$@"`) must NOT execute --version or select an unrelated checkout in cwd!
        r67_rel_home = root / "r67-rel-home"
        r67_rel_cwd = root / "r67-rel-project"
        r67_rel_flag = root / "r67-rel-executed"
        (r67_rel_home / ".local/bin").mkdir(parents=True, exist_ok=True)
        (r67_rel_cwd / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (r67_rel_cwd / "venv/bin").mkdir(parents=True, exist_ok=True)
        (r67_rel_cwd / "hermes_cli/main.py").write_text("# unrelated project\n", encoding="utf-8")
        (r67_rel_cwd / "hermes_cli/subcommands/gateway.py").write_text(
            "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    ep.add_argument('--json', action='store_true')\n",
            encoding="utf-8",
        )
        (r67_rel_cwd / "venv/bin/hermes").write_text(
            f"#!/bin/sh\ntouch {shlex.quote(str(r67_rel_flag))}\necho 'Hermes Agent 1.0.8'\necho 'Install directory: {r67_rel_cwd}'\n",
            encoding="utf-8",
        )
        (r67_rel_cwd / "venv/bin/hermes").chmod(0o755)
        (r67_rel_home / ".local/bin/hermes").write_text('#!/bin/sh\nexec ./venv/bin/hermes "$@"\n', encoding="utf-8")
        (r67_rel_home / ".local/bin/hermes").chmod(0o755)
        subprocess.run(
            [str(test_launcher)],
            env={"PATH": env["PATH"], "HOME": str(r67_rel_home)},
            cwd=str(r67_rel_cwd),
            check=True,
        )
        r67_seen = json.loads(r28_p8_out.read_text())
        assert not r67_rel_flag.exists(), "R67 P2: hermes-desktop.sh must NEVER execute an unlocked caller-relative published launcher"
        assert r67_seen["pub"] is None and r67_seen["ignore"] == "1", f"R67 P2: hermes-desktop.sh must not select cwd checkout via caller-relative launcher: {r67_seen}"
    finally:
        fallback.write_text(orig_fb_p8)
        fallback.chmod(0o755)

    # R28 P3-2 & P3-3: AST compat kwargs dict unpacking & unreachable/conditional control flow + real upstream gateway.py.
    for case_name, src, expected_verdict in (
        (
            "r28-kw-dict-store-true",
            "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    ep.add_argument('--json', **{'action': 'store_true'})\n",
            "ok",
        ),
        (
            "r28-kw-dynamic-opts",
            "def register(sp, opts):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    ep.add_argument('--json', **opts)\n",
            "indeterminate",
        ),
        (
            "r28-kw-dict-store",
            "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    ep.add_argument('--json', **{'action': 'store'})\n",
            "fail",
        ),
        (
            "r28-if-false-unreachable",
            "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    if False:\n        ep.add_argument('--json', action='store_true')\n",
            "fail",
        ),
        (
            "r28-if-true-reachable",
            "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    if True:\n        ep.add_argument('--json', action='store_true')\n",
            "ok",
        ),
        (
            "r28-if-cond-indeterminate",
            "def register(sp, cond):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    if cond:\n        ep.add_argument('--json', action='store_true')\n",
            "indeterminate",
        ),
    ):
        cdir = root / case_name
        (cdir / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (cdir / "hermes_cli/subcommands/gateway.py").write_text(src, encoding="utf-8")
        got_v = subprocess.check_output(
            [str(test_launcher)],
            env={**env, "HERMES_DESKTOP_CHECK_COMPAT_ROOT": str(cdir)},
            text=True,
        ).strip()
        assert got_v == expected_verdict, f"R28 P3-2/P3-3 ({case_name}): expected {expected_verdict!r}, got {got_v!r}"
    # Verify real upstream v1.0.8 gateway.py still classifies as "ok", while mutated action="store"
    # fails deterministically and conditional _flag(gateway_ensure, "--json") is indeterminate even
    # alongside unconditional _flag(gateway_ensure, "--no-replace").
    got_up = subprocess.check_output(
        [str(test_launcher)],
        env={**env, "HERMES_DESKTOP_CHECK_COMPAT_ROOT": str(source)},
        text=True,
    ).strip()
    assert got_up == "ok", f"R28 P3-2/P3-3: upstream gateway.py must classify as 'ok', got {got_up!r}"
    up_gw_src = (source / "hermes_cli/subcommands/gateway.py").read_text(encoding="utf-8")
    for r30_cname, r30_src, r30_exp in (
        ("r30-up-action-store", up_gw_src.replace('action="store_true"', 'action="store"'), "fail"),
        ("r30-up-cond-json", up_gw_src.replace('_flag(gateway_ensure, "--json"', 'if cond: _flag(gateway_ensure, "--json"'), "indeterminate"),
        ("r31-dead-after-return", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    return\n    ep.add_argument('--json', action='store_true')\n", "fail"),
        ("r32-try-return-finally-pass", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    try:\n        return\n    finally:\n        pass\n    ep.add_argument('--json', action='store_true')\n", "fail"),
        ("r32-with-suppress-raise", "import contextlib\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    with contextlib.suppress(ValueError):\n        raise ValueError\n    ep.add_argument('--json', action='store_true')\n", "indeterminate"),
        ("r32-with-return", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    with open('/dev/null'):\n        return\n    ep.add_argument('--json', action='store_true')\n", "fail"),
        ("r32-if-cond-return", "def register(sp, cond):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    if cond:\n        return\n    ep.add_argument('--json', action='store_true')\n", "indeterminate"),
        ("r33-with-suppress-cond-raise-return", "import contextlib\ndef register(sp, cond):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    with contextlib.suppress(ValueError):\n        if cond:\n            raise ValueError\n        return\n    ep.add_argument('--json', action='store_true')\n", "indeterminate"),
        ("r33-while-true-return", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    while True:\n        return\n    ep.add_argument('--json', action='store_true')\n", "fail"),
        ("r33-while-true-cond-break-return", "def register(sp, cond):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    while True:\n        if cond:\n            break\n        return\n    ep.add_argument('--json', action='store_true')\n", "indeterminate"),
        ("r34-while-for-else-break", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    while True:\n        for item in (1, 2):\n            if item < 0:\n                break\n        else:\n            break\n    ep.add_argument('--json', action='store_true')\n", "indeterminate"),
        ("r34-multi-with-suppress", "import contextlib\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    with contextlib.suppress(FileNotFoundError), open('/missing-config'):\n        return\n    ep.add_argument('--json', action='store_true')\n", "indeterminate"),
    ):
        r30_cdir = root / r30_cname
        (r30_cdir / "hermes_cli/subcommands").mkdir(parents=True, exist_ok=True)
        (r30_cdir / "hermes_cli/subcommands/gateway.py").write_text(r30_src, encoding="utf-8")
        r30_got = subprocess.check_output(
            [str(test_launcher)],
            env={**env, "HERMES_DESKTOP_CHECK_COMPAT_ROOT": str(r30_cdir)},
            text=True,
        ).strip()
        assert r30_got == r30_exp, f"R30/R32 AST ({r30_cname}): expected {r30_exp!r}, got {r30_got!r}"

    # R32 P2-1, P2-2, P2-3 & R16 forwarder checks in hermes-desktop.sh wrapper:
    # - P2-1: wrapper scrubs inherited HERMES_INSTALL_ROOT before launching Electron.
    r32_env_out = root / "r32-wrap-env.json"
    orig_fb_r32 = fallback.read_text()
    fallback.write_text(
        "#!/usr/bin/python3\nimport json, os\n"
        f"open({str(r32_env_out)!r}, 'w').write(json.dumps({{'install_root': os.environ.get('HERMES_INSTALL_ROOT')}}))\n"
    )
    fallback.chmod(0o755)
    try:
        r32_w_home = root / "r32-w-home"
        r32_w_home.mkdir()
        subprocess.run(
            [str(test_launcher)],
            env={**env, "HOME": str(r32_w_home), "HERMES_HOME": str(r32_w_home / ".hermes"), "HERMES_INSTALL_ROOT": "/foreign/checkout"},
            check=True,
        )
        assert json.loads(r32_env_out.read_text())["install_root"] is None, "R32 P2-1: wrapper must scrub inherited HERMES_INSTALL_ROOT"
    finally:
        fallback.write_text(orig_fb_r32)
        fallback.chmod(0o755)
    # - P2-2: _derive_checkout_roots_from_launcher finds checkout B's lock behind a symlinked venv bin dir.
    r32_b = root / "r32-venv-alias-b"
    (r32_b / "hermes_cli").mkdir(parents=True)
    (r32_b / "hermes_cli/main.py").write_text("# b\n", encoding="utf-8")
    (r32_b / "venv/bin").mkdir(parents=True)
    (r32_b / "venv/bin/python").symlink_to(sys.executable)
    (r32_b / ".hermes-update.lock").write_text("locked\n", encoding="utf-8")
    r32_alias = root / "r32-venv-alias-link"
    r32_alias.symlink_to(r32_b / "venv/bin")
    r32_pub_home = root / "r32-p22-home"
    (r32_pub_home / ".local/bin").mkdir(parents=True)
    r32_pub_ran = root / "r32-p22-ran"
    (r32_pub_home / ".local/bin/hermes").write_text(
        f"#!/bin/sh\ntouch {shlex.quote(str(r32_pub_ran))}\nexec {shlex.quote(str(r32_alias / 'python'))} -m hermes_cli.main \"$@\"\n",
        encoding="utf-8",
    )
    (r32_pub_home / ".local/bin/hermes").chmod(0o755)
    r32_p22_lock_fd = os.open(str(r32_b / ".hermes-update.lock"), os.O_RDWR)
    try:
        fcntl.flock(r32_p22_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        subprocess.run(
            [str(test_launcher)],
            env={**env, "HOME": str(r32_pub_home), "HERMES_HOME": str(r32_pub_home / ".hermes"), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
            check=True,
            stdout=subprocess.DEVNULL,
        )
        assert not r32_pub_ran.exists(), "R32 P2-2: wrapper must gate symlinked venv alias targeting locked checkout B without executing launcher"
    finally:
        fcntl.flock(r32_p22_lock_fd, fcntl.LOCK_UN)
        os.close(r32_p22_lock_fd)
    # - P2-3 & R16/R33 forwarder parity in wrapper: positive control with pinned cd -> legacy-native,
    #   and each individual mutation (true-staged, pyhome, unset-f, cdpath-rel, cd /bin/.., legacy GNU true, NUL stdout) -> packaged.
    r33_ctrl_home = root / "r33-fwd-ctrl"
    r33_ctrl_hh = r33_ctrl_home / ".hermes"
    r33_ctrl_rt = r33_ctrl_hh / "hermes-agent"
    (r33_ctrl_rt / "hermes_cli/subcommands").mkdir(parents=True)
    (r33_ctrl_rt / "pm").mkdir(parents=True)
    (r33_ctrl_rt / ".hermes/bin").mkdir(parents=True)
    (r33_ctrl_rt / "sub").mkdir(parents=True)
    (r33_ctrl_rt / "apps/desktop/release/linux-unpacked/resources").mkdir(parents=True)
    (r33_ctrl_rt / "apps/desktop/release/linux-unpacked/Hermes").write_text("#!/bin/sh\nexit 0\n")
    (r33_ctrl_rt / "apps/desktop/release/linux-unpacked/Hermes").chmod(0o755)
    (r33_ctrl_rt / "apps/desktop/release/linux-unpacked/resources/app.asar").write_text("")
    (r33_ctrl_rt / "hermes_cli/main.py").write_text("# main\n")
    (r33_ctrl_rt / "hermes_cli/subcommands/gateway.py").write_text(
        "def register(sp):\n    sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('status')\n"
    )
    r33_ctrl_real = str(r33_ctrl_rt.resolve())
    r33_ver_hdr = f'if [ "$1" = "--version" ]; then echo "Hermes Agent 1.0.8"; echo "Install directory: {r33_ctrl_real}"; exit 0; fi'
    r33_ctrl_cases = [
        ("ctrl-ok", f"{r33_ver_hdr}\ncd {shlex.quote(r33_ctrl_real)}\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"", "legacy-native"),
        ("true-staged", "exec /usr/bin/true \"$@\"", "packaged"),
        ("pyhome", f"{r33_ver_hdr}\ncd {shlex.quote(r33_ctrl_real)}\nexport PYTHONHOME=/foreign\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"", "packaged"),
        ("unset-f", f"{r33_ver_hdr}\ncd {shlex.quote(r33_ctrl_real)}\nexport PYTHONPATH=/foreign\nunset -f PYTHONPATH\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"", "packaged"),
        ("cdpath-rel", f"{r33_ver_hdr}\ncd {shlex.quote(r33_ctrl_real)}\ncd sub\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"", "packaged"),
        ("pushd", f"{r33_ver_hdr}\ncd {shlex.quote(r33_ctrl_real)}\npushd /usr >/dev/null\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"", "packaged"),
        ("popd", f"{r33_ver_hdr}\ncd {shlex.quote(r33_ctrl_real)}\npopd >/dev/null\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"", "packaged"),
        ("readonly-unset", f"{r33_ver_hdr}\ncd {shlex.quote(r33_ctrl_real)}\nexport PYTHONPATH=/foreign\nreadonly PYTHONPATH\nunset PYTHONPATH\nexec /usr/bin/python3 -P -m hermes_cli.main \"$@\"", "packaged"),
        ("declare-r-unset", f"{r33_ver_hdr}\ncd {shlex.quote(r33_ctrl_real)}\ndeclare -r PYTHONPATH=/foreign\nunset PYTHONPATH || :\nexec /usr/bin/python3 -P -m hermes_cli.main \"$@\"", "packaged"),
        ("nbsp-install-dir", f'if [ "$1" = "--version" ]; then printf "Hermes Agent 1.0.8\\nInstall directory: %s\\302\\240\\n" {shlex.quote(r33_ctrl_real)}; exit 0; fi\ncd {shlex.quote(r33_ctrl_real)}\nexec /usr/bin/python3 -m hermes_cli.main "$@"', "packaged"),
        ("cr-conflict-version", f'if [ "$1" = "--version" ]; then printf "Hermes Agent 1.0.8\\nInstall directory: %s\\nprogress\\rInstall directory: /tmp\\n" {shlex.quote(r33_ctrl_real)}; exit 0; fi\ncd {shlex.quote(r33_ctrl_real)}\nexec /usr/bin/python3 -m hermes_cli.main "$@"', "packaged"),
        ("nul-version", f'if [ "$1" = "--version" ]; then printf "diag\\0\\nInstall directory: %s\\n" {shlex.quote(r33_ctrl_real)}; exit 0; fi\ncd {shlex.quote(r33_ctrl_real)}\nexec /usr/bin/python3 -m hermes_cli.main "$@"', "packaged"),
    ]
    if os.path.islink("/bin"):
        r33_ctrl_cases.append(("cd-bin-dotdot", f"{r33_ver_hdr}\ncd /bin/..\nexec /usr/bin/python3 -m hermes_cli.main \"$@\"", "packaged"))
    for r32_wcase, r32_wbody, r33_wexp in r33_ctrl_cases:
        (r33_ctrl_rt / ".hermes/bin/hermes").write_text(f"#!/bin/sh\n{r32_wbody}\n")
        (r33_ctrl_rt / ".hermes/bin/hermes").chmod(0o755)
        r32_pred = subprocess.check_output(
            [str(test_launcher)],
            env={**env, "HOME": str(r33_ctrl_home), "HERMES_HOME": str(r33_ctrl_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
            text=True,
        ).strip()
        assert r32_pred == r33_wexp, f"R32/R33 ({r32_wcase}): expected {r33_wexp!r}, got {r32_pred!r}"
    # - R33 P2-5: legacy wrapper checkout with GNU true --version banner must be rejected -> packaged.
    r33_ltrue_h = root / "r33-legacy-true-h"
    r33_ltrue_hh = r33_ltrue_h / ".hermes"
    r33_ltrue_rt = r33_ltrue_hh / "hermes-agent"
    (r33_ltrue_rt / "hermes_cli/subcommands").mkdir(parents=True)
    (r33_ltrue_rt / "venv/bin").mkdir(parents=True)
    (r33_ltrue_rt / "apps/desktop/release/linux-unpacked/resources").mkdir(parents=True)
    (r33_ltrue_rt / "apps/desktop/release/linux-unpacked/Hermes").write_text("#!/bin/sh\nexit 0\n")
    (r33_ltrue_rt / "apps/desktop/release/linux-unpacked/Hermes").chmod(0o755)
    (r33_ltrue_rt / "apps/desktop/release/linux-unpacked/resources/app.asar").write_text("")
    (r33_ltrue_rt / "hermes_cli/main.py").write_text("# main\n")
    (r33_ltrue_rt / "hermes_cli/subcommands/gateway.py").write_text(
        "def register(sp):\n    sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('status')\n"
    )
    (r33_ltrue_rt / "venv/bin/hermes").write_text("#!/bin/sh\necho 'true (GNU coreutils) 9.5'\n")
    (r33_ltrue_rt / "venv/bin/hermes").chmod(0o755)
    r33_ltrue_pred = subprocess.check_output(
        [str(test_launcher)],
        env={**env, "HOME": str(r33_ltrue_h), "HERMES_HOME": str(r33_ltrue_hh), "HERMES_DESKTOP_PREDICT_SELECTION": "1"},
        text=True,
    ).strip()
    assert r33_ltrue_pred == "packaged", f"R33 P2-5: legacy non-Hermes --version banner must reject -> packaged, got {r33_ltrue_pred!r}"
    # - R33/R34 P2-2 & P2-9: HERMES_DESKTOP_HERMES conditional forwarder discovering [first, second]
    #   must NOT defer when unlocked (positive control), and MUST defer with HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER
    #   when the SECOND discovered checkout root holds .hermes-update.lock.
    r33_c1 = root / "r33-cli-first"
    r33_c2 = root / "r33-cli-second"
    for r33_c in (r33_c1, r33_c2):
        (r33_c / "hermes_cli").mkdir(parents=True)
        (r33_c / "hermes_cli/main.py").write_text("# c\n")
        (r33_c / ".hermes/bin").mkdir(parents=True)
        (r33_c / ".hermes/bin/hermes").write_text("#!/bin/sh\nexit 0\n")
        (r33_c / ".hermes/bin/hermes").chmod(0o755)
        (r33_c / ".hermes-update.lock").write_text("lock\n")
    r33_cli_fwd = root / "r33-cli-cond-fwd"
    r33_cli_fwd.write_text(
        f"#!/bin/sh\n"
        f"if [ -n \"${{USE_FIRST:-}}\" ]; then exec {shlex.quote(str(r33_c1 / '.hermes/bin/hermes'))} \"$@\"; fi\n"
        f"exec {shlex.quote(str(r33_c2 / '.hermes/bin/hermes'))} \"$@\"\n"
    )
    r33_cli_fwd.chmod(0o755)
    r34_def_dump = root / "r34-def-dump.json"
    orig_fb_r34 = fallback.read_text()
    fallback.write_text(
        "#!/usr/bin/python3\nimport json, os\n"
        f"open({str(r34_def_dump)!r}, 'w').write(json.dumps({{'deferred': os.environ.get('HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER'), 'cli_root': os.environ.get('HERMES_DESKTOP_CLI_CHECKOUT_ROOT')}}))\n"
    )
    fallback.chmod(0o755)
    r33_c2_home = root / "r33-c2-home"
    r33_c2_home.mkdir()
    r34_cli_env = {
        **env,
        "HOME": str(r33_c2_home),
        "HERMES_HOME": str(r33_c2_home / ".hermes"),
        "HERMES_DESKTOP_HERMES": str(r33_cli_fwd),
    }
    try:
        # Positive control: unlocked -> must NOT set deferred update wrapper AND must NOT export ambiguous HERMES_DESKTOP_CLI_CHECKOUT_ROOT
        subprocess.run([str(test_launcher)], env=r34_cli_env, check=True)
        r34_unlocked_data = json.loads(r34_def_dump.read_text())
        assert r34_unlocked_data["deferred"] is None, "R34 P2-9: unlocked HERMES_DESKTOP_HERMES must not set deferred wrapper"
        assert r34_unlocked_data["cli_root"] is None, f"R35: two-root HERMES_DESKTOP_HERMES must not export ambiguous HERMES_DESKTOP_CLI_CHECKOUT_ROOT, got {r34_unlocked_data['cli_root']!r}"
        # Lock the SECOND discovered root (r33_c2) -> MUST defer!
        r33_c2_fd = os.open(str(r33_c2 / ".hermes-update.lock"), os.O_RDWR)
        try:
            fcntl.flock(r33_c2_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            subprocess.run([str(test_launcher)], env=r34_cli_env, check=True)
            r34_got_def = json.loads(r34_def_dump.read_text())["deferred"]
            assert r34_got_def and Path(r34_got_def).resolve() == test_launcher.resolve(), (
                f"R34 P2-2/P2-9: wrapper must set HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER to wrapper path when SECOND discovered root holds lock, got {r34_got_def!r}"
            )
        finally:
            fcntl.flock(r33_c2_fd, fcntl.LOCK_UN)
            os.close(r33_c2_fd)
    finally:
        fallback.write_text(orig_fb_r34)
        fallback.chmod(0o755)

    # R35 AST reachability regressions in hermes-desktop.sh (break inside nested if, while True else, with ... as (a, b))
    r35_ast_rt = root / "r35-ast-rt"
    (r35_ast_rt / "hermes_cli/subcommands").mkdir(parents=True)
    (r35_ast_rt / "hermes_cli/main.py").write_text("# stub\n")
    for r35_label, r35_body, r35_want in (
        ("break-in-nested-if", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    while True:\n        if True:\n            break\n            ep.add_argument('--json', action='store_true')\n", "fail"),
        ("while-true-else", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    while True:\n        break\n    else:\n        ep.add_argument('--json', action='store_true')\n", "fail"),
        ("with-unpack-as", "import contextlib\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    with contextlib.suppress(TypeError) as (a, b):\n        return\n    ep.add_argument('--json', action='store_true')\n", "indeterminate"),
        ("false-and", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    False and ep.add_argument('--json', action='store_true')\n", "fail"),
        ("true-or", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    True or ep.add_argument('--json', action='store_true')\n", "fail"),
        ("ifexp-dead-else", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    None if True else ep.add_argument('--json', action='store_true')\n", "fail"),
        ("empty-listcomp", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    [ep.add_argument('--json', action='store_true') for x in ()]\n", "fail"),
        ("cond-and", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    enabled and ep.add_argument('--json', action='store_true')\n", "indeterminate"),
        ("walrus-cond-fp", "def register(sp, enabled=False):\n    sub = sp.add_parser('gateway').add_subparsers(dest='gateway_command')\n    ep = sub.add_parser('ensure')\n    mp = sub.add_parser('migrate')\n    p = mp\n    enabled and (p := ep)\n    p.add_argument('--json', action='store_true')\n", "indeterminate"),
        ("walrus-cond-fn", "def register(sp, enabled=False):\n    sub = sp.add_parser('gateway').add_subparsers(dest='gateway_command')\n    ep = sub.add_parser('ensure')\n    mp = sub.add_parser('migrate')\n    p = ep\n    enabled and (p := mp)\n    p.add_argument('--json', action='store_true')\n", "indeterminate"),
        ("walrus-cond-flag-fp", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag = '--other'\n    enabled and (flag := '--json')\n    ep.add_argument(flag, action='store_true')\n", "indeterminate"),
        ("walrus-cond-flag-fn", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag = '--json'\n    enabled and (flag := '--other')\n    ep.add_argument(flag, action='store_true')\n", "indeterminate"),
        ("walrus-uncond-override", "def register(sp, enabled=False):\n    sub = sp.add_parser('gateway').add_subparsers(dest='gateway_command')\n    ep = sub.add_parser('ensure')\n    mp = sub.add_parser('migrate')\n    p = mp\n    enabled and (p := ep)\n    p = ep\n    p.add_argument('--json', action='store_true')\n", "ok"),
        ("if-cond-rebind-fp", "def register(sp, enabled=False):\n    sub = sp.add_parser('gateway').add_subparsers(dest='gateway_command')\n    ep = sub.add_parser('ensure')\n    mp = sub.add_parser('migrate')\n    p = mp\n    if enabled:\n        p = ep\n    p.add_argument('--json', action='store_true')\n", "indeterminate"),
        ("branch-may-alias-fn", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    alias = ['--other']\n    if enabled:\n        alias = flags\n    alias[0] = '--yaml'\n    ep.add_argument(*flags, action='store_true')\n", "indeterminate"),
        ("branch-may-alias-fp", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    alias = flags\n    if enabled:\n        alias = ['--other']\n    alias[0] = '--yaml'\n    ep.add_argument(*flags, action='store_true')\n", "indeterminate"),
        ("walrus-may-alias", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    alias = ['--other']\n    enabled and (alias := flags)\n    alias[0] = '--yaml'\n    ep.add_argument(*flags, action='store_true')\n", "indeterminate"),
        ("helper-cond-flag", "def _flag(p, f, help=''):\n    p.add_argument(f, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag = '--other'\n    enabled and (flag := '--json')\n    _flag(ep, flag, help='test')\n", "indeterminate"),
        ("ifexp-alias-append", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['-j']\n    alias = flags if enabled else []\n    alias.append('--json')\n    _flag(ep, *flags, help='Output')\n", "indeterminate"),
        ("shortcircuit-clear", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    enabled and flags.clear()\n    _flag(ep, '-j', *flags, help='Output')\n", "indeterminate"),
        ("cond-flag-in-list", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag = '--other'\n    enabled and (flag := '--json')\n    flags = [flag]\n    _flag(ep, *flags, help='Output')\n", "indeterminate"),
        ("helper-arg-cond-snap", "def _flag(p, f, help=''):\n    p.add_argument(f, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag = '--other'\n    enabled and (flag := '--json')\n    _flag(ep, flag, help=(flag := 'Output'))\n", "indeterminate"),
        ("alias-or-empty-direct", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    alias = flags or []\n    ep.add_argument('-j', *alias, action='store_true')\n", "indeterminate"),
        ("alias-ifexp-empty-direct", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    alias = flags if enabled else []\n    ep.add_argument('-j', *alias, action='store_true')\n", "indeterminate"),
        ("cond-flag-append", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag = '--other'\n    enabled and (flag := '--json')\n    flags = []\n    flags.append(flag)\n    ep.add_argument(*flags, action='store_true')\n", "indeterminate"),
        ("cond-flag-extend", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag = '--other'\n    enabled and (flag := '--json')\n    flags = []\n    flags.extend([flag])\n    ep.add_argument(*flags, action='store_true')\n", "indeterminate"),
        ("cond-flag-iadd", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag = '--other'\n    enabled and (flag := '--json')\n    flags = []\n    flags += [flag]\n    ep.add_argument(*flags, action='store_true')\n", "indeterminate"),
        ("const-fold-ifexp-alias", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    alias = flags if True else []\n    ep.add_argument('-j', *alias, action='store_true')\n", "ok"),
        ("const-fold-or-literal", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    other = []\n    alias = ['--json'] or other\n    ep.add_argument('-j', *alias, action='store_true')\n", "ok"),
        ("const-fold-empty-or-flags", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    alias = [] or flags\n    ep.add_argument('-j', *alias, action='store_true')\n", "ok"),
        ("const-fold-true-and-flags", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    alias = True and flags\n    ep.add_argument('-j', *alias, action='store_true')\n", "ok"),
        ("slice-or-other", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    other = []\n    alias = flags[:] or other\n    ep.add_argument('-j', *alias, action='store_true')\n", "indeterminate"),
        ("copy-or-other", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    other = []\n    alias = flags.copy() or other\n    ep.add_argument('-j', *alias, action='store_true')\n", "indeterminate"),
        ("list-call-or-other", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    other = []\n    alias = list(flags) or other\n    ep.add_argument('-j', *alias, action='store_true')\n", "indeterminate"),
        ("slice-single-branch", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    alias = flags[:]\n    ep.add_argument('-j', *alias, action='store_true')\n", "indeterminate"),
        ("starred-slice-direct", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['--json']\n    ep.add_argument('-j', *flags[:], action='store_true')\n", "indeterminate"),
        ("clean-slice-or-empty-fail", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    other = ['--verbose']\n    alias = other[:] or []\n    ep.add_argument('-v', *alias, action='store_true')\n", "fail"),
        ("cond-opts-extend", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    opts = ['--other']\n    enabled and (opts := ['--json'])\n    flags = []\n    flags.extend(opts)\n    ep.add_argument('-j', *flags, action='store_true')\n", "indeterminate"),
        ("cond-opts-iadd", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    opts = ['--other']\n    enabled and (opts := ['--json'])\n    flags = []\n    flags += opts\n    ep.add_argument('-j', *flags, action='store_true')\n", "indeterminate"),
        ("cond-opts-extend-star", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    opts = ['--other']\n    enabled and (opts := ['--json'])\n    flags = []\n    flags.extend([*opts])\n    ep.add_argument('-j', *flags, action='store_true')\n", "indeterminate"),
        ("helper-inline-star-list", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    _flag(ep, *['-j', '--json'], help='test')\n", "ok"),
        ("helper-inline-star-tuple", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    _flag(ep, *('-j', '--json'), help='test')\n", "ok"),
        ("helper-inline-star-nested-slice", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    opts = ['--json']\n    _flag(ep, *['-j', *opts[:]], help='test')\n", "indeterminate"),
        ("helper-const-ifexp-arg", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    _flag(ep, '--json' if True else '--no-json', help='test')\n", "ok"),
        ("helper-const-or-arg", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    _flag(ep, '--json' or '--verbose', help='test')\n", "ok"),
        ("helper-cond-ifexp-arg", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    _flag(ep, '--json' if enabled else '--verbose', help='test')\n", "indeterminate"),
        ("direct-const-ifexp-arg", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    ep.add_argument('--json' if True else '--verbose', action='store_true')\n", "ok"),
        ("direct-cond-ifexp-arg", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    ep.add_argument('--json' if enabled else '--verbose', action='store_true')\n", "indeterminate"),
        ("indexed-elem-in-list", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    opts = ['--json']\n    flags = ['-j', opts[0]]\n    ep.add_argument(*flags, action='store_true')\n", "ok"),
        ("const-fold-unpack-ifexp", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    opts = ['--json']\n    flags, other = (opts, []) if True else ([], opts)\n    ep.add_argument('-j', *flags, action='store_true')\n", "ok"),
        ("cond-unpack-ifexp", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    opts = ['--json']\n    flags, other = (opts, []) if enabled else ([], opts)\n    ep.add_argument('-j', *flags, action='store_true')\n", "indeterminate"),
        ("helper-post-star-json", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    other = ['-j']\n    _flag(ep, *other, '--json', help='test')\n", "indeterminate"),
        ("helper-starred-parser-and-flag", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    _flag(*[ep, '-j', '--json'], help='JSON')\n", "ok"),
        ("dyn-subscript-scalar", "def register(sp, i=0):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    opts = ['--json', '--verbose']\n    flag = opts[i]\n    ep.add_argument(flag, action='store_true')\n", "indeterminate"),
        ("literal-tuple-subscript-in-list", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['-j', ('--json', '--verbose')[0]]\n    ep.add_argument(*flags, action='store_true')\n", "ok"),
        ("literal-tuple-dyn-subscript-in-list", "def register(sp, i=0):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['-j', ('--json', '--verbose')[i]]\n    ep.add_argument(*flags, action='store_true')\n", "indeterminate"),
        ("copy-subscript-in-list", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    opts = ['--json', '--verbose']\n    flags = ['-j', opts.copy()[0]]\n    ep.add_argument(*flags, action='store_true')\n", "indeterminate"),
        ("const-str-concat-flag", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag = '--' + 'json'\n    ep.add_argument(flag, action='store_true')\n", "ok"),
        ("clean-literal-tuple-subscript-fail", "def register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flags = ['-v', ('--verbose', '--quiet')[0]]\n    ep.add_argument(*flags, action='store_true')\n", "fail"),
        ("helper-stored-tuple-star", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = (ep, '-j', '--json')\n    _flag(*args, help='JSON')\n", "ok"),
        ("helper-stored-list-star", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '-j', '--json']\n    _flag(*args, help='JSON')\n", "ok"),
        ("helper-stored-tuple-clean-fail", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = (ep, '-v', '--verbose')\n    _flag(*args, help='verbose')\n", "fail"),
        ("helper-stored-tuple-cond", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = (ep, '-j', '--json') if enabled else (ep, '-v')\n    _flag(*args, help='JSON')\n", "indeterminate"),
        ("cond-dyn-subscript-scalar", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, i=0, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    opts = ['--json', '--verbose']\n    flag = opts[i] if enabled else '--quiet'\n    _flag(ep, flag, help='format')\n", "indeterminate"),
        ("cond-copy-subscript-scalar", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    opts = ['--json', '--verbose']\n    flag = opts.copy()[0] if enabled else '--quiet'\n    _flag(ep, flag, help='format')\n", "indeterminate"),
        ("nested-const-concat-fold", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag = '--' + ('json', 'verbose')[0]\n    _flag(ep, flag, help='format')\n", "ok"),
        ("dyn-str-concat-arg", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, enabled=False):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    name = 'json' if enabled else 'quiet'\n    _flag(ep, '--' + name, help='format')\n", "indeterminate"),
        ("dyn-fstring-flag", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, name='json'):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    _flag(ep, f'--{name}', help='format')\n", "indeterminate"),
        ("dyn-help-fstring-clean-fail", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, x='foo'):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    _flag(ep, '--verbose', help=f'Show {x}')\n", "fail"),
        ("helper-copied-ens-list", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '-j', '--json']\n    copied = args.copy()\n    _flag(*copied, help='JSON')\n", "indeterminate"),
        ("helper-sliced-ens-list", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '-j', '--json']\n    copied = args[:]\n    _flag(*copied, help='JSON')\n", "indeterminate"),
        ("helper-append-ens-list", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = []\n    args.append(ep)\n    args.append('--json')\n    _flag(*args, help='JSON')\n", "indeterminate"),
        ("helper-extend-ens-list", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = []\n    args.extend([ep, '--json'])\n    _flag(*args, help='JSON')\n", "indeterminate"),
        ("helper-insert-ens-list", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = ['--json']\n    args.insert(0, ep)\n    _flag(*args, help='JSON')\n", "indeterminate"),
        ("helper-subscr-ens-list", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [None, '--json']\n    args[0] = ep\n    _flag(*args, help='JSON')\n", "indeterminate"),
        ("helper-iadd-ens-list", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = []\n    args += [ep, '--json']\n    _flag(*args, help='JSON')\n", "indeterminate"),
        ("aliased-str-concat", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    prefix = '--'\n    suffix = 'json'\n    p, s = prefix, suffix\n    _flag(ep, p + s, help='JSON')\n", "indeterminate"),
        ("clean-list-concat-fail", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    a = ['-v']\n    b = ['--verbose']\n    flags = a + b\n    ep.add_argument(*flags, action='store_true')\n", "fail"),
        ("external-helper-ens-escape", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    external_add_flags(ep)\n", "indeterminate"),
        ("copied-ens-list-iadd", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    base = [ep]\n    args = base.copy()\n    args += ['--json']\n    _flag(*args)\n", "indeterminate"),
        ("indexed-ens-and-flag-helper", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '--json']\n    _flag(args[0], args[1])\n", "ok"),
        ("indexed-ens-clean-fail", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '--verbose']\n    _flag(args[0], args[1])\n", "fail"),
        ("indexed-ens-assigned", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '--json']\n    p = args[0]\n    _flag(p, args[1])\n", "ok"),
        ("unpack-ens-seq", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '--json']\n    p, f = args\n    _flag(p, f)\n", "indeterminate"),
        ("for-loop-ens-seq", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    for p in (ep,):\n        p.add_argument('--json', action='store_true')\n", "indeterminate"),
        ("dict-subscript-ens", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    d = {'p': ep}\n    _flag(d['p'], '--json')\n", "indeterminate"),
        ("tuple-unpack-indexed-ens", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '--json']\n    p, f = args[0], args[1]\n    _flag(p, f, help='JSON')\n", "ok"),
        ("tuple-unpack-indexed-clean-fail", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '--verbose']\n    p, f = args[0], args[1]\n    _flag(p, f, help='verbose')\n", "fail"),
        ("insert-shifts-ens-index", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep]\n    args.insert(0, '--json')\n    _flag(args[1], args[0], help='JSON')\n", "indeterminate"),
        ("pop-ens-arg", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep]\n    _flag(args.pop(), '--json', help='JSON')\n", "indeterminate"),
        ("pop-ens-unpack", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '--json']\n    p, f = args.pop(0), args.pop(0)\n    _flag(p, f, help='JSON')\n", "indeterminate"),
        ("ifexp-ens-bind", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp, cond=True):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    p = ep if cond else None\n    _flag(p, '--json', help='JSON')\n", "indeterminate"),
        ("nested-list-ens-json", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '--json']\n    nested = [args]\n    _flag(nested[0][0], nested[0][1], help='JSON')\n", "indeterminate"),
        ("nested-tuple-unpack-ens", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [ep, '--json']\n    _, (p, f) = 1, args\n    _flag(p, f, help='JSON')\n", "indeterminate"),
        ("listcomp-ens-seq", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    args = [p for p in [ep]]\n    _flag(args[0], '--json', help='JSON')\n", "indeterminate"),
        ("starred-flag-unpack", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag, *rest = '--json', '--verbose'\n    ep.add_argument(flag, action='store_true')\n", "indeterminate"),
        ("starred-flag-unpack-clean-fail", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    flag, *rest = '--verbose', '--debug'\n    ep.add_argument(flag, action='store_true')\n", "fail"),
        ("swap-ens-seq-ok", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    sub = sp.add_parser('gateway').add_subparsers(dest='gateway_command')\n    ep = sub.add_parser('ensure')\n    op = sub.add_parser('status')\n    a = (ep, '--json')\n    b = (op, '--json')\n    a, b = b, a\n    _flag(*b)\n", "ok"),
        ("swap-ens-seq-fail", "def _flag(p, *args, help=''):\n    p.add_argument(*args, action='store_true', help=help)\ndef register(sp):\n    sub = sp.add_parser('gateway').add_subparsers(dest='gateway_command')\n    ep = sub.add_parser('ensure')\n    op = sub.add_parser('status')\n    a = (op, '--json')\n    b = (ep, '--json')\n    a, b = b, a\n    _flag(*b)\n", "fail"),
        ("for-loop-flag-iter", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    for flag in ['--json', '--verbose']:\n        ep.add_argument(flag, action='store_true')\n", "indeterminate"),
        ("for-loop-flag-tuple-iter", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    for flag, h in [('--json', 'JSON'), ('--verbose', 'Verbose')]:\n        ep.add_argument(flag, action='store_true', help=h)\n", "indeterminate"),
        ("for-loop-flag-clean-fail", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    for flag in ['--verbose', '--quiet']:\n        ep.add_argument(flag, action='store_true')\n", "fail"),
        ("bound-add-argument-method", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    add = ep.add_argument\n    add('--json', action='store_true')\n", "indeterminate"),
        ("bound-add-argument-clean-fail", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    add = ep.add_argument\n    add('--verbose', action='store_true')\n", "fail"),
        ("nested-closure-helper-called", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    def add_output():\n        ep.add_argument('--json', action='store_true')\n    add_output()\n", "indeterminate"),
        ("nested-closure-helper-uncalled-fail", "def register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    def add_output():\n        ep.add_argument('--json', action='store_true')\n", "fail"),
        ("nested-closure-other-parser-fail", "def register(sp):\n    sub = sp.add_parser('gateway').add_subparsers(dest='gateway_command')\n    ep = sub.add_parser('ensure')\n    op = sub.add_parser('status')\n    def add_output():\n        op.add_argument('--json', action='store_true')\n    add_output()\n", "fail"),
        ("helper-default-json-arg", "def add_output(parser, flag='--json'):\n    parser.add_argument(flag, action='store_true')\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    add_output(ep)\n", "ok"),
        ("helper-default-json-overridden-fail", "def add_output(parser, flag='--json'):\n    parser.add_argument(flag, action='store_true')\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    add_output(ep, '--verbose')\n", "fail"),
        ("helper-default-verbose-fail", "def add_output(parser, flag='--verbose'):\n    parser.add_argument(flag, action='store_true')\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    add_output(ep)\n", "fail"),
        ("bound-add-helper-forwarded-star", "def _flag(parser, *names, help='', **kw):\n    add = parser.add_argument\n    add(*names, action='store_true', help=help, **kw)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    _flag(ep, '-j', '--json', help='JSON')\n", "indeterminate"),
        ("bound-add-helper-forwarded-clean-fail", "def _flag(parser, *names, help='', **kw):\n    add = parser.add_argument\n    add(*names, action='store_true', help=help, **kw)\ndef register(sp):\n    ep = sp.add_parser('gateway').add_subparsers(dest='gateway_command').add_parser('ensure')\n    _flag(ep, '-v', '--verbose', help='Verbose')\n", "fail"),
    ):
        (r35_ast_rt / "hermes_cli/subcommands/gateway.py").write_text(r35_body)
        r35_out = subprocess.check_output([str(test_launcher)], env={**env, "HERMES_DESKTOP_CHECK_COMPAT_ROOT": str(r35_ast_rt)}, text=True).strip()
        assert r35_out == r35_want, f"R35 AST ({r35_label}): expected {r35_want!r}, got {r35_out!r}"

    check_namespace_failure()

    gate = ["bash", str(destination), "--self-test-gate", "--install-root", str(runtime),
            "--relaunch-target", str(executable)]
    executable.touch()
    executable.chmod(0o755)
    assert subprocess.check_output(gate, env=env, text=True).strip() == "relaunch"
    assert subprocess.check_output(gate, env={**env, "TEST_NAMESPACE_RESULT": "1"}, text=True).startswith("manual:")
    gate[-1] = "/opt/hermes-desktop/Hermes"
    assert subprocess.check_output(gate, env=env, text=True).startswith("skew:")
print("PASS: desktop settings, environment, native/fallback namespace sandbox and updater gate")
