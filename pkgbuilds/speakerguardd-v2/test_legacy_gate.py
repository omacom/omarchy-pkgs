#!/usr/bin/env python3
"""Omarchy's gate for the older speaker daemons: speakerguardd-legacy-gate.

    bash test.sh                                 (CI: tests/run-self-tests.py)

The decision table, the command and the drop-in, with a stub in place of
upstream's speakerguardd-gate. With SPEAKERGUARDD_SESSION_DIR naming the
pinned upstream packaging/session (the PKGBUILD's check()), the gate also
runs against that pin's real speakerguardd-gate, which is installed
unpatched: its own `legacy` stays upstream's constant no.

SPEAKERGUARDD_PACKAGE_DIR: where the gate and drop-ins are (default: the
directory holding this file). The PKGBUILD's check() names makepkg's $srcdir,
which has no PKGBUILD, so the Recipe tests run only from the recipe itself.
"""
import importlib.machinery
import importlib.util
import inspect
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
PACKAGE = Path(os.environ.get("SPEAKERGUARDD_PACKAGE_DIR") or HERE)
GATE = PACKAGE / "speakerguardd-legacy-gate"
DROP_IN = PACKAGE / "60-speakerguardd-v2-gate.conf"
STOP_K114 = PACKAGE / "60-speakerguardd-v2-stop-k114.conf"
PKGBUILD = PACKAGE / "PKGBUILD"
SESSION = os.environ.get("SPEAKERGUARDD_SESSION_DIR")

# Stands in for upstream's speakerguardd-gate: the three functions the gate
# uses, their answers read from files under the --dt directory and the switch.
STUB = '''
import os


def board_of(dt):
    try:
        with open(dt + "/board") as f:
            return f.read().strip() or None
    except OSError:
        return None


def kernel_interface(wait, sysfs="/sys/class/sound", dt="/proc/device-tree"):
    with open(dt + "/iface") as f:
        iface = f.read().strip() or None
    with open(dt + "/card") as f:
        card = f.read().strip() or None
    return iface, card


def upgrade_setting(path=None):
    try:
        with open(path) as f:
            v = f.read().strip()
    except FileNotFoundError:
        return None
    except OSError:
        return "unreadable" if os.path.lexists(os.path.dirname(path or "")) else None
    return v if v == "v2" else None
'''


def load(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Scratch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stub = self.write("stub-gate", STUB)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def mac(self, board="j414c", iface="dual", card="AppleJ414"):
        """A Mac as the stub sees it: board None for no Apple device tree,
        iface None for a card that answered nothing."""
        d = self.root / "mac"
        shutil.rmtree(d, ignore_errors=True)
        self.write("mac/board", board or "")
        self.write("mac/iface", iface or "")
        self.write("mac/card", card or "")
        return d

    def setting(self, text=None):
        """The upgrade's switch file: None leaves it absent."""
        path = self.root / "state" / "interface"
        path.unlink(missing_ok=True)
        if text is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return path

    def run_gate(self, mac, setting, gate=None):
        r = subprocess.run([sys.executable, "-I", str(GATE), "--gate", str(gate or self.stub), "--dt", str(mac),
                            "--setting", str(setting), "--wait", "0"], capture_output=True, text=True, timeout=120)
        return r.returncode, r.stderr


class Decision(Scratch):
    def gate(self):
        return load(GATE, "legacy_gate")

    def test_switch_through_the_gate(self):
        look = self.gate().look
        for text, switched in ((None, False), ("legacy\n", False), ("", False), ("v2\n", True)):
            with self.subTest(text=text):
                apple, iface, card, on, err = look(self.stub, 0, self.mac(), self.setting(text))
                self.assertEqual((apple, iface, card, err), (True, "dual", "AppleJ414", ""))
                self.assertEqual(on, switched)
        locked = self.setting("v2\n")
        real_open = open

        def refused(path, *a, **kw):
            if str(path) == str(locked):
                raise PermissionError(13, "Permission denied")
            return real_open(path, *a, **kw)

        with mock.patch("builtins.open", refused):
            self.assertEqual(look(self.stub, 0, self.mac(), locked)[4], "cannot read the upgrade's switch " + str(locked)
                             + " as uid %d (the gate must run as root, ExecCondition=+...)" % os.geteuid())

    def test_table(self):
        decide = self.gate().decide
        start, why = decide(True, "dual", "AppleJ414", False)
        self.assertTrue(start)
        self.assertIn("has not switched", why)
        self.assertFalse(decide(True, "dual", "AppleJ414", True)[0])
        self.assertFalse(decide(True, "v2", "AppleJ414", False)[0])
        self.assertFalse(decide(True, "v2", "AppleJ414", True)[0])
        self.assertTrue(decide(True, "legacy", "AppleJ414", False)[0])
        self.assertTrue(decide(True, "legacy", "AppleJ414", True)[0])
        self.assertTrue(decide(True, None, None, False)[0])
        self.assertTrue(decide(True, None, "AppleJ414", False)[0])
        self.assertTrue(decide(None, None, None, False, "OSError: no sysfs")[0])
        self.assertFalse(decide(True, None, None, True)[0])
        self.assertFalse(decide(True, None, "AppleJ414", True)[0])
        self.assertFalse(decide(None, None, None, True, "OSError: no sysfs")[0])
        self.assertTrue(decide(False, None, None, True)[0])


class Command(Scratch):
    def check(self, rc, err, starts):
        self.assertIn(rc, (0, 1), err)
        self.assertEqual(rc, 0 if starts else 1, err)
        self.assertTrue(err.startswith("speakerguardd-legacy-gate: "), err)
        self.assertIn("starting the older daemons: " if starts else "not starting the older daemons: ", err)

    def test_a_mac_nobody_switched_keeps_the_older_daemons(self):
        for iface, card in (("dual", "AppleJ414"), ("legacy", "AppleJ414"), (None, None), (None, "AppleJ414")):
            with self.subTest(iface=iface, card=card):
                self.check(*self.run_gate(self.mac(iface=iface, card=card), self.setting()), starts=True)

    def test_a_switched_mac_never_starts_them_beside_v2(self):
        for iface, card in (("dual", "AppleJ414"), ("v2", "AppleJ414"), (None, None), (None, "AppleJ414")):
            with self.subTest(iface=iface, card=card):
                self.check(*self.run_gate(self.mac(iface=iface, card=card), self.setting("v2\n")), starts=False)
        # A kernel without the v2 interface: v2 cannot run, switched or not.
        self.check(*self.run_gate(self.mac(iface="legacy"), self.setting("v2\n")), starts=True)

    def test_a_kernel_that_serves_only_v2_never_gets_them(self):
        for setting in (None, "v2\n"):
            with self.subTest(setting=setting):
                self.check(*self.run_gate(self.mac(iface="v2"), self.setting(setting)), starts=False)

    def test_not_an_apple_silicon_mac(self):
        for setting in (None, "v2\n"):
            with self.subTest(setting=setting):
                self.check(*self.run_gate(self.mac(board=None, iface="v2"), self.setting(setting)), starts=True)

    def test_a_gate_that_cannot_answer(self):
        # A gate whose interface probe fails still answers by the switch; a
        # gate that cannot be loaded at all cannot answer either question.
        raising = self.write("raising-gate", STUB.replace('    with open(dt + "/iface") as f:',
                                                          '    raise RuntimeError("no sysfs")\n    with open(dt + "/iface") as f:'))
        self.check(*self.run_gate(self.mac(), self.setting("v2\n"), raising), starts=False)
        self.check(*self.run_gate(self.mac(), self.setting(), raising), starts=True)
        broken = self.write("broken-gate", "def board_of(:\n")
        for gate in (broken, self.root / "no-gate"):
            with self.subTest(gate=gate):
                self.check(*self.run_gate(self.mac(), self.setting("v2\n"), gate), starts=False)
                self.check(*self.run_gate(self.mac(), self.setting(), gate), starts=False)

    def test_a_switch_that_cannot_be_read(self):
        gate = load(GATE, "legacy_gate")
        locked = self.setting("v2\n")
        real_open = open

        def refused(path, *a, **kw):
            if str(path) == str(locked):
                raise PermissionError(13, "Permission denied")
            return real_open(path, *a, **kw)

        err = io.StringIO()
        with mock.patch("builtins.open", refused), redirect_stderr(err):
            self.assertEqual(gate.main(["--gate", str(self.stub), "--dt", str(self.mac()), "--setting", str(locked),
                                        "--wait", "0"]), 1)
        self.assertIn("cannot read the upgrade's switch", err.getvalue())
        self.assertIn("not starting the older daemons", err.getvalue())


@unittest.skipUnless(PKGBUILD.exists(), "the recipe's text is checked from its directory (self-tests), not from makepkg's $srcdir")
class Recipe(unittest.TestCase):
    def test_drop_in(self):
        body = [l for l in DROP_IN.read_text().splitlines() if l and not l.startswith("#")]
        self.assertEqual(body, ["[Service]", "ExecCondition=+/usr/lib/speakerguardd-v2/speakerguardd-legacy-gate"])

    def test_stop_k114_drop_in(self):
        body = [l for l in STOP_K114.read_text().splitlines() if l and not l.startswith("#")]
        # "+": outside the supervisor's sandbox (CapabilityBoundingSet, ProtectSystem=strict),
        # so the stop is not refused there; "-": a Mac without the K114 daemon still starts v2.
        self.assertEqual(body, ["[Service]", "ExecStartPre=-+/usr/bin/systemctl stop speakerguardd-k114.service"])

    def test_recipe(self):
        text = PKGBUILD.read_text()
        self.assertIn('install -Dm755 "$srcdir/speakerguardd-legacy-gate" "$pkgdir$lx/speakerguardd-legacy-gate"', text)
        self.assertIn('local lx=/usr/lib/speakerguardd-v2 f u', text)
        self.assertIn('for u in speakersafetyd speakerguardd speakerguardd-k114; do', text)
        self.assertIn('"$pkgdir/usr/lib/systemd/system/$u.service.d/60-speakerguardd-v2-gate.conf"', text)
        self.assertIn('install -Dm644 "$srcdir/60-speakerguardd-v2-stop-k114.conf" '
                      '"$pkgdir/usr/lib/systemd/system/speakerguardd-v2.service.d/60-speakerguardd-v2-stop-k114.conf"', text)
        # Upstream's gate is installed unpatched and not rewritten: its `legacy` stays its own.
        self.assertIn('for f in speakerguardd-provision speakerguardd-gate speakerguardd-selfcheck speakerguardd-session; do', text)
        self.assertNotIn("PYLEGACY", text)

    def test_needs_an_omarchy_mac_that_runs_this_gate(self):
        # An older omarchy-mac asks the split gate's `legacy` (a constant no) and skips
        # "Speaker Volume Unlock" on unswitched Macs: pacman refuses that pairing.
        text = PKGBUILD.read_text()
        body = text[text.index("package_speakerguardd-v2() {"):]
        self.assertIn("  conflicts=('omarchy-mac<0.2.14-6')\n", body)
        self.assertNotIn('speakerguardd-gate"', text.replace('"$pkgdir$lx/speakerguardd-gate"', ""))


@unittest.skipUnless(SESSION, "SPEAKERGUARDD_SESSION_DIR names the pinned upstream packaging/session (the PKGBUILD's check())")
class AsInstalled(unittest.TestCase):
    def setUp(self):
        self.session = Path(SESSION)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.installed = Path(self.tmp.name) / "speakerguardd-v2"
        self.installed.mkdir()
        for f in ("speakerguardd-gate", "gen.py", "wiring.py"):
            shutil.copy(self.session / f, self.installed / f)
        shutil.copy(GATE, self.installed / "speakerguardd-legacy-gate")
        self.gate = self.installed / "speakerguardd-gate"

    def switch(self, text=None):
        p = self.installed / "interface"
        p.unlink(missing_ok=True)
        if text is not None:
            p.write_text(text)
        return p

    def test_this_pin_has_what_the_gate_uses(self):
        gate = load(self.gate, "upstream_gate")
        self.assertIsNone(gate.board_of("/nonexistent-device-tree"))
        params = inspect.signature(gate.kernel_interface).parameters
        for name in ("wait", "sysfs", "dt"):
            self.assertIn(name, params)
        self.assertIsNone(gate.upgrade_setting(self.switch()))
        self.assertEqual(gate.upgrade_setting(self.switch("v2\n")), "v2")
        self.assertIsNone(gate.upgrade_setting(self.switch("legacy\n")))

    def test_upstream_gate_is_unpatched(self):
        # Upstream's `legacy` is a deliberate constant no; the recipe leaves it alone.
        self.assertNotIn("speakerguardd-legacy-gate", self.gate.read_text())
        r = subprocess.run([sys.executable, "-I", str(self.gate), "legacy", "--dt", "/nonexistent-device-tree",
                            "--setting", str(self.switch()), "--wait", "0"], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("the older daemons never start", r.stderr)

    def test_this_gate_against_the_real_gate(self):
        gate = (self.installed / "speakerguardd-legacy-gate").read_text()
        self.assertIn("gate.upgrade_setting(", gate)
        self.assertIn("gate.kernel_interface(", gate)
        r = subprocess.run([sys.executable, "-I", str(self.installed / "speakerguardd-legacy-gate"), "--gate",
                            str(self.gate), "--dt", "/nonexistent-device-tree", "--setting", str(self.switch()),
                            "--wait", "0"], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("speakerguardd-legacy-gate: starting the older daemons: no Apple device tree", r.stderr)
        # A switch the gate cannot read stops the older daemons.
        locked = self.switch("v2\n")
        real_open = open

        def refused(path, *a, **kw):
            if str(path) == str(locked):
                raise PermissionError(13, "Permission denied")
            return real_open(path, *a, **kw)

        with mock.patch("builtins.open", refused):
            from contextlib import redirect_stderr
            gate_mod = load(self.installed / "speakerguardd-legacy-gate", "legacy_gate_real")
            err = io.StringIO()
            with redirect_stderr(err):
                rc = gate_mod.main(["--gate", str(self.gate), "--dt", "/nonexistent-device-tree", "--setting", str(locked),
                                    "--wait", "0"])
            self.assertEqual(rc, 1, err.getvalue())
            self.assertIn("cannot read the upgrade's switch", err.getvalue())

    def test_explain_is_upstreams(self):
        r = subprocess.run([sys.executable, "-I", str(self.gate), "explain", "--gate", str(self.session / "gate.json"),
                            "--dt", "/nonexistent-device-tree", "--setting", str(self.switch()), "--wait", "0"],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("v2=0: no Apple device tree: not an Apple Silicon Mac"), r.stdout)


if __name__ == "__main__":
    unittest.main()
