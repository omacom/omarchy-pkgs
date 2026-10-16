"""Check launch settings and sandbox gates without running Hermes or sudo."""
import ast
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

source, patch_file, launcher = map(Path, sys.argv[1:])
with tempfile.TemporaryDirectory(prefix="hermes-runtime-check-") as temporary:
    root = Path(temporary)
    destination = root / "scripts/desktop-update/posix.sh"
    destination.parent.mkdir(parents=True)
    shutil.copyfile(source / "scripts/desktop-update/posix.sh", destination)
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
    "args": sys.argv[1:], "home": os.environ["HERMES_HOME"],
    "store": os.environ["HERMES_DESKTOP_PASSWORD_STORE"],
    "gpu": os.environ.get("HERMES_DESKTOP_DISABLE_GPU"),
    "ozone": os.environ.get("ELECTRON_OZONE_PLATFORM_HINT"),
    "cwd": os.environ.get("HERMES_DESKTOP_CWD"),
    "a11y": os.environ.get("HERMES_DESKTOP_RENDERER_ACCESSIBILITY"),
    "ignore": os.environ.get("HERMES_DESKTOP_IGNORE_EXISTING"),
    "root": os.environ.get("HERMES_DESKTOP_HERMES_ROOT"),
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
                         and target.id in ("_LINUX_PASSWORD_STORES", "_GPU_FLAG_WORDS")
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
    notify = mock_bin / "notify-send"
    notify.write_text('#!/bin/bash\nprintf \'%s\\n\' "$@" >>"${TEST_NOTIFICATIONS:-/dev/null}"\n')
    notify.chmod(0o755)
    cli = runtime / "venv/bin/hermes"
    cli.parent.mkdir(parents=True)
    cli.write_text(forbidden)
    cli.chmod(0o755)
    (cli.parent / "python").symlink_to(sys.executable)
    # The launcher used to call Omarchy's installer on every start; a launcher
    # that reaches for it, or for sudo, fails here.
    for command in ("sudo", "omarchy-install-hermes-cli"):
        target = mock_bin / command
        target.write_text(forbidden)
        target.chmod(0o755)

    output = root / "launch.json"
    forbidden_output = root / "forbidden"
    env = {"HOME": str(home), "PATH": f"{mock_bin}:/usr/bin:/bin",
           "TEST_OUTPUT": str(output), "TEST_FORBIDDEN": str(forbidden_output)}
    launch = ["bash", str(launcher.resolve())]

    def check_launch(args=(), overrides=None, expected_args=(), store="gnome-libsecret", gpu=None, ozone=None,
                     a11y=None, ignore=None):
        subprocess.run(launch + list(args), env={**env, **(overrides or {})}, cwd=home, check=True)
        result = json.loads(output.read_text())
        app = result.pop("app")
        assert result == {"args": ["--disable-setuid-sandbox", *expected_args],
                          "home": str(home / ".hermes"), "store": store, "gpu": gpu,
                          "ozone": ozone, "cwd": str(home), "a11y": a11y, "ignore": ignore, "root": None,
                          "inherited": []}, result
        assert not forbidden_output.exists(), "launcher invoked the Omarchy installer or sudo"
        output.unlink()
        return app

    wayland = {"WAYLAND_DISPLAY": "wayland-1"}
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"])
    # The runtime's own app finds its runtime unaided; an explicit request to skip it still passes through.
    check_launch(overrides={**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "1"},
                 expected_args=["--ozone-platform=wayland"], ignore="1")
    url = "hermes://open?text=a%20b"
    check_launch(["--ozone-platform=x11", url], {**wayland, "HERMES_DESKTOP_PASSWORD_STORE": "kwallet6"},
                 ["--ozone-platform=x11", url], store="kwallet6")
    check_launch(overrides={"HERMES_HOME": str(home / ".hermes/profiles/work"),
                            "HERMES_DESKTOP_DISABLE_GPU": "1"}, gpu="1")
    check_launch(overrides={"ELECTRON_RUN_AS_NODE": "1", "PYTHONPATH": "/invalid", "PYTHONHOME": "/invalid"})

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
    config.write_text(json.dumps({"desktop": {"electron_flags": ["--ozone-platform=x11"], "disable_gpu": False}}))
    check_launch(overrides=wayland, expected_args=["--ozone-platform=x11"], gpu="0")
    # New upstream revisions expose the same helper from main_desktop instead.
    (module / "main_desktop.py").write_text(helper)
    (module / "main.py").write_text('raise AssertionError("old helper import after update")\n')
    check_launch([url], wayland, ["--ozone-platform=x11", url], gpu="0")
    # Later runtimes return a fifth option, the renderer accessibility switch.
    (module / "main_desktop.py").write_text(helper + '''
_first_four = _desktop_launch_options
def _desktop_launch_options():
    from hermes_cli.config import load_config
    return (*_first_four(), load_config()["desktop"].get("renderer_accessibility", True))
''')
    check_launch([url], wayland, ["--ozone-platform=x11", url], gpu="0")
    config.write_text(json.dumps({"desktop": {"renderer_accessibility": False}}))
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"], a11y="0")
    check_launch(overrides={**wayland, "HERMES_DESKTOP_RENDERER_ACCESSIBILITY": "1"},
                 expected_args=["--ozone-platform=wayland"], a11y="1")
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
        f"def committed_venv(project_root): return Path({str(environment)!r})\n")
    command = [str(store_python), "-I", "-c", "import sys"]
    bootstrap = ("import json, sys\n"
                 "if sys.argv[1:] == ['--print-runtime-command']:\n"
                 f"    print(json.dumps({command!r}))\n"
                 "else:\n"
                 "    raise SystemExit('unexpected CLI invocation')")
    shim = runtime / ".hermes/bin/hermes"
    shim.parent.mkdir(parents=True)
    shim.write_text(f'#!/bin/sh\nexec {shlex.join([str(store_python), "-I", "-c", bootstrap])} "$@"\n')
    shim.chmod(0o755)
    config.write_text(json.dumps({"desktop": {"disable_gpu": True}}))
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

    check_namespace_failure()
    # Exercise the real fallback branch with only its absolute app path redirected.
    fallback = root / "packaged-Hermes"
    shutil.copyfile(executable, fallback)
    fallback.chmod(0o755)
    fallback_launcher = root / "fallback-launcher"
    fallback_launcher.write_text(launcher.read_text().replace("/opt/hermes-desktop/Hermes", str(fallback)))
    launch = ["bash", str(fallback_launcher)]
    executable.unlink()
    # Only the packaged app is told to skip an existing Hermes, unless the environment already says.
    check_launch([url], wayland, ["--ozone-platform=wayland", url], ignore="1")
    check_launch([url], {**wayland, "HERMES_DESKTOP_IGNORE_EXISTING": "0"}, ["--ozone-platform=wayland", url],
                 ignore="0")
    # A checkout with a command still opens the packaged app, marker or not.
    (runtime / ".git").mkdir()
    check_launch([url], wayland, ["--ozone-platform=wayland", url], ignore="1")
    (runtime / ".git").rmdir()
    (module / "main_desktop.py").write_text('raise ImportError("incomplete Python dependencies")\n')
    check_launch([url], wayland, ["--ozone-platform=wayland", url], ignore="1")
    shutil.rmtree(runtime / "venv")
    check_launch(overrides={"ELECTRON_RUN_AS_NODE": "1", "PYTHONPATH": "/invalid", "PYTHONHOME": "/invalid"},
                 ignore="1")
    # A checkout with neither command nor bootstrap marker is a bootstrap that
    # stopped early: refused with guidance on stderr and as a notification, not
    # handed to the packaged app, which would update it to today's main and set
    # it up with this release's installer, over and over. The marker, as the
    # finished bootstrap writes it, opens the packaged app as before.
    (runtime / ".git").mkdir()
    notifications = root / "notifications"
    for args in ([], [url]):
        result = subprocess.run(launch + args, env={**env, **wayland, "TEST_NOTIFICATIONS": str(notifications)},
                                capture_output=True, text=True)
        assert result.returncode != 0 and "omarchy install hermes cli --now" in result.stderr, result
        assert "omarchy install hermes cli --now" in notifications.read_text()
        assert not output.exists() and not forbidden_output.exists()
        notifications.unlink()
    (runtime / ".hermes-bootstrap-complete").touch()
    check_launch(overrides=wayland, expected_args=["--ozone-platform=wayland"], ignore="1")
    (runtime / ".hermes-bootstrap-complete").unlink()
    (runtime / ".git").rmdir()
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
