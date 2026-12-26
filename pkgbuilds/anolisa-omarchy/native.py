#!/usr/bin/python3
"""Enable the package-owned plugin for the current desktop user."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

import runtime
import setup

PLUGIN = Path("/usr/lib/anolisa-omarchy/plugin")
SERVICE_OVERRIDE = Path("/etc/systemd/system") / runtime.SERVICE
MARKER = ".anolisa-omarchy-system-package"
LOADER = b'import "file:///usr/lib/anolisa-omarchy/plugin" as Anolisa\n\nAnolisa.Widget {}\n'


def entry() -> Path:
    # Omarchy's registry uses HOME even when XDG_CONFIG_HOME is set.
    return Path.home() / ".config/omarchy/plugins" / runtime.APP_ID


def owned_entry(path: Path) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False
    files = list(path.iterdir())
    # The manifest can come from an older release; the marker and loader identify us.
    return (
        {item.name for item in files} == {MARKER, "manifest.json", "Widget.qml"}
        and all(item.is_file() and not item.is_symlink() for item in files)
        and (path / MARKER).read_bytes() == b"anolisa-omarchy\n"
        and (path / "Widget.qml").read_bytes() == LOADER
    )


def checked(*command: str) -> None:
    subprocess.run(command, check=True, timeout=30)


def wait_for(check, message: str):
    # Service startup and plugin registration finish asynchronously.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.2)
    raise ValueError(message)


def enable() -> None:
    # Check for standalone installs and service overrides before changing any user files.
    destination = entry()
    present = destination.exists() or destination.is_symlink()
    if present and not owned_entry(destination):
        raise ValueError("Another plugin uses community.anolisa. Remove it before enabling this package.")
    if (Path.home() / ".local/bin/anolisa-omarchy").exists():
        raise ValueError("A user installation exists. Remove its launcher before enabling this package.")
    if SERVICE_OVERRIDE.exists() or SERVICE_OVERRIDE.is_symlink():
        raise ValueError("A custom safety service exists in /etc/systemd/system. Migrate it first.")

    paths = runtime.locations()
    runtime.configure(paths)
    with setup.lock(paths["run"]):
        checked("sudo", "systemctl", "enable", "--now", runtime.SERVICE)
        wait_for(lambda: runtime.healthy(paths), "The safety service is not ready. Run anolisa-omarchy doctor.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Omarchy rejects symlinks. This user's small QML loader opens the
        # panel under /usr, so package upgrades reach every enabled user.
        with tempfile.TemporaryDirectory(prefix=".anolisa-", dir=destination.parent) as work:
            staged = Path(work) / runtime.APP_ID
            staged.mkdir()
            (staged / "manifest.json").write_bytes((PLUGIN / "manifest.json").read_bytes())
            (staged / "Widget.qml").write_bytes(LOADER)
            (staged / MARKER).write_bytes(b"anolisa-omarchy\n")
            checked("omarchy", "plugin", "validate", str(staged))
            # Keep the current loader until the desktop confirms the new view has loaded.
            previous = Path(work) / "previous"
            if present:
                destination.rename(previous)
            activate(staged, destination, previous)
    print("ANOLISA is enabled. Open it in the top bar to configure cosh and Qoder.")


def activate(staged: Path, destination: Path, previous: Path) -> None:
    """Restore the previous loader if desktop registration or view loading fails."""
    published = False
    enable_attempted = False
    was_enabled = False
    try:
        staged.rename(destination)
        published = True
        checked("omarchy-shell", "shell", "rescanPlugins")

        def registered() -> dict | None:
            plugins = runtime.invoke(["omarchy", "plugin", "list", "--json"]) or []
            return next((item for item in plugins if item["id"] == runtime.APP_ID), None)

        def view_ready() -> bool:
            # A closed popup still reports "opened": false once its QML is running.
            report = runtime.invoke(["omarchy-shell", runtime.APP_ID, "status"])
            return isinstance(report, dict) and "opened" in report

        current = wait_for(registered, "The desktop did not discover the plugin. Check your Omarchy session.")
        was_enabled = current.get("enabled", False)
        enable_attempted = True
        # Let Omarchy preserve an existing position or use the manifest's default.
        checked("omarchy", "plugin", "enable", runtime.APP_ID)
        wait_for(view_ready, "The plugin view did not load. Check the Omarchy logs.")
    except BaseException:
        # The desktop saves the enabled flag separately from the loader files.
        # Undo our enable attempt only if the panel was disabled when we started.
        if enable_attempted and not was_enabled:
            try:
                checked("omarchy", "plugin", "disable", runtime.APP_ID)
            except (OSError, subprocess.SubprocessError):
                print("Could not restore the panel state. Run: omarchy plugin disable community.anolisa",
                      file=sys.stderr)
        if published:
            shutil.rmtree(destination)
        if previous.exists():
            previous.rename(destination)
        subprocess.run(["omarchy-shell", "shell", "rescanPlugins"], timeout=30, check=False)
        raise


def disable() -> None:
    # Remove only this user's panel. Other users may still need the shared service.
    destination = entry()
    if not destination.exists() and not destination.is_symlink():
        print("Your ANOLISA panel is already disabled.")
        return
    if not owned_entry(destination):
        raise ValueError("This plugin entry is not owned by the package. It was not removed.")
    with setup.lock(runtime.locations()["run"]):
        checked("omarchy", "plugin", "remove", runtime.APP_ID, "--yes")
    print("Your panel was removed. Account configuration and statistics are preserved.")


def main() -> int:
    arguments = sys.argv[1:]
    user_commands = {
        "enable", "disable", "setup", "settings", "auth", "configure",
        "cosh", "qoder", "qoder-install", "language",
    }
    if arguments and arguments[0] in user_commands and os.geteuid() == 0:
        raise ValueError("Run this command as your desktop user, without sudo.")
    if arguments == ["enable"]:
        enable()
        return 0
    if arguments == ["disable"]:
        disable()
        return 0
    if arguments in (["help"], ["--help"], ["-h"]):
        print("Package commands: enable adds your panel; disable removes your panel.")
        print("Uninstall: anolisa-omarchy disable, then sudo pacman -R anolisa-omarchy.\n")
    # Account setup, diagnostics and work sessions use the upstream CLI.
    return runtime.main()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"anolisa-omarchy: {error}", file=sys.stderr)
        raise SystemExit(1) from None
