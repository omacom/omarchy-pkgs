#!/usr/bin/env python3
"""omatalk-bin's remove and upgrade hooks against stubs. No real systemd manager,
Omarchy shell, user home or package is touched."""
import hashlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "pkgbuilds/omatalk-bin"
PLUGIN = "/usr/share/omatalk/omarchy-plugin/zerobearing.omatalk"

# Every command the hooks run is a stub or one of these, so no real omarchy-*
# command on the machine running the tests is ever reached.
TOOLS = ("bash", "cat", "env", "grep", "readlink", "realpath", "rm")


class Hooks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="omatalk-hooks-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.config = self.home / ".config"
        self.runtime = self.root / "runtime"
        self.units = self.config / "systemd/user"
        self.units.mkdir(parents=True)
        self.runtime.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for tool in TOOLS:
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.log = self.root / "calls"
        self.env = {"PATH": str(self.bin), "CALLS": str(self.log), "HOME": str(self.home)}
        self.stub("systemctl", '''
printf 'systemctl %s\\n' "$*" >> "$CALLS"
case "$*" in
  *show-environment*) printf '%s\\n' "${MANAGER_ENV-}" ;;
  *property=ExecStart*) echo "{ path=/usr/bin/omatalk ; argv[]=/usr/bin/omatalk daemon ; }" ;;
  *property=LoadState*) echo loaded ;;
  *property=ActiveState*) echo inactive ;;
  *" stop "*) [[ -z ${STOP_FAIL-} ]] || exit 1 ;;
  *" try-restart "*) [[ -z ${TRY_FAIL-} ]] || exit 1 ;;
esac
''')
        # Like the real one, -q is best effort and never fails.
        self.stub("omarchy-shell", '''
printf 'OMARCHY_PATH=%s omarchy-shell %s\\n' "${OMARCHY_PATH-}" "$*" >> "$CALLS"
[[ $1 == -q ]] && exit 0
[[ -z ${SHELL_DOWN-} ]]
''')
        self.stub("omarchy-restart-shell", '''
printf 'OMARCHY_PATH=%s omarchy-restart-shell\\n' "${OMARCHY_PATH-}" >> "$CALLS"
[[ -z ${RESTART_FAIL-} ]]
''')

    def stub(self, name, body):
        path = self.bin / name
        path.unlink(missing_ok=True)
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o755)

    def online(self):
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(str(self.runtime / "bus"))
        self.addCleanup(sock.close)

    def install_unit(self):
        unit = self.units / "omatalk.service"
        unit.write_text('[Service]\nExecStart=/usr/bin/omatalk daemon\n')
        wants = self.units / "graphical-session.target.wants"
        wants.mkdir(exist_ok=True)
        link = wants / unit.name
        link.symlink_to(f"../{unit.name}")
        return unit, link

    def plugin_link(self, target=PLUGIN, config=None):
        link = (config or self.config) / "omarchy/plugins/zerobearing.omatalk"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
        return link

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def run_script(self, name, *args, **values):
        self.log.unlink(missing_ok=True)
        return subprocess.run(["bash", str(PACKAGE / name), *args],
                              env=self.env | values, capture_output=True, text=True)

    def remove(self, **values):
        return self.run_script("package-remove", "--user", "omatalk",
                               str(self.home), str(self.runtime), **values)

    def restart(self, **values):
        return self.run_script("package-restart", "--user", "omatalk", "fixture", **values)


class Remove(Hooks):
    def test_online_removal_stops_the_unit_drops_the_plugin_link_and_rescans(self):
        self.online()
        unit, wants = self.install_unit()
        link = self.plugin_link()
        result = self.remove(MANAGER_ENV="OMARCHY_PATH=/opt/omarchy")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(link.is_symlink())
        self.assertFalse(unit.exists())
        self.assertFalse(wants.is_symlink())
        calls = self.calls()
        self.assertIn("OMARCHY_PATH=/opt/omarchy omarchy-shell -q shell rescanPlugins", calls)
        self.assertLess(calls.index("systemctl --user stop omatalk.service"),
                        calls.index("systemctl --user disable omatalk.service"))
        self.assertEqual(calls[-1], "systemctl --user daemon-reload")

    def test_the_rescan_defaults_to_the_packaged_omarchy(self):
        self.online()
        self.install_unit()
        self.plugin_link()
        self.assertEqual(self.remove().returncode, 0)
        self.assertIn("OMARCHY_PATH=/usr/share/omarchy omarchy-shell -q shell rescanPlugins", self.calls())

    def test_a_plugin_link_under_the_managers_config_home_is_removed(self):
        self.online()
        custom = self.home / "elsewhere"
        self.units = custom / "systemd/user"
        self.units.mkdir(parents=True)
        self.install_unit()
        link = self.plugin_link(config=custom)
        self.assertEqual(self.remove(MANAGER_ENV=f"XDG_CONFIG_HOME={custom}").returncode, 0)
        self.assertFalse(link.is_symlink())

    def test_no_running_shell_does_not_abort_the_removal(self):
        self.online()
        unit, _ = self.install_unit()
        self.plugin_link()
        result = self.remove(SHELL_DOWN="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(unit.exists())

    def test_a_plugin_that_is_not_the_packaged_link_stays(self):
        for online in (False, True):
            for kind in ("clone link", "directory"):
                with self.subTest(online=online, kind=kind):
                    self.setUp()
                    if online:
                        self.online()
                    self.install_unit()
                    if kind == "clone link":
                        plugin = self.plugin_link(self.home / "src/omatalk/plugin/zerobearing.omatalk")
                    else:
                        plugin = self.config / "omarchy/plugins/zerobearing.omatalk"
                        plugin.mkdir(parents=True)
                    self.assertEqual(self.remove().returncode, 0)
                    self.assertTrue(plugin.is_symlink() or plugin.is_dir())

    def test_offline_removal_drops_the_plugin_link_without_systemd_or_the_shell(self):
        unit, wants = self.install_unit()
        link = self.plugin_link()
        result = self.remove()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(link.is_symlink())
        self.assertFalse(unit.exists())
        self.assertFalse(wants.is_symlink())
        self.assertEqual(self.calls(), [])

    def test_a_failed_stop_fails_the_hook_and_keeps_the_unit(self):
        self.online()
        unit, wants = self.install_unit()
        self.assertNotEqual(self.remove(STOP_FAIL="1").returncode, 0)
        self.assertTrue(unit.exists())
        self.assertTrue(wants.is_symlink())

    def test_other_apps_are_refused(self):
        self.assertEqual(self.run_script("package-remove", "omaspeak").returncode, 2)
        self.assertEqual(self.run_script("package-remove", "--user", "omaspeak",
                                         str(self.home), str(self.runtime)).returncode, 2)
        self.assertEqual(self.calls(), [])


class Restart(Hooks):
    def test_restarts_the_daemon_then_the_shell_for_the_packaged_plugin(self):
        self.plugin_link()
        result = self.restart(MANAGER_ENV="OMARCHY_PATH=/opt/omarchy")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [call for call in self.calls() if "show-environment" not in call]
        self.assertEqual(calls, [
            "systemctl --user try-restart omatalk.service",
            "OMARCHY_PATH=/opt/omarchy omarchy-shell shell ping",
            "OMARCHY_PATH=/opt/omarchy omarchy-restart-shell",
        ])
        self.assertIn("Restarting the Omarchy shell for fixture", result.stdout)

    def test_the_shell_is_left_alone_without_the_packaged_plugin_link(self):
        for plugin in (None, "/home/someone/src/zerobearing.omatalk"):
            with self.subTest(plugin=plugin):
                self.setUp()
                if plugin:
                    self.plugin_link(plugin)
                self.assertEqual(self.restart().returncode, 0)
                self.assertEqual([call for call in self.calls() if "show-environment" not in call],
                                 ["systemctl --user try-restart omatalk.service"])

    def test_the_plugin_link_is_read_under_an_absolute_config_home(self):
        custom = self.home / "elsewhere"
        self.plugin_link(config=custom)
        self.assertEqual(self.restart(MANAGER_ENV=f"XDG_CONFIG_HOME={custom}").returncode, 0)
        self.assertIn("OMARCHY_PATH=/usr/share/omarchy omarchy-restart-shell", self.calls())

    def test_a_quoted_config_home_skips_the_shell_and_says_so(self):
        self.plugin_link()
        result = self.restart(MANAGER_ENV="XDG_CONFIG_HOME=$'/home/a b/.config'")
        self.assertEqual(result.returncode, 0)
        self.assertIn("run: omarchy restart shell", result.stderr)
        self.assertNotIn("omarchy-restart-shell", "\n".join(self.calls()))

    def test_no_shell_is_started_for_a_user_whose_shell_does_not_answer(self):
        self.plugin_link()
        self.assertEqual(self.restart(SHELL_DOWN="1").returncode, 0)
        self.assertNotIn("OMARCHY_PATH=/usr/share/omarchy omarchy-restart-shell", self.calls())

    def test_without_omarchy_restart_shell_only_the_daemon_restarts(self):
        (self.bin / "omarchy-restart-shell").unlink()
        self.plugin_link()
        self.assertEqual(self.restart().returncode, 0)
        self.assertEqual([call for call in self.calls() if "show-environment" not in call],
                         ["systemctl --user try-restart omatalk.service"])

    def test_failures_warn_and_never_fail_the_upgrade(self):
        self.plugin_link()
        result = self.restart(TRY_FAIL="1", RESTART_FAIL="1")
        self.assertEqual(result.returncode, 0)
        self.assertIn("systemctl --user restart omatalk.service", result.stderr)
        self.assertIn("Could not restart the Omarchy shell for fixture; run: omarchy restart shell",
                      result.stderr)
        self.assertIn("OMARCHY_PATH=/usr/share/omarchy omarchy-restart-shell", self.calls())

    def test_other_apps_are_refused(self):
        self.assertEqual(self.run_script("package-restart", "omaspeak").returncode, 2)
        self.assertEqual(self.run_script("package-restart", "--user", "omaspeak", "fixture").returncode, 2)
        self.assertEqual(self.calls(), [])


class Packaging(unittest.TestCase):
    def test_hooks_run_at_the_right_time(self):
        remove = (PACKAGE / "remove-user-services.hook").read_text()
        self.assertIn("Operation = Remove\n", remove)
        self.assertIn("When = PreTransaction\n", remove)
        self.assertIn("AbortOnFail", remove)
        self.assertIn("Exec = /usr/lib/omatalk/package-remove omatalk\n", remove)
        restart = (PACKAGE / "restart-user-services.hook").read_text()
        self.assertIn("Operation = Upgrade\n", restart)
        self.assertNotIn("Operation = Install", restart)
        self.assertIn("When = PostTransaction\n", restart)
        self.assertNotIn("AbortOnFail", restart)
        self.assertIn("Exec = /usr/lib/omatalk/package-restart omatalk\n", restart)

    def test_recipe_pins_and_installs_every_hook_source(self):
        recipe = (PACKAGE / "PKGBUILD").read_text()
        for source in ("package-remove", "package-restart",
                       "remove-user-services.hook", "restart-user-services.hook"):
            self.assertIn(hashlib.sha256((PACKAGE / source).read_bytes()).hexdigest(), recipe)
        self.assertIn('"${pkgdir}/usr/lib/omatalk/package-remove"', recipe)
        self.assertIn('"${pkgdir}/usr/lib/omatalk/package-restart"', recipe)
        # 35- sorts after 30-systemd-daemon-reload-user.hook, so the Daemon
        # restarts on a reloaded unit.
        self.assertIn('"${pkgdir}/usr/share/libalpm/hooks/35-omatalk-restart-user-services.hook"', recipe)
        self.assertIn('"${pkgdir}/usr/share/libalpm/hooks/30-omatalk-remove-user-services.hook"', recipe)


if __name__ == "__main__":
    unittest.main()
