#!/bin/bash
set -euo pipefail

ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
python3 - "$ROOT" <<'PY'
"""Check the adapter's file ownership and failure behavior without a desktop."""
from contextlib import nullcontext
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

runtime = types.ModuleType("runtime")
runtime.APP_ID = "community.anolisa"
runtime.SERVICE = "anolisa-omarchy-security.service"
setup = types.ModuleType("setup")
setup.lock = lambda path: nullcontext()
sys.modules.update(runtime=runtime, setup=setup)
spec = importlib.util.spec_from_file_location("native", Path(sys.argv[1]) / "native.py")
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.paths = {"config": self.home / "config", "run": self.home / "run"}
        self.paths["config"].mkdir()
        self.account = self.paths["config"] / "account.json"
        self.account.write_text("retained account data")
        self.calls = []
        self.configured = False
        self.enabled = False
        native.PLUGIN = self.home / "package/plugin"
        native.PLUGIN.mkdir(parents=True)
        (native.PLUGIN / "manifest.json").write_text('{"id":"community.anolisa","version":"old"}')
        (native.PLUGIN / "Widget.qml").write_text("Item {}")
        native.SERVICE_OVERRIDE = self.home / "service-override"
        self.addCleanup(patch.stopall)
        patch.object(Path, "home", return_value=self.home).start()
        patch.object(native.os, "geteuid", return_value=1000).start()
        patch.object(native, "checked", side_effect=self.checked).start()
        patch.object(native.subprocess, "run").start()
        # A failed readiness check stands in for the bounded timeout.
        patch.object(native, "wait_for", side_effect=self.ready).start()
        runtime.locations = lambda: self.paths
        runtime.configure = self.configure
        runtime.healthy = lambda paths: True
        runtime.invoke = self.invoke

    def configure(self, paths):
        self.configured = True

    def checked(self, *command):
        self.calls.append(command)
        if command[:3] == ("omarchy", "plugin", "enable"):
            # Leave placement to Omarchy so it can honor the user's saved position.
            self.assertEqual(command[3:], (runtime.APP_ID,))
            self.enabled = True
        if command[:3] == ("omarchy", "plugin", "disable"):
            self.enabled = False
        if command[:3] == ("omarchy", "plugin", "validate"):
            directory = Path(command[3])
            # Match Omarchy's real rule: neither the folder nor its files may be links.
            self.assertTrue(directory.is_dir())
            self.assertFalse(directory.is_symlink())
            self.assertFalse(any(path.is_symlink() for path in directory.rglob("*")))
        if command[:3] == ("omarchy", "plugin", "remove"):
            self.enabled = False
            shutil.rmtree(native.entry())

    def invoke(self, command):
        if command[0] == "omarchy":
            return [{"id": runtime.APP_ID, "enabled": self.enabled}]
        return {"opened": False}

    def ready(self, check, message):
        value = check()
        if not value:
            raise ValueError(message)
        return value

    def assert_account_kept(self):
        self.assertEqual(self.account.read_text(), "retained account data")

    def test_enable_and_repeat_use_a_small_loader_directory(self):
        for _ in range(2):
            self.calls.clear()
            native.enable()
            self.assertEqual(self.calls.count(("omarchy", "plugin", "enable", runtime.APP_ID)), 1)
        self.assertTrue(native.owned_entry(native.entry()))
        self.assertEqual({path.name for path in native.entry().iterdir()},
                         {native.MARKER, "manifest.json", "Widget.qml"})
        self.assertEqual((native.PLUGIN / "Widget.qml").read_text(), "Item {}")
        self.assertEqual((native.entry() / "Widget.qml").read_bytes(), native.LOADER)
        self.assert_account_kept()

    def test_foreign_directory_and_link_are_not_changed(self):
        destination = native.entry()
        destination.parent.mkdir(parents=True)
        for linked in (False, True):
            with self.subTest(linked=linked):
                if linked:
                    destination.symlink_to(self.paths["config"], target_is_directory=True)
                else:
                    destination.mkdir()
                with self.assertRaises(ValueError):
                    native.enable()
                with self.assertRaises(ValueError):
                    native.disable()
                self.assertFalse(self.configured)
                self.assertFalse(self.calls)
                destination.unlink() if linked else destination.rmdir()
        self.assert_account_kept()

    def test_failed_view_load_removes_only_the_new_entry(self):
        runtime.invoke = lambda command: (
            [{"id": runtime.APP_ID}] if command[0] == "omarchy" else None
        )
        with self.assertRaisesRegex(ValueError, "view did not load"):
            native.enable()
        self.assertFalse(native.entry().exists())
        self.assertFalse(self.enabled)
        self.assert_account_kept()

    def test_failed_enable_restores_a_disabled_entry(self):
        native.enable()
        self.enabled = False
        runtime.invoke = lambda command: self.invoke(command) if command[0] == "omarchy" else None
        with self.assertRaisesRegex(ValueError, "view did not load"):
            native.enable()
        self.assertFalse(self.enabled)
        self.assertTrue(native.owned_entry(native.entry()))
        self.assert_account_kept()

    def test_failed_reenable_keeps_the_existing_entry(self):
        native.enable()
        runtime.healthy = lambda paths: False
        with self.assertRaisesRegex(ValueError, "service is not ready"):
            native.enable()
        self.assertTrue(native.owned_entry(native.entry()))
        self.assert_account_kept()

    def test_failed_refresh_restores_the_previous_manifest(self):
        native.enable()
        previous = (native.entry() / "manifest.json").read_bytes()
        (native.PLUGIN / "manifest.json").write_text('{"id":"community.anolisa","version":"new"}')
        runtime.invoke = lambda command: self.invoke(command) if command[0] == "omarchy" else None
        with self.assertRaisesRegex(ValueError, "view did not load"):
            native.enable()
        self.assertEqual((native.entry() / "manifest.json").read_bytes(), previous)
        self.assertTrue(native.owned_entry(native.entry()))
        self.assertTrue(self.enabled)
        self.assert_account_kept()

    def test_disable_preserves_accounts_and_shared_service(self):
        native.enable()
        self.calls.clear()
        native.disable()
        native.disable()
        self.assertFalse(native.entry().exists())
        self.assertEqual(self.calls, [("omarchy", "plugin", "remove", runtime.APP_ID, "--yes")])
        self.assert_account_kept()

    def test_legacy_launcher_and_custom_service_are_not_replaced(self):
        launcher = self.home / ".local/bin/anolisa-omarchy"
        launcher.parent.mkdir(parents=True)
        for path in (launcher, native.SERVICE_OVERRIDE):
            with self.subTest(path=path.name):
                path.write_text("custom installation")
                with self.assertRaises(ValueError):
                    native.enable()
                self.assertEqual(path.read_text(), "custom installation")
                self.assertFalse(self.configured)
                self.assertFalse(self.calls)
                path.unlink()

    def test_root_cannot_enable_a_user_panel(self):
        with patch.object(sys, "argv", ["anolisa-omarchy", "enable"]), \
             patch.object(native.os, "geteuid", return_value=0):
            with self.assertRaisesRegex(ValueError, "without sudo"):
                native.main()
        self.assertFalse(self.configured)


unittest.main(argv=[sys.argv[0]], verbosity=2)
PY
