#!/usr/bin/env python3
"""Omarchy's gates for speakerguardd-v2:
  - speakerguardd-legacy-gate (older speaker daemons, fail-open on unswitched Macs if helper breaks)
  - omarchy-mic-gate (leaves mic unchanged on the 24 speakersafetyd profiles and Neo in 4.7)
  - 50-omarchy-speaker-v2-off.conf & 50-omarchy-mic-policy.conf drop-ins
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
MIC_GATE = PACKAGE / "omarchy-mic-gate"
DROP_IN = PACKAGE / "60-speakerguardd-v2-gate.conf"
OFF_DROP_IN = PACKAGE / "50-omarchy-speaker-v2-off.conf"
MIC_DROP_IN = PACKAGE / "50-omarchy-mic-policy.conf"
PKGBUILD = PACKAGE / "PKGBUILD"
SESSION = os.environ.get("SPEAKERGUARDD_SESSION_DIR")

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
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text)
        return path

    def mac(self, board="j414c", iface="dual", card="AppleJ414"):
        d = self.root / "mac"
        shutil.rmtree(d, ignore_errors=True)
        self.write("mac/board", board or "")
        self.write("mac/iface", iface or "")
        self.write("mac/card", card or "")
        return d

    def setting(self, text=None):
        path = self.root / "state" / "interface"
        path.unlink(missing_ok=True)
        if text is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return path

    def off_switch(self, present=False):
        path = self.root / "etc" / "no-speakerguardd-v2"
        path.unlink(missing_ok=True)
        if present:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
        return path

    def run_gate(self, mac, setting, gate=None, off_switch=None):
        off = off_switch if off_switch is not None else self.off_switch(False)
        r = subprocess.run([sys.executable, "-I", str(GATE), "--gate", str(gate or self.stub), "--dt", str(mac),
                            "--setting", str(setting), "--off-switch", str(off), "--wait", "0"],
                           capture_output=True, text=True, timeout=120)
        return r.returncode, r.stderr


class Decision(Scratch):
    def gate(self):
        return load(GATE, "legacy_gate")

    def test_switch_through_the_gate(self):
        look = self.gate().look
        off_absent = self.off_switch(False)
        for text, switched in ((None, False), ("legacy\n", False), ("", False), ("v2\n", True)):
            with self.subTest(text=text):
                apple, iface, card, on, err = look(self.stub, 0, self.mac(), self.setting(text), off_absent)
                self.assertEqual((apple, iface, card, err), (True, "dual", "AppleJ414", ""))
                self.assertEqual(on, switched)
        locked = self.setting("v2\n")
        real_open = open

        def refused(path, *a, **kw):
            if str(path) == str(locked):
                raise PermissionError(13, "Permission denied")
            return real_open(path, *a, **kw)

        with mock.patch("builtins.open", refused):
            self.assertEqual(look(self.stub, 0, self.mac(), locked, off_absent)[4], "cannot read the upgrade's switch " + str(locked)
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
        self.check(*self.run_gate(self.mac(iface="legacy"), self.setting("v2\n")), starts=True)

    def test_a_kernel_that_serves_only_v2_never_gets_them(self):
        for setting in (None, "v2\n"):
            with self.subTest(setting=setting):
                self.check(*self.run_gate(self.mac(iface="v2"), self.setting(setting)), starts=False)

    def test_not_an_apple_silicon_mac(self):
        for setting in (None, "v2\n"):
            with self.subTest(setting=setting):
                self.check(*self.run_gate(self.mac(board=None, iface="v2"), self.setting(setting)), starts=True)

    def test_a_gate_that_cannot_load_keeps_unswitched_sound_working(self):
        # Fail-open safety: if speakerguardd-gate cannot load (syntax
        # error or missing), unswitched Macs (and Macs with the off switch)
        # MUST keep their current sound working; switched Macs stay off.
        raising = self.write("raising-gate", STUB.replace('    with open(dt + "/iface") as f:',
                                                          '    raise RuntimeError("no sysfs")\n    with open(dt + "/iface") as f:'))
        self.check(*self.run_gate(self.mac(), self.setting("v2\n"), raising), starts=False)
        self.check(*self.run_gate(self.mac(), self.setting(), raising), starts=True)
        broken = self.write("broken-gate", "def board_of(:\n")
        for gate in (broken, self.root / "no-gate"):
            with self.subTest(gate=gate):
                self.check(*self.run_gate(self.mac(), self.setting("v2\n"), gate), starts=False)
                self.check(*self.run_gate(self.mac(), self.setting(), gate), starts=True)
                self.check(*self.run_gate(self.mac(), self.setting("v2\n"), gate, off_switch=self.off_switch(True)), starts=True)

    def test_broken_symlink_off_switch_does_not_start_legacy_beside_v2(self):
        broken = self.root / "etc" / "no-speakerguardd-v2"
        broken.unlink(missing_ok=True)
        broken.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(str(self.root / "does-not-exist"), str(broken))
        self.check(*self.run_gate(self.mac(iface="dual"), self.setting("v2\n"), off_switch=broken), starts=False)

    def test_user_off_switch_wins_on_dual_and_legacy_but_not_v2_only(self):
        off = self.off_switch(True)
        for iface, card in (("dual", "AppleJ414"), ("legacy", "AppleJ414"), (None, None)):
            with self.subTest(iface=iface, card=card):
                self.check(*self.run_gate(self.mac(iface=iface, card=card), self.setting("v2\n"), off_switch=off), starts=True)
        self.check(*self.run_gate(self.mac(iface="v2"), self.setting("v2\n"), off_switch=off), starts=False)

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
                                        "--off-switch", str(self.off_switch(False)), "--wait", "0"]), 1)
        self.assertIn("cannot read the upgrade's switch", err.getvalue())
        self.assertIn("not starting the older daemons", err.getvalue())


class MicGateTest(Scratch):
    def run_mic_gate(self, compat, setting=None, off=False, profiles=None, wp_conf=None):
        dt = self.root / "mic_dt"
        shutil.rmtree(dt, ignore_errors=True)
        self.write("mic_dt/compatible", compat)
        pdir = self.root / "mic_profiles"
        shutil.rmtree(pdir, ignore_errors=True)
        if profiles is not False:
            (pdir / "apple").mkdir(parents=True, exist_ok=True)
            for model, text in (profiles or {}).items():
                self.write(f"mic_profiles/apple/{model}.conf", text)
        wpdir = self.root / "wp_conf"
        shutil.rmtree(wpdir, ignore_errors=True)
        wpdir.mkdir(parents=True, exist_ok=True)
        for name, text in (wp_conf or {}).items():
            self.write(f"wp_conf/{name}", text)
        r = subprocess.run(
            [sys.executable, "-I", str(MIC_GATE), "--dt", str(dt), "--setting", str(self.setting(setting)),
             "--off-switch", str(self.off_switch(off)), "--profiles", str(pdir), "--wp-conf-dir", str(wpdir)],
            capture_output=True, text=True, timeout=60,
        )
        return r.returncode, r.stderr

    def test_off_switch_always_skips_mic(self):
        rc, err = self.run_mic_gate(b"apple,j713\0apple,t8132\0", setting="v2\n", off=True)
        self.assertEqual(rc, 1, err)
        self.assertIn("user off switch", err)

    def test_speakersafetyd_and_neo_keep_current_mic(self):
        good = "[Globals]\nvisense_pcm = 2\n"
        for compat, model in (
            (b"apple,j316s\0apple,t6000\0", "j316"),
            (b"apple,j614s\0apple,t6040\0", "j614"),
            (b"apple,j616c\0apple,t6041\0", "j616"),
            (b"apple,j604\0apple,t8132\0", "j604"),
            (b"apple,j413\0apple,t8112\0", "j413"),
        ):
            with self.subTest(model=model):
                rc, err = self.run_mic_gate(compat, profiles={model: good})
                self.assertEqual(rc, 1, err)
                self.assertIn("speakersafetyd", err)
        # Neo (j700) skipped outright even without any legacy binary or profile.
        rc, err = self.run_mic_gate(b"apple,j700\0apple,t8132\0")
        self.assertEqual(rc, 1, err)
        self.assertIn("j700", err)

    def test_missing_speakersafetyd_profile_dir_skips_fail_closed(self):
        rc, err = self.run_mic_gate(b"apple,j413\0apple,t8112\0", profiles=False)
        self.assertEqual(rc, 1, err)
        self.assertIn("profile directory missing", err)
        rc2, err2 = self.run_mic_gate(b"apple,j713\0apple,t8132\0", profiles=False)
        self.assertEqual(rc2, 1, err2)

    def test_asahi_audio_owned_mics_skipped_even_when_switched(self):
        wp = {"99-asahi.conf": 'node.name = "hw:AppleJ704Mic,0"\nnode.name = "hw:AppleJ713Mic,0"\nnode.name = "hw:AppleJ714Mic,0"\n'}
        good = "[Globals]\nvisense_pcm = 2\n"
        for board in ("j704", "j713", "j714s", "j714c"):
            rc, err = self.run_mic_gate(f"apple,{board}\0apple,t6050\0".encode(), setting="v2\n", profiles={"j614": good}, wp_conf=wp)
            self.assertEqual(rc, 1, f"{board} should keep asahi-audio mic: {err}")
            self.assertIn("asahi-audio", err)
        for board in ("j815", "j813", "j716s", "k114s"):
            rc, err = self.run_mic_gate(f"apple,{board}\0apple,t6050\0".encode(), setting="v2\n", profiles={"j614": good}, wp_conf=wp)
            self.assertEqual(rc, 0, f"{board} has no asahi-audio mic and should use v2 mic: {err}")

    def test_already_switched_and_silent_macs_allowed_for_v2_mic(self):
        good = "[Globals]\nvisense_pcm = 2\n"
        rc, err = self.run_mic_gate(b"apple,j614s\0apple,t6040\0", setting="v2\n", profiles={"j614": good})
        self.assertEqual(rc, 0, err)
        for board in ("j713", "j714s", "j716c", "j813", "j815", "j715", "k114s"):
            rc, err = self.run_mic_gate(f"apple,{board}\0apple,t8132\0".encode(), profiles={"j614": good})
            self.assertEqual(rc, 0, err)


@unittest.skipUnless(PKGBUILD.exists(), "the recipe's text is checked from its directory (self-tests), not from makepkg's $srcdir")
class Recipe(unittest.TestCase):
    def test_drop_ins(self):
        body = [l for l in DROP_IN.read_text().splitlines() if l and not l.startswith("#")]
        self.assertEqual(body, ["[Service]", "ExecCondition=+/usr/lib/speakerguardd-v2/speakerguardd-legacy-gate"])
        off_body = [l for l in OFF_DROP_IN.read_text().splitlines() if l and not l.startswith("#")]
        self.assertEqual(off_body, ["[Unit]", "ConditionPathExists=!/etc/omarchy-mac/no-speakerguardd-v2"])
        mic_body = [l for l in MIC_DROP_IN.read_text().splitlines() if l and not l.startswith("#")]
        self.assertEqual(mic_body, ["[Service]", "ExecCondition=/usr/lib/speakerguardd-v2/omarchy-mic-gate"])

    def test_recipe(self):
        text = PKGBUILD.read_text()
        self.assertIn('install -Dm755 "$srcdir/speakerguardd-legacy-gate" "$pkgdir$lx/speakerguardd-legacy-gate"', text)
        self.assertIn('install -Dm755 "$srcdir/omarchy-mic-gate" "$pkgdir$lx/omarchy-mic-gate"', text)
        self.assertIn('50-omarchy-mic-policy.conf', text)
        for u in (
            "speakerguardd-v2.service",
            "speakerguardd-v2-provision.service",
            "speakerguardd-v2-selfcheck.service",
            "speakerguardd-v2-switchtest.service",
            "speakerguardd-v2-seat.service",
            "speakerguardd-v2-seat.path",
            "speakerguardd-v2-sleep.service",
            "speakerguardd-v2-mic.service",
            "speakerguardd-v2-ready.service",
        ):
            self.assertIn(u, text)
        self.assertIn("50-omarchy-speaker-v2-off.conf", text)
        self.assertIn("01-omarchy-aid43-j815.patch", text)
        self.assertIn("02-omarchy-keep-asahi-mic.patch", text)
        self.assertIn("03-omarchy-graph-user-opt-out.patch", text)
        self.assertIn("speakerguardd-v2-rt-system-generator", text)
        self.assertIn("speakerguardd-v2-rt-user-generator", text)
        # RT drop-ins must be templates emitted by generators, never unconditional in /usr/lib/systemd/*/*.d
        self.assertNotIn("/usr/lib/systemd/system/user@.service.d/50-speakerguardd-rt.conf", text)
        self.assertNotIn("/usr/lib/systemd/user/pipewire.service.d/50-speakerguardd-rt.conf", text)
        self.assertNotIn("/usr/lib/systemd/user/wireplumber.service.d/50-speakerguardd-rt.conf", text)
        self.assertIn("  conflicts=('omarchy-mac<0.2.14-6')\n", text)
        # speakerguardd-v2-sleep.service must NOT carry 50-omarchy-speaker-v2-off.conf
        # so creating the off file and suspending before reboot still unlinks live amps.
        off_loop = "\n".join(
            l for l in text.split("# Persistent user off file", 1)[1].split("done", 1)[0].splitlines()
            if not l.lstrip().startswith("#")
        )
        self.assertNotIn("speakerguardd-v2-sleep.service", off_loop)
        install_text = (PACKAGE / "speakerguardd-v2.install").read_text()
        self.assertIn("/etc/omarchy-mac/no-speakerguardd-v2", install_text)
        self.assertNotIn("sudo rm /var/lib/aurora-speaker-upgrade/interface", install_text)

    def test_rt_generators_emit_only_on_switched_boards_without_off_switch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tmpl = root / "tmpl"
            for rel in (
                "user@.service.d/50-speakerguardd-rt.conf",
                "pipewire.service.d/50-speakerguardd-rt.conf",
                "wireplumber.service.d/50-speakerguardd-rt.conf",
            ):
                dst = tmpl / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text("[Service]\nLimitRTPRIO=20\n")
            sys_gen = PACKAGE / "speakerguardd-v2-rt-system-generator"
            usr_gen = PACKAGE / "speakerguardd-v2-rt-user-generator"

            def run_both(iface_text=None, off=False):
                out_sys = root / "out_sys"
                out_usr = root / "out_usr"
                shutil.rmtree(out_sys, ignore_errors=True)
                shutil.rmtree(out_usr, ignore_errors=True)
                out_sys.mkdir()
                out_usr.mkdir()
                iface = root / "interface"
                iface.unlink(missing_ok=True)
                if iface_text is not None:
                    iface.write_text(iface_text)
                off_p = root / "off"
                off_p.unlink(missing_ok=True)
                if off:
                    off_p.write_text("")
                marker = root / "run/speakerguardd-v2/switched"
                env_sys = dict(os.environ, SGV2_RT_OFF_SWITCH=str(off_p),
                               SGV2_RT_INTERFACE=str(iface), SGV2_RT_MARKER=str(marker),
                               SGV2_RT_TEMPLATE_DIR=str(tmpl))
                # User generator runs unprivileged and must NOT need SGV2_RT_INTERFACE (0700/0600 root)
                env_usr = dict(os.environ, SGV2_RT_OFF_SWITCH=str(off_p),
                               SGV2_RT_INTERFACE=str(root / "unreadable-root-only"),
                               SGV2_RT_MARKER=str(marker), SGV2_RT_TEMPLATE_DIR=str(tmpl))
                subprocess.run([str(sys_gen), str(out_sys)], env=env_sys, check=True)
                subprocess.run([str(usr_gen), str(out_usr)], env=env_usr, check=True)
                return out_sys, out_usr, marker

            # Unswitched (M1-M4, Neo, unrun): zero drop-ins and no marker
            osys, ousr, marker = run_both(iface_text=None, off=False)
            self.assertEqual(list(osys.rglob("*")), [])
            self.assertEqual(list(ousr.rglob("*")), [])
            self.assertFalse(marker.exists())
            # Switched + no off file: 0644 marker published and all 3 RT drop-ins emitted
            osys, ousr, marker = run_both(iface_text="v2\n", off=False)
            self.assertTrue(marker.is_file())
            self.assertEqual(os.stat(marker).st_mode & 0o777, 0o644)
            self.assertTrue((osys / "user@.service.d/50-speakerguardd-rt.conf").is_symlink())
            self.assertTrue((ousr / "pipewire.service.d/50-speakerguardd-rt.conf").is_symlink())
            self.assertTrue((ousr / "wireplumber.service.d/50-speakerguardd-rt.conf").is_symlink())
            # Switched + off file: marker removed and zero drop-ins emitted
            osys, ousr, marker = run_both(iface_text="v2\n", off=True)
            self.assertFalse(marker.exists())
            self.assertEqual(list(osys.rglob("*")), [])
            self.assertEqual(list(ousr.rglob("*")), [])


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
        self.assertNotIn("speakerguardd-legacy-gate", self.gate.read_text())
        r = subprocess.run([sys.executable, "-I", str(self.gate), "legacy", "--dt", "/nonexistent-device-tree",
                            "--setting", str(self.switch()), "--wait", "0"], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("the older daemons never start", r.stderr)

    def test_this_gate_against_the_real_gate(self):
        r = subprocess.run([sys.executable, "-I", str(self.installed / "speakerguardd-legacy-gate"), "--gate",
                            str(self.gate), "--dt", "/nonexistent-device-tree", "--setting", str(self.switch()),
                            "--off-switch", str(self.installed / "no-off"), "--wait", "0"],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("speakerguardd-legacy-gate: starting the older daemons: no Apple device tree", r.stderr)


    def test_graph_user_honors_off_switch_and_removes_v2_links(self):
        import types
        from unittest import mock

        prov_path = self.installed / "speakerguardd-provision"
        shutil.copy(self.session / "speakerguardd-provision", prov_path)
        sys.path.insert(0, str(self.installed))
        try:
            prov = load(prov_path, "upstream_provision")
        finally:
            sys.path.remove(str(self.installed))

        root = Path(self.tmp.name) / "gu-root"
        p = prov.Paths(str(root))
        for d in (os.path.join(p.graph, "pipewire"), os.path.join(p.graph, "wireplumber"), p.raw, os.path.join(p.mic_graph, "pipewire")):
            os.makedirs(d, exist_ok=True)
        spk_target = os.path.join(p.graph, "pipewire", "sgv2-j815.conf")
        raw_target = os.path.join(p.raw, "60-sgv2-raw.conf")
        mic_target = os.path.join(p.mic_graph, "pipewire", "sgv2-mic-j815.conf")
        for f in (spk_target, raw_target, mic_target):
            Path(f).write_text("# v2\n", encoding="utf-8")
        os.makedirs(os.path.dirname(p.conf), exist_ok=True)
        prov.write_atomic(p.conf, f"SGV2_UID={os.getuid()}\n")
        prov.write_atomic(p.graph_state, "result=pass\n")

        user_pw = Path(self.tmp.name) / "user-pw"
        user_wp = Path(self.tmp.name) / "user-wp"
        user_pw.mkdir()
        user_wp.mkdir()
        os.symlink(spk_target, user_pw / "sgv2-j815.conf")
        os.symlink(mic_target, user_pw / "sgv2-mic-j815.conf")
        os.symlink(raw_target, user_wp / "60-sgv2-raw.conf")
        unmanaged = user_pw / "99-user-custom.conf"
        unmanaged.write_text("# keep me\n", encoding="utf-8")

        off_file = root / "etc" / "omarchy-mac" / "no-speakerguardd-v2"
        off_file.parent.mkdir(parents=True, exist_ok=True)
        off_file.write_text("", encoding="utf-8")

        args = types.SimpleNamespace(switch_test_wait=0, etc=str(root / "etc"))
        with mock.patch.object(prov, "user_conf_dirs", return_value={"pipewire": str(user_pw), "wireplumber": str(user_wp)}):
            rc = prov.cmd_graph_user(args, p)
        self.assertEqual(rc, 0)
        self.assertFalse((user_pw / "sgv2-j815.conf").exists())
        self.assertFalse((user_pw / "sgv2-mic-j815.conf").exists())
        self.assertFalse((user_wp / "60-sgv2-raw.conf").exists())
        self.assertTrue(unmanaged.exists(), "unmanaged user PipeWire config must stay untouched")

    def test_aid43_row_shipped_and_aid38_absent(self):
        import json
        shipped = json.loads((self.session / "gate.json").read_text())
        covers = set(shipped.get("playback_covers") or [])
        rows = (shipped.get("playback_rows") or {}).get("AID43") or []
        got = {c for r in rows if isinstance(r, dict) and r.get("evidence") for c in (r.get("covers") or [])}
        self.assertTrue(covers and got >= covers, f"AID43 incomplete: got={got}, need={covers}")
        self.assertNotIn("AID38", shipped.get("playback_rows") or {})
        self.assertNotIn("capped_until_tested", shipped)


if __name__ == "__main__":
    unittest.main()
