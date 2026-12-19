#!/usr/bin/python3
"""Unit tests for asus-dialpad-session controller and profile logic."""

import importlib.machinery
import importlib.util
import tempfile
import unittest
from pathlib import Path

SRC_PATH = Path(__file__).resolve().parent.parent / "asus-dialpad-session"
loader = importlib.machinery.SourceFileLoader("asus_dialpad_session", str(SRC_PATH))
spec = importlib.util.spec_from_loader(loader.name, loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)


class SessionControllerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = mod.load_config(Path("/nonexistent/config.json"))
        self.daemon_cmds = []
        self.shell_cmds = []
        self.ctrl = mod.DialSessionController(
            self.cfg,
            send_daemon_cmd=self.daemon_cmds.append,
            run_cmd=self.shell_cmds.append,
        )
        self.ctrl.has_shell_plugin = True

    def test_profile_resolution_and_per_app_switching(self):
        self.assertEqual(mod.resolve_profile(self.cfg, ""), self.cfg["default_profile"])
        self.assertEqual(mod.resolve_profile(self.cfg, "krita")[0], "brush")
        self.assertEqual(mod.resolve_profile(self.cfg, "chromium-browser")[0], "tabs")

    def test_volume_and_mode_cycle(self):
        self.ctrl.handle_event({"event": "toggle", "active": True})
        self.assertTrue(self.ctrl.active)
        self.assertEqual(self.ctrl.current_mode_id(), "volume")

        self.shell_cmds.clear()
        self.ctrl.handle_event({"event": "rotate", "steps": 2})
        self.assertEqual(self.shell_cmds, [["omarchy-audio-output-volume", "+4"]])

        # Center press cycles to brightness
        self.ctrl.handle_event({"event": "press"})
        self.assertEqual(self.ctrl.current_mode_id(), "brightness")
        self.shell_cmds.clear()
        self.ctrl.handle_event({"event": "rotate", "steps": -1})
        self.assertEqual(self.shell_cmds, [["omarchy-brightness-display", "3%-"]])

    def test_scroll_sends_daemon_command(self):
        self.ctrl.handle_event({"event": "toggle", "active": True})
        self.ctrl.handle_event({"event": "press"})  # brightness
        self.ctrl.handle_event({"event": "press"})  # scroll
        self.assertEqual(self.ctrl.current_mode_id(), "scroll")
        self.ctrl.handle_event({"event": "rotate", "steps": 1})
        self.assertEqual(self.daemon_cmds, [{"cmd": "scroll", "v": -120, "h": 0}])

    def test_long_press_radial_menu_selection(self):
        self.ctrl.handle_event({"event": "toggle", "active": True})
        self.ctrl.handle_event({"event": "long_press"})
        self.assertTrue(self.ctrl.menu_open)
        self.ctrl.handle_event({"event": "rotate", "steps": 3})
        self.assertEqual(self.ctrl.menu_highlight, 3)
        self.ctrl.handle_event({"event": "press"})
        self.assertFalse(self.ctrl.menu_open)
        self.assertEqual(self.ctrl.current_mode_id(), "workspaces")

    def test_wtype_validation_rejects_unsafe_keys(self):
        self.assertEqual(
            mod.build_wtype_argv({"mods": ["ctrl", "shift"], "key": "Tab"}),
            ["wtype", "-M", "ctrl", "-M", "shift", "-k", "Tab", "-m", "shift", "-m", "ctrl"],
        )
        self.assertIsNone(mod.build_wtype_argv({"mods": [], "key": "a; rm -rf /"}))

    def test_user_config_override(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.json"
            p.write_text('{"default_profile": ["scroll", "volume"]}', encoding="utf-8")
            loaded = mod.load_config(p)
            self.assertEqual(loaded["default_profile"], ["scroll", "volume"])


if __name__ == "__main__":
    unittest.main()
