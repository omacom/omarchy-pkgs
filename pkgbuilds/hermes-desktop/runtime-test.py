"""Check launch settings and sandbox gates without running Hermes or sudo."""
import ast
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import termios
import time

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
    (module / "main_desktop.py").write_text('raise ImportError("incomplete Python dependencies")\n')
    check_launch([url], wayland, ["--ozone-platform=wayland", url], ignore="1")
    shutil.rmtree(runtime / "venv")
    check_launch(overrides={"ELECTRON_RUN_AS_NODE": "1", "PYTHONPATH": "/invalid", "PYTHONHOME": "/invalid"},
                 ignore="1")
    check_namespace_failure()

    gate = ["bash", str(destination), "--self-test-gate", "--install-root", str(runtime),
            "--relaunch-target", str(executable)]
    executable.touch()
    executable.chmod(0o755)
    assert subprocess.check_output(gate, env=env, text=True).strip() == "relaunch"
    assert subprocess.check_output(gate, env={**env, "TEST_NAMESPACE_RESULT": "1"}, text=True).startswith("manual:")
    gate[-1] = "/opt/hermes-desktop/Hermes"
    assert subprocess.check_output(gate, env=env, text=True).startswith("skew:")

    # Verify scripts/install.sh installs the systemd gateway service non-interactively
    # without hanging on hidden prompts when run under a controlling terminal.
    install_script = source / "scripts/install.sh"
    subprocess.run(["bash", "-n", str(install_script)], check=True)
    gw_home = root / "gateway-home"
    gw_hermes_home = gw_home / ".hermes"
    gw_runtime = gw_hermes_home / "hermes-agent"
    gw_runtime.mkdir(parents=True)
    (gw_hermes_home / ".env").write_text("TELEGRAM_BOT_TOKEN=test-token\n")
    gw_bin = root / "gateway-bin"
    gw_bin.mkdir()
    gw_systemctl = gw_bin / "systemctl"
    gw_systemctl.write_text("#!/bin/sh\nexit 0\n")
    gw_systemctl.chmod(0o755)
    gw_log = root / "gateway-calls.jsonl"
    gw_hermes = gw_bin / "hermes"
    gw_hermes.write_text(f"#!{sys.executable}\n" + '''import json, os, sys
from pathlib import Path
entry = {
    "args": sys.argv[1:],
    "stdin_isatty": sys.stdin.isatty(),
    "stderr_isatty": sys.stderr.isatty(),
}
with Path(os.environ["TEST_GW_LOG"]).open("a") as fh:
    fh.write(json.dumps(entry) + "\\n")
if sys.argv[1:3] == ["gateway", "install"] and sys.stdin.isatty():
    if "--start-now" not in sys.argv and "--no-start-now" not in sys.argv:
        input("Start the gateway now after installing the service? [Y/n]: ")
    if "--start-on-login" not in sys.argv and "--no-start-on-login" not in sys.argv:
        input("Start the gateway automatically on login/boot with systemd? [Y/n]: ")
    input("Remove the legacy unit(s) before installing? [Y/n]: ")
''')
    gw_hermes.chmod(0o755)

    master_fd, slave_fd = pty.openpty()

    def attach_ctty():
        fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

    gw_env = {
        "HOME": str(gw_home),
        "PATH": f"{gw_bin}:/usr/bin:/bin",
        "TERM": "dumb",
        "TEST_GW_LOG": str(gw_log),
    }
    proc = None
    try:
        try:
            proc = subprocess.Popen(
                ["bash", str(install_script), "--stage", "gateway",
                 "--dir", str(gw_runtime), "--hermes-home", str(gw_hermes_home)],
                stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                env=gw_env, start_new_session=True, preexec_fn=attach_ctty, close_fds=True,
            )
        finally:
            os.close(slave_fd)
        answered = False
        transcript = bytearray()
        deadline = time.monotonic() + 10.0
        while (remaining := deadline - time.monotonic()) > 0:
            ready, _, _ = select.select([master_fd], [], [], min(0.1, remaining))
            if ready:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                transcript.extend(chunk)
                if not answered and b"install the gateway as a background service" in transcript:
                    os.write(master_fd, b"y\n")
                    answered = True
            elif proc.poll() is not None:
                break
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
            raise AssertionError(
                f"gateway install stage hung waiting for input:\n{transcript.decode(errors='replace')}"
            ) from None
    finally:
        os.close(master_fd)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    decoded = transcript.decode(errors="replace")
    assert answered and proc.returncode == 0, f"rc={proc.returncode}, answered={answered}\n{decoded}"
    assert "Gateway service installed" in decoded and "Gateway started!" in decoded, decoded
    gw_calls = [json.loads(line) for line in gw_log.read_text().splitlines()]
    assert gw_calls == [
        {"args": ["gateway", "install", "--no-start-now", "--start-on-login"],
         "stdin_isatty": False, "stderr_isatty": True},
        {"args": ["gateway", "start"], "stdin_isatty": True, "stderr_isatty": False},
    ], gw_calls
print("PASS: desktop settings, environment, native/fallback namespace sandbox, updater gate and gateway installer")
