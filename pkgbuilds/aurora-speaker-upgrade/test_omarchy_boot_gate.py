#!/usr/bin/python3 -I
"""Unit and systemd integration tests for omarchy-boot-gate and aurora-speaker-upgrade patches."""
import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.realpath(__file__))
GATE = os.path.join(HERE, "omarchy-boot-gate")
UPGRADE_DIR = os.environ.get("AURORA_UPGRADE_DIR")
GATE_JSON = os.environ.get("AURORA_GATE_JSON")
SKIP_EXIT = 77

PROFILES_WITH_VISENSE = (
    "j180", "j274", "j293", "j313", "j314", "j316", "j375", "j413", "j414",
    "j415", "j416", "j473", "j474", "j475", "j493", "j504", "j514", "j516",
    "j575", "j604", "j613", "j614", "j615", "j616",
)


class BootGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.dt = os.path.join(self.root, "dt")
        self.profiles = os.path.join(self.root, "profiles")
        self.setting = os.path.join(self.root, "interface")
        self.off_switch = os.path.join(self.root, "no-speakerguardd-v2")
        self.v2_libexec = os.path.join(self.root, "v2-libexec")
        self.lzfse = os.path.join(self.root, "lzfse")
        os.makedirs(self.dt)
        os.makedirs(os.path.join(self.profiles, "apple"))
        os.makedirs(self.v2_libexec)
        for binary in ("speakerguardd", "speakerguardd-provision", "speakerguardd-selfcheck"):
            p = os.path.join(self.v2_libexec, binary)
            open(p, "w", encoding="utf-8").close()
            os.chmod(p, 0o755)
        open(self.lzfse, "w", encoding="utf-8").close()
        os.chmod(self.lzfse, 0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def set_board(self, compat):
        with open(os.path.join(self.dt, "compatible"), "wb") as f:
            f.write(compat.encode("ascii") + b"\0apple,arm-platform\0")

    def add_profile(self, model, content="[Globals]\nvisense_pcm = 1\n"):
        with open(os.path.join(self.profiles, "apple", f"{model}.conf"), "w", encoding="utf-8") as f:
            f.write(content)

    def run_gate(self):
        return subprocess.run(
            [
                sys.executable, "-I", GATE,
                "--dt", self.dt,
                "--setting", self.setting,
                "--off-switch", self.off_switch,
                "--profiles", self.profiles,
                "--v2-libexec", self.v2_libexec,
                "--lzfse", self.lzfse,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_all_24_speakersafetyd_profiles_are_skipped_with_exit_77(self):
        for model in PROFILES_WITH_VISENSE:
            for suffix in ("", "s", "c", "d", "m"):
                self.set_board(f"apple,{model}{suffix}")
                r = self.run_gate()
                self.assertEqual(r.returncode, SKIP_EXIT, f"{model}{suffix} should skip with exit {SKIP_EXIT}: {r.stderr}")
        self.add_profile("j999")
        self.set_board("apple,j999s")
        r = self.run_gate()
        self.assertEqual(r.returncode, SKIP_EXIT, r.stderr)

    def test_j700_neo_is_skipped_with_exit_77(self):
        self.set_board("apple,j700")
        r = self.run_gate()
        self.assertEqual(r.returncode, SKIP_EXIT, r.stderr)

    def test_cleared_silent_boards_are_allowed(self):
        for model in PROFILES_WITH_VISENSE:
            self.add_profile(model)
        for imac in ("j456", "j457"):
            self.add_profile(imac, "[Globals]\n# no visense_pcm\n")
        for board in ("j713", "j704", "j714s", "j714c", "j716s", "j716c",
                      "j813", "j815", "j873g", "j873s", "k114s", "k114c"):
            self.set_board(f"apple,{board}")
            r = self.run_gate()
            self.assertEqual(r.returncode, 0, f"{board} should be allowed: {r.stderr}")

    def test_off_switch_always_skips_with_exit_77_even_when_already_switched(self):
        self.set_board("apple,j815")
        with open(self.setting, "w", encoding="utf-8") as f:
            f.write("v2\n")
        with open(self.off_switch, "w", encoding="utf-8") as f:
            f.write("")
        r = self.run_gate()
        self.assertEqual(r.returncode, SKIP_EXIT, r.stderr)

    def test_already_switched_v1_board_passes_through_without_off_switch(self):
        self.add_profile("j414")
        self.set_board("apple,j414c")
        with open(self.setting, "w", encoding="utf-8") as f:
            f.write("v2\n")
        r = self.run_gate()
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_missing_profiles_dir_fails_closed_with_exit_77(self):
        os.rmdir(os.path.join(self.profiles, "apple"))
        self.set_board("apple,j815")
        r = self.run_gate()
        self.assertEqual(r.returncode, SKIP_EXIT, r.stderr)

    def test_missing_v2_daemon_or_lzfse_skips_with_exit_77(self):
        self.set_board("apple,j815")
        self.assertEqual(self.run_gate().returncode, 0)
        for binary in ("speakerguardd", "speakerguardd-provision", "speakerguardd-selfcheck"):
            p = os.path.join(self.v2_libexec, binary)
            os.unlink(p)
            r = self.run_gate()
            self.assertEqual(r.returncode, SKIP_EXIT, f"missing {binary} must skip: {r.stderr}")
            open(p, "w", encoding="utf-8").close()
            os.chmod(p, 0o755)
        os.unlink(self.lzfse)
        r = self.run_gate()
        self.assertEqual(r.returncode, SKIP_EXIT, f"missing lzfse must skip: {r.stderr}")

        policy = os.path.join(HERE, "50-omarchy-boot-policy.conf")
        with open(policy, encoding="utf-8") as f:
            ptext = f.read()
        for needed in (
            "ConditionFileIsExecutable=/usr/lib/speakerguardd-v2/speakerguardd",
            "ConditionFileIsExecutable=/usr/lib/speakerguardd-v2/speakerguardd-provision",
            "ConditionFileIsExecutable=/usr/lib/speakerguardd-v2/speakerguardd-selfcheck",
            "ConditionFileIsExecutable=/usr/bin/lzfse",
        ):
            self.assertIn(needed, ptext)

    def test_non_apple_machine_is_skipped_with_exit_77(self):
        r = self.run_gate()
        self.assertEqual(r.returncode, SKIP_EXIT, r.stderr)

    def test_recipe_version_pins_and_conflicts(self):
        pkgbuild = os.path.join(HERE, "PKGBUILD")
        if os.path.isfile(pkgbuild):
            with open(pkgbuild, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("conflicts=('speakerguardd-v2<1.0.0alpha.2-2')", text)
        mac_pkgbuild = os.path.normpath(os.path.join(HERE, "..", "omarchy-mac", "PKGBUILD"))
        if os.path.isfile(mac_pkgbuild):
            with open(mac_pkgbuild, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("'speakerguardd-v2>=1.0.0alpha.2-2'", text)
            self.assertIn("'aurora-speaker-upgrade>=0.1-2'", text)

    def test_real_systemd_execcondition_with_success_exit_status_1_2(self):
        if not shutil.which("systemd-run"):
            self.skipTest("systemd-run not available")
        probe = subprocess.run(["systemd-run", "--user", "--wait", "--collect", "-q", "true"],
                               capture_output=True, text=True, timeout=30)
        if probe.returncode != 0:
            self.skipTest("no usable user systemd manager (e.g. CI without a user bus)")

        def run_under_systemd(board, off=False):
            self.set_board(f"apple,{board}")
            if os.path.exists(self.off_switch):
                os.unlink(self.off_switch)
            if off:
                open(self.off_switch, "w").close()
            sentinel = os.path.join(self.root, f"ran-{board}-{int(off)}")
            if os.path.exists(sentinel):
                os.unlink(sentinel)
            exec_cond = (
                f"{GATE} --dt {self.dt} --setting {self.setting} --off-switch {self.off_switch} "
                f"--profiles {self.profiles} --v2-libexec {self.v2_libexec} --lzfse {self.lzfse}"
            )
            r = subprocess.run(
                [
                    "systemd-run", "--user", "--wait", "--collect",
                    "-p", "Type=oneshot",
                    "-p", "SuccessExitStatus=1 2",
                    "-p", "RestartForceExitStatus=4",
                    "-p", f"ExecCondition={exec_cond}",
                    "/bin/sh", "-c", f"touch {sentinel}",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            return r, os.path.exists(sentinel)

        for board, off in (("j616s", False), ("j414c", False), ("j700", False), ("j815", True)):
            r, ran = run_under_systemd(board, off=off)
            self.assertFalse(ran, f"ExecStart MUST NOT run on {board} (off={off}): {r.stdout} {r.stderr}")
            self.assertIn("exec-condition", (r.stdout + r.stderr).lower(), f"expected exec-condition skip on {board}: {r.stdout} {r.stderr}")

        r, ran = run_under_systemd("j815", off=False)
        self.assertTrue(ran, f"ExecStart SHOULD run on cleared j815: {r.stdout} {r.stderr}")


@unittest.skipUnless(UPGRADE_DIR and os.path.isdir(UPGRADE_DIR), "AURORA_UPGRADE_DIR not set")
class UpgradePatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if UPGRADE_DIR not in sys.path:
            sys.path.insert(0, UPGRADE_DIR)
        from aurora_speaker_upgrade import upgrade as up
        cls.up = up

    def test_unit_success_exit_status_never_contains_gate_skip_exit(self):
        unit_path = os.path.join(UPGRADE_DIR, "systemd", "aurora-speaker-upgrade.service")
        self.assertTrue(os.path.isfile(unit_path), unit_path)
        with open(unit_path, encoding="utf-8") as _f:
            text = _f.read()
        for key in ("SuccessExitStatus", "RestartForceExitStatus"):
            for m in re.finditer(rf"^{key}=(.+)$", text, re.M):
                codes = {int(tok) for tok in m.group(1).split() if tok.isdigit()}
                self.assertNotIn(SKIP_EXIT, codes, f"{key}={m.group(1)} collides with omarchy-boot-gate exit {SKIP_EXIT}")

    def test_in_process_boot_policy_blocks_speakersafetyd_and_neo_even_without_systemd(self):
        up = self.up
        with tempfile.TemporaryDirectory() as td:
            dt = os.path.join(td, "dt")
            profs = os.path.join(td, "profiles")
            os.makedirs(dt)
            os.makedirs(os.path.join(profs, "apple"))
            v2_libexec = os.path.join(td, "v2-libexec")
            lzfse = os.path.join(td, "lzfse")
            os.makedirs(v2_libexec)
            for binary in ("speakerguardd", "speakerguardd-provision", "speakerguardd-selfcheck"):
                p = os.path.join(v2_libexec, binary)
                open(p, "w", encoding="utf-8").close()
                os.chmod(p, 0o755)
            open(lzfse, "w", encoding="utf-8").close()
            os.chmod(lzfse, 0o755)
            for board in ("j616s", "j604", "j614s", "j414c", "j700"):
                with open(os.path.join(dt, "compatible"), "wb") as f:
                    f.write(f"apple,{board}\0apple,arm-platform\0".encode("ascii"))
                ns = types.SimpleNamespace(
                    at_boot=True,
                    boot_gate=GATE,
                    dt=dt,
                    profiles=profs,
                    v2_libexec=v2_libexec,
                    lzfse=lzfse,
                    store=os.path.join(td, "store"),
                    off_switch=os.path.join(td, "no-off"),
                    adt=os.path.join(td, "should-not-be-read"),
                )
                with self.assertRaises(up.Refused, msg=f"cmd_run(--at-boot) must refuse {board}"):
                    up.cmd_run(ns)

    def test_off_switch_refuses_check_run_interface_apply_and_cli_check_json(self):
        with tempfile.TemporaryDirectory() as td:
            off = os.path.join(td, "no-speakerguardd-v2")
            with open(off, "w", encoding="utf-8") as f:
                f.write("")
            with self.assertRaises(self.up.Refused):
                self.up.check_off_switch(off)
            out_json = os.path.join(td, "check.json")
            lock_file = os.path.join(td, "upgrade.lock")
            scratch = os.path.join(td, "scratch")
            with mock.patch.object(self.up, "LOCK", lock_file), \
                    mock.patch.object(os, "geteuid", return_value=0):
                rc = self.up.main([
                    "check", "--json", out_json, "--off-switch", off,
                    "--store", os.path.join(td, "store"), "--scratch", scratch,
                ])
            self.assertEqual(rc, self.up.EXIT_REFUSED)
            self.assertTrue(os.path.isfile(out_json), "main(['check', '--json', ...]) must write refusal JSON")
            with open(out_json, encoding="utf-8") as _f:
                data = json.loads(_f.read())
            self.assertEqual(data["result"], "refused")
            self.assertEqual(data["steps"][0]["name"], "off-switch")
            self.assertEqual(data["steps"][0]["result"], "refused")

            ns = types.SimpleNamespace(
                at_boot=False,
                adt=os.path.join(td, "missing-adt"),
                store=os.path.join(td, "store"),
                off_switch=off,
            )
            with self.assertRaises(self.up.Refused):
                self.up.cmd_run(ns)
            with self.assertRaises(self.up.Refused):
                self.up.cmd_interface_apply(ns)

    def test_logind_session_detection_only_defers_on_explicit_locked_hint_yes(self):
        up = self.up

        def fake_run(props_by_sid):
            def _run(cmd, timeout=5):
                if cmd[:2] == ["loginctl", "list-sessions"]:
                    out = "\n".join(f"{sid} 1000 scott seat0 100 user tty1 no -" for sid in props_by_sid)
                    return subprocess.CompletedProcess(cmd, 0, out, "")
                if cmd[:2] == ["loginctl", "show-session"]:
                    sid = cmd[2]
                    out = "\n".join(f"{k}={v}" for k, v in props_by_sid[sid].items())
                    return subprocess.CompletedProcess(cmd, 0, out, "")
                return subprocess.CompletedProcess(cmd, 1, "", "")
            return _run

        self.assertEqual(
            up.omarchy_active_graphical_session(run_fn=fake_run({
                "1": {"Seat": "seat0", "Class": "user", "Type": "wayland", "Active": "yes", "LockedHint": "no", "User": "1000"},
            })),
            (1000, False),
        )
        self.assertEqual(
            up.omarchy_active_graphical_session(run_fn=fake_run({
                "1": {"Seat": "seat0", "Class": "user", "Type": "wayland", "Active": "yes", "LockedHint": "yes", "User": "1000"},
            })),
            (1000, True),
        )
        self.assertIsNone(
            up.omarchy_active_graphical_session(run_fn=fake_run({
                "1": {"Seat": "seat0", "Class": "user", "Type": "tty", "Active": "yes", "LockedHint": "yes", "User": "1000"},
                "2": {"Seat": "", "Class": "manager", "Type": "unspecified", "Active": "yes", "LockedHint": "no", "User": "1000"},
            }))
        )
        def failing_run(cmd, timeout=5):
            raise FileNotFoundError("loginctl")
        self.assertEqual(up.omarchy_active_graphical_session(run_fn=failing_run), "unknown")
        self.assertEqual(
            up.omarchy_active_graphical_session(
                run_fn=lambda cmd, timeout=5: subprocess.CompletedProcess(cmd, 1, "", "bus error")
            ),
            "unknown",
        )
        def failing_show(cmd, timeout=5):
            if cmd[:2] == ["loginctl", "list-sessions"]:
                return subprocess.CompletedProcess(cmd, 0, "1 1000 scott seat0 100 user tty1 no -\n", "")
            return subprocess.CompletedProcess(cmd, 1, "", "timeout")
        self.assertEqual(up.omarchy_active_graphical_session(run_fn=failing_show), "unknown")

    def test_omarchy_lock_state_uses_user_systemd_env_and_omarchy_locker(self):
        up = self.up
        seen_envs = []

        def make_probe(locked_rc, shell_json='{"locked":false,"secure":false,"requested":false}', env_rc=0):
            def _probe(uid, gid, env, cmd, timeout=5):
                if cmd[:3] == ["systemctl", "--user", "show-environment"]:
                    out = (
                        "HYPRLAND_INSTANCE_SIGNATURE=sig123\n"
                        "OMARCHY_PATH=/usr/share/omarchy\n"
                        "WAYLAND_DISPLAY=wayland-1\n"
                        "PATH=/usr/share/omarchy/bin:/usr/bin\n"
                    )
                    return subprocess.CompletedProcess(cmd, env_rc, out if env_rc == 0 else "", "")
                if cmd[0].endswith("omarchy-hyprland-session-locked"):
                    seen_envs.append(dict(env))
                    return subprocess.CompletedProcess(cmd, locked_rc, "", "")
                if cmd[0].endswith("omarchy-shell"):
                    return subprocess.CompletedProcess(cmd, 0, shell_json, "")
                return subprocess.CompletedProcess(cmd, 1, "", "")
            return _probe

        uinfo = lambda uid: ("scott", 1000, "/home/scott", "/run/user/1000")
        finder = lambda name, env: f"/usr/share/omarchy/bin/{name}"

        # Unlocked: Hyprland returns 1 and omarchy-shell reports unlocked;
        # HYPRLAND_INSTANCE_SIGNATURE and LC_ALL=C.UTF-8 are passed
        self.assertEqual(up.omarchy_lock_state(1000, False, probe=make_probe(1), user_info=uinfo, find_helper=finder), "unlocked")
        self.assertEqual(seen_envs[-1].get("HYPRLAND_INSTANCE_SIGNATURE"), "sig123")
        self.assertEqual(seen_envs[-1].get("WAYLAND_DISPLAY"), "wayland-1")
        self.assertEqual(seen_envs[-1].get("OMARCHY_PATH"), "/usr/share/omarchy")
        self.assertEqual(seen_envs[-1].get("LC_ALL"), "C.UTF-8")

        # Locked via Hyprland (rc=0) even when logind LockedHint=no!
        self.assertEqual(up.omarchy_lock_state(1000, False, probe=make_probe(0), user_info=uinfo, find_helper=finder), "locked")
        # Locked via omarchy-shell lock status (secure=true) even when Hyprland returns 1
        self.assertEqual(up.omarchy_lock_state(1000, False, probe=make_probe(1, '{"secure":true}'), user_info=uinfo, find_helper=finder), "locked")
        # Exit 2 or systemctl show-environment error -> "unknown" (defers until next boot)
        self.assertEqual(up.omarchy_lock_state(1000, False, probe=make_probe(2), user_info=uinfo, find_helper=finder), "unknown")
        self.assertEqual(up.omarchy_lock_state(1000, False, probe=make_probe(1, env_rc=1), user_info=uinfo, find_helper=finder), "unknown")

        # Failed, timed-out, or empty omarchy-shell lock status -> "unknown" while
        # Quickshell is running or indeterminate (never "unlocked"), and "unlocked"
        # once Hyprland says unlocked and Quickshell confirms 0 running instances
        # (e.g. Omarchy Tiny / no-Quickshell session).
        with tempfile.TemporaryDirectory() as td:
            omarchy_dir = os.path.join(td, "omarchy")
            os.makedirs(os.path.join(omarchy_dir, "shell"))
            open(os.path.join(omarchy_dir, "shell", "shell.qml"), "w").close()

            def make_shell_fail_probe(shell_result, qs_result):
                def _probe(uid, gid, env, cmd, timeout=5):
                    if cmd[:3] == ["systemctl", "--user", "show-environment"]:
                        return subprocess.CompletedProcess(
                            cmd, 0,
                            f"HYPRLAND_INSTANCE_SIGNATURE=s\nOMARCHY_PATH={omarchy_dir}\nWAYLAND_DISPLAY=wayland-1\n",
                            "",
                        )
                    if cmd[0].endswith("omarchy-hyprland-session-locked"):
                        return subprocess.CompletedProcess(cmd, 1, "", "")
                    if cmd[0].endswith("omarchy-shell"):
                        return shell_result
                    if os.path.basename(cmd[0]) == "quickshell":
                        return qs_result
                    return subprocess.CompletedProcess(cmd, 1, "", "")
                return _probe

            for qs_res in (
                subprocess.CompletedProcess(["quickshell", "list"], 0, '[{"pid":123}]', ""),
                subprocess.CompletedProcess(["quickshell", "list"], 1, "", "error"),
            ):
                for bad_sr in (
                    None,
                    subprocess.CompletedProcess(["omarchy-shell", "lock", "status"], 1, "", "busy"),
                    subprocess.CompletedProcess(["omarchy-shell", "lock", "status"], 0, "   \n", ""),
                ):
                    self.assertEqual(
                        up.omarchy_lock_state(1000, False, probe=make_shell_fail_probe(bad_sr, qs_res), user_info=uinfo, find_helper=finder),
                        "unknown",
                    )

            # No running Quickshell instances (Omarchy Tiny) + Hyprland unlocked -> "unlocked"
            no_qs = subprocess.CompletedProcess(["quickshell", "list"], 0, "No running instances for config", "")
            shell_missing = subprocess.CompletedProcess(["omarchy-shell", "lock", "status"], 1, "", "omarchy-shell is not running")
            self.assertEqual(
                up.omarchy_lock_state(1000, False, probe=make_shell_fail_probe(shell_missing, no_qs), user_info=uinfo, find_helper=finder),
                "unlocked",
            )

    def test_run_as_user_drops_supplementary_groups_when_root(self):
        up = self.up
        captured = {}

        def fake_subproc_run(cmd, **kw):
            captured.update(kw)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(os, "geteuid", return_value=0), \
                mock.patch.object(subprocess, "run", side_effect=fake_subproc_run):
            up._omarchy_run_as_user(1000, 1000, {"PATH": "/usr/bin"}, ["true"])
        self.assertEqual(captured.get("user"), 1000)
        self.assertEqual(captured.get("group"), 1000)
        self.assertEqual(captured.get("extra_groups"), [])

    def test_user_systemd_env_sets_lc_all_utf8(self):
        up = self.up
        seen = []

        def fake_probe(uid, gid, env, cmd, timeout=5):
            seen.append((list(cmd), dict(env)))
            return subprocess.CompletedProcess(
                cmd, 0,
                "HYPRLAND_INSTANCE_SIGNATURE=sig1\n"
                "OMARCHY_PATH=/usr/share/omarchy\n"
                "WAYLAND_DISPLAY=wayland-1\n"
                "LC_ALL=C\n"
                "PATH=/usr/bin:/bin\n",
                "",
            )

        env = up._omarchy_user_systemd_env(1000, 1000, "scott", "/home/scott", "/run/user/1000", probe=fake_probe)
        self.assertEqual(seen[0][1].get("LC_ALL"), "C.UTF-8")
        self.assertEqual(env.get("LC_ALL"), "C.UTF-8")
        self.assertIn("/usr/share/omarchy/bin", env["PATH"].split(":"))

    def test_check_boot_policy_fails_closed_when_gate_missing(self):
        up = self.up
        with tempfile.TemporaryDirectory() as td:
            ns = types.SimpleNamespace(
                at_boot=True,
                boot_gate=os.path.join(td, "missing-gate"),
                store=os.path.join(td, "store"),
                off_switch=os.path.join(td, "no-off"),
                adt=os.path.join(td, "no-adt"),
            )
            with self.assertRaises(up.Refused):
                up.check_boot_policy(ns)

    def test_reset_retry_count_clears_session_tries(self):
        up = self.up
        with tempfile.TemporaryDirectory() as td:
            a = types.SimpleNamespace(store=td, graph_dir=td, seat_pending=os.path.join(td, "seat-pending"))
            run_dir = up.run_dir_of(a)
            os.makedirs(run_dir, exist_ok=True)
            for name in ("unsteady-tries", "network-tries", "session-tries"):
                with open(os.path.join(run_dir, name), "w", encoding="utf-8") as f:
                    f.write("2\n")
            up.reset_retry_count(a)
            for name in ("unsteady-tries", "network-tries", "session-tries"):
                self.assertFalse(os.path.exists(os.path.join(run_dir, name)), f"{name} should be removed")

    def test_session_pipewire_waiting_never_bypasses_lock_or_repair_lock(self):
        up = self.up
        with tempfile.TemporaryDirectory() as td:
            a = types.SimpleNamespace(at_boot=True, store=td, graph_dir=td)
            uid, gid = os.getuid(), os.getgid()
            # LockedHint=yes must defer even when session_pipewire_waiting is True.
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, True)), \
                    mock.patch.object(up, "session_pipewire_waiting", return_value=True), \
                    mock.patch.object(up, "next_retry_delay", return_value=30), \
                    mock.patch.object(up, "mark_retry_pending"):
                with self.assertRaises(up.SessionDeferred):
                    with up.omarchy_audio_repair_guard(a):
                        self.fail("must not enter guard while locked even if pipewire is waiting")

            # Unlocked + session_pipewire_waiting=True must STILL hold omarchy-audio-repair.lock.
            lock_path = os.path.join(td, "omarchy-audio-repair.lock")
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                    mock.patch.object(up, "session_pipewire_waiting", return_value=True), \
                    mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"), \
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)):
                with up.omarchy_audio_repair_guard(a):
                    probe = open(lock_path, "r+")
                    try:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        probe.close()

    def test_lock_open_error_and_missing_user_info_fail_closed(self):
        up = self.up
        with tempfile.TemporaryDirectory() as td:
            a = types.SimpleNamespace(at_boot=True, store=td, graph_dir=td)
            uid, gid = os.getuid(), os.getgid()
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                    mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"), \
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)), \
                    mock.patch.object(os, "open", side_effect=PermissionError("denied")), \
                    mock.patch.object(up, "clear_retry_pending") as clear_mock:
                with self.assertRaises(up.SessionDeferred):
                    with up.omarchy_audio_repair_guard(a):
                        self.fail("must fail closed on lock open OSError")
                clear_mock.assert_called_once()

            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                    mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"), \
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=None), \
                    mock.patch.object(up, "clear_retry_pending") as clear_mock:
                with self.assertRaises(up.SessionDeferred):
                    with up.omarchy_audio_repair_guard(a):
                        self.fail("must fail closed when seat user runtime dir is unavailable")
                clear_mock.assert_called_once()

            # Non-regular lock entry (e.g. FIFO in user-writable runtime dir) must fail closed
            # without blocking or calling fchown/flock.
            fifo_path = os.path.join(td, "omarchy-audio-repair.lock")
            os.mkfifo(fifo_path, 0o600)
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                    mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"), \
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)), \
                    mock.patch.object(os, "fchown", side_effect=AssertionError("must not fchown non-regular file")), \
                    mock.patch.object(up, "clear_retry_pending") as clear_mock:
                with self.assertRaises(up.SessionDeferred):
                    with up.omarchy_audio_repair_guard(a):
                        self.fail("must fail closed on FIFO at lock path")
                clear_mock.assert_called_once()

    def test_off_switch_created_during_download_aborts_before_stopping_audio(self):
        up = self.up
        from aurora_speaker_upgrade import collect

        with tempfile.TemporaryDirectory() as td:
            off = os.path.join(td, "no-speakerguardd-v2")
            store = os.path.join(td, "store")
            pconf = os.path.join(td, "provision.conf")
            prep_lock = os.path.join(td, "prepare.lock")
            a = types.SimpleNamespace(
                store=store, adt=None, at_boot=True, force=False, ipsw=None, no_switch=False,
                chosen=collect.CHOSEN_SPID, installer_dirs=[], scratch=os.path.join(td, "s"),
                seat_pending=os.path.join(td, "seat-pending"), notice=os.path.join(td, "notice"),
                graph_dir=td, off_switch=off,
            )
            fake_bundle = {up.audio_tuning.MANIFEST: b'{"unit_id":"u1","aid":"AID43","macos_build":"26B123"}'}
            fake_prov = {"source": "ipsw", "macos_build": "26B123", "aid": "AID43"}
            touched = []

            def acquire_and_create_off(*args, **kw):
                open(off, "w").close()
                return fake_bundle, fake_prov

            patches = [
                mock.patch.object(up, "PROVISION_CONF", pconf),
                mock.patch.object(up, "PREPARE_LOCK", prep_lock),
                mock.patch.object(up, "check_boot_policy", lambda _a: None),
                mock.patch.object(up, "refusal_key", lambda *args, **kw: "k-r5"),
                mock.patch.object(collect, "Identity", lambda _=None: types.SimpleNamespace(
                    unit="u1", acoustic="43", board="j815", matches_dt=lambda: True)),
                mock.patch.object(up, "wait_interface_mode", return_value=("dual", "1")),
                mock.patch.object(up, "playback_proof", return_value=[{"covers": ["x"]}]),
                mock.patch.object(up, "card_identity", return_value="AppleJ815"),
                mock.patch.object(up, "collect_key", return_value="k1"),
                mock.patch.object(up, "acquire_waiting", side_effect=acquire_and_create_off),
                mock.patch.object(up, "same_speaker_card"),
                mock.patch.object(up, "older_stop", side_effect=lambda: touched.append("older_stop")),
                mock.patch.object(up, "provision", side_effect=lambda *args: touched.append("provision")),
                mock.patch.object(up, "session_stop", side_effect=lambda: touched.append("session_stop")),
                mock.patch.object(up, "seat0_session", return_value=("c1", "scott", "user")),
                mock.patch.object(up, "preparing_sink_off"),
                mock.patch.object(up, "omarchy_active_graphical_session", return_value=None),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                with self.assertRaises(up.OffSwitchRefused):
                    up.cmd_run(a)
            self.assertEqual(touched, [], "off switch created during download must abort before touching daemons")
            self.assertFalse(os.path.exists(pconf))
            self.assertFalse(os.path.exists(os.path.join(store, "refused.json")),
                             "mid-download off-switch refusal must NEVER poison refused.json")
            # Broken symlink at off_switch must not be treated as active opt-out (matches systemd ConditionPathExists)
            os.unlink(off)
            os.symlink(os.path.join(td, "missing-target"), off)
            up.check_off_switch(off)

    def test_loginctl_unknown_retries_then_defers_to_next_boot(self):
        up = self.up
        with tempfile.TemporaryDirectory() as td:
            a = types.SimpleNamespace(at_boot=True, store=td, graph_dir=td)
            sleeps = []
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value="unknown"), \
                    mock.patch.object(up, "_omarchy_has_systemd_or_omarchy", return_value=True), \
                    mock.patch.object(up, "clear_retry_pending") as clear_mock:
                with self.assertRaises(up.SessionDeferred) as ctx:
                    with up.omarchy_audio_repair_guard(a, sleep=sleeps.append):
                        self.fail("must defer on persistent loginctl unknown")
            self.assertEqual(sleeps, [10.0, 10.0, 10.0])
            self.assertIsNone(getattr(ctx.exception, "retry_delay", None))
            clear_mock.assert_called_once()

    def test_live_session_stop_stops_and_restores_quickshell_in_watchdog_order(self):
        up = self.up
        with tempfile.TemporaryDirectory() as td:
            omarchy_dir = os.path.join(td, "omarchy")
            os.makedirs(os.path.join(omarchy_dir, "shell"))
            open(os.path.join(omarchy_dir, "shell", "shell.qml"), "w").close()
            a = types.SimpleNamespace(at_boot=True, store=td, graph_dir=td)
            uid, gid = os.getuid(), os.getgid()
            events = []
            shell_alive = [True]

            def fake_probe(u, g, env, cmd, timeout=5):
                self.assertEqual(env.get("LC_ALL"), "C.UTF-8")
                base = os.path.basename(cmd[0])
                if base == "systemctl":
                    out = (
                        f"HYPRLAND_INSTANCE_SIGNATURE=sig1\n"
                        f"OMARCHY_PATH={omarchy_dir}\n"
                        f"WAYLAND_DISPLAY=wayland-1\n"
                        f"PATH=/usr/share/omarchy/bin:/usr/bin\n"
                    )
                    return subprocess.CompletedProcess(cmd, 0, out, "")
                if base == "quickshell" and len(cmd) > 1 and cmd[1] == "list":
                    events.append("quickshell-list")
                    out = '[{"pid":123}]' if shell_alive[0] else "No running instances for config"
                    return subprocess.CompletedProcess(cmd, 0, out, "")
                if base == "quickshell" and len(cmd) > 1 and cmd[1] == "kill":
                    events.append("quickshell-kill")
                    shell_alive[0] = False
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if base == "omarchy-restart-shell":
                    events.append("omarchy-restart-shell")
                    shell_alive[0] = True
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if base == "omarchy-shell" and cmd[1:] == ["lock", "status"]:
                    events.append("lock-status")
                    return subprocess.CompletedProcess(cmd, 0, '{"secure":true}', "")
                return subprocess.CompletedProcess(cmd, 1, "", "")

            def fake_session(verb, limit):
                events.append(verb)
                return True

            finder = lambda name, env: f"/usr/share/omarchy/bin/{name}" if name != "quickshell" else "/usr/bin/quickshell"
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                    mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"), \
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)), \
                    mock.patch.object(up, "_omarchy_run_as_user", side_effect=fake_probe), \
                    mock.patch.object(up, "_omarchy_find_helper", side_effect=finder), \
                    mock.patch.object(up, "_session", side_effect=fake_session), \
                    mock.patch.object(up, "_omarchy_boottime", return_value=100.0), \
                    mock.patch.object(up, "_omarchy_monotonic", return_value=100.0):
                with up.omarchy_audio_repair_guard(a):
                    up.session_stop()
                    up.session_start()

            self.assertEqual(events, [
                "quickshell-list", "quickshell-kill", "quickshell-list",
                "session-stop", "session-start", "omarchy-restart-shell",
            ])

            # Abort between session_stop and session_start still restores shell via finally,
            # and a suspend jump (> 5 s) triggers relock.
            events.clear()
            shell_alive[0] = True
            boot_vals = iter([100.0, 120.0])  # +20 s suspend jump while shell was down
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                    mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"), \
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)), \
                    mock.patch.object(up, "_omarchy_run_as_user", side_effect=fake_probe), \
                    mock.patch.object(up, "_omarchy_find_helper", side_effect=finder), \
                    mock.patch.object(up, "_session", side_effect=fake_session), \
                    mock.patch.object(up, "_omarchy_boottime", side_effect=lambda: next(boot_vals)), \
                    mock.patch.object(up, "_omarchy_monotonic", return_value=100.0):
                with self.assertRaises(RuntimeError):
                    with up.omarchy_audio_repair_guard(a):
                        up.session_stop()
                        raise RuntimeError("boom before session_start")
            self.assertIn("omarchy-restart-shell", events)
            self.assertIn("lock-status", events)

            # Shell stop unknown / failed defers without stopping audio.
            for shell_state in ("unknown", "failed"):
                events.clear()
                brought_back = []
                with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                        mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"), \
                        mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)), \
                        mock.patch.object(up, "_omarchy_user_systemd_env", return_value={"OMARCHY_PATH": omarchy_dir, "LC_ALL": "C.UTF-8"}), \
                        mock.patch.object(up, "_omarchy_stop_shell", return_value=shell_state), \
                        mock.patch.object(up, "_omarchy_bring_back_shell", side_effect=lambda *args: brought_back.append(1)), \
                        mock.patch.object(up, "_session", side_effect=fake_session), \
                        mock.patch.object(up, "next_retry_delay", return_value=30), \
                        mock.patch.object(up, "mark_retry_pending"):
                    with self.assertRaises(up.SessionDeferred):
                        with up.omarchy_audio_repair_guard(a):
                            up.session_stop()
                self.assertEqual(events, [])
                self.assertEqual(bool(brought_back), shell_state == "failed")

    def test_selfcheck_sched_other_retry_rechecks_lock_before_session_stop(self):
        up = self.up
        with tempfile.TemporaryDirectory() as td:
            a = types.SimpleNamespace(scratch=td, at_boot=True, store=td, graph_dir=td,
                                      seat_pending=os.path.join(td, "seat-pending"))
            uid, gid = os.getuid(), os.getgid()
            session_calls = []
            lock_states = iter(["unlocked", "locked"])  # locks during the 22 s wait

            def fake_run(argv, **kw):
                if "--help" in argv:
                    return subprocess.CompletedProcess(argv, 0, "verify --before-start --switch-interface", "")
                if "verify" in argv:
                    js = argv[argv.index("--json") + 1]
                    with open(js, "w", encoding="utf-8") as f:
                        json.dump({"steps": [{"name": "graph", "result": "refused",
                                              "detail": "PipeWire sgv2-speakers runs with SCHED_OTHER"}]}, f)
                    return subprocess.CompletedProcess(argv, 1, "", "")
                return subprocess.CompletedProcess(argv, 0, "", "")

            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                    mock.patch.object(up, "omarchy_lock_state", side_effect=lambda *args, **kw: next(lock_states)), \
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)), \
                    mock.patch.object(up, "tool", return_value="/fake/selfcheck"), \
                    mock.patch.object(up, "run", fake_run), \
                    mock.patch.object(up, "run_v2", fake_run), \
                    mock.patch.object(up, "graph_activate"), \
                    mock.patch.object(up, "mark_preparing"), \
                    mock.patch.object(up, "wait_session_pipewire", return_value=True), \
                    mock.patch.object(up, "rtkit_ready", return_value=True), \
                    mock.patch.object(up, "_session", side_effect=lambda verb, lim: session_calls.append(verb) or True), \
                    mock.patch.object(up, "next_retry_delay", return_value=30), \
                    mock.patch.object(up, "mark_retry_pending"):
                with self.assertRaises(up.SessionDeferred):
                    with up.omarchy_audio_repair_guard(a):
                        up.selfcheck(a, mode="dual", need_session_uid=uid, sleep=lambda _s: None)
            self.assertEqual(session_calls, [], "must not call _session(session-stop) when screen locked before retry")

    def test_mid_flight_sched_other_session_deferred_schedules_retry_without_restarting_audio(self):
        """End-to-end dual-interface --at-boot run where need_session_uid skips
        initial session_stop(), IF_V2 is selected, and selfcheck()'s SCHED_OTHER
        retry hits mid-flight SessionDeferred ('locked' or transient 'unknown').
        Does NOT mock graph_deactivate: asserts schedule_retry() is armed, runtime
        graph drop-ins are cleared with state=result=off, and zero deactivate or
        PipeWire/WirePlumber user-systemctl restarts occur."""
        up = self.up
        from aurora_speaker_upgrade import collect

        for mid_state in ("locked", "unknown"):
            with self.subTest(mid_state=mid_state), tempfile.TemporaryDirectory() as td:
                store = os.path.join(td, "store")
                pconf = os.path.join(td, "provision.conf")
                v2conf = os.path.join(td, "speakerguardd.conf")
                with open(v2conf, "w", encoding="utf-8") as f:
                    f.write(f"SGV2_USER=scott\nSGV2_UID={os.getuid()}\n")
                gdir = os.path.join(td, "graph")
                for sub, fname in (
                    ("pipewire", "sgv2-j815.conf"),
                    ("wireplumber", "60-sgv2-j815.conf"),
                    ("raw", "50-raw.conf"),
                ):
                    os.makedirs(os.path.join(gdir, sub), exist_ok=True)
                    with open(os.path.join(gdir, sub, fname), "w", encoding="utf-8") as f:
                        f.write("# drop-in\n")
                with open(os.path.join(gdir, "speakerguardd-owns-speakers"), "w", encoding="utf-8") as f:
                    f.write("")
                with open(os.path.join(gdir, "state"), "w", encoding="utf-8") as f:
                    f.write("result=pass\n")

                prep_lock = os.path.join(td, "prepare.lock")
                lock_file = os.path.join(td, "upgrade.lock")
                uid, gid = os.getuid(), os.getgid()
                fake_bundle = {up.audio_tuning.MANIFEST: b'{"unit_id":"u1","aid":"AID43","macos_build":"26B123"}'}
                fake_prov = {"source": "ipsw", "macos_build": "26B123", "aid": "AID43"}
                lock_states = iter(["unlocked", mid_state])
                scheduled = []
                deactivate_calls = []

                def fake_run(argv, **kw):
                    if "deactivate" in argv:
                        deactivate_calls.append(list(argv))
                    if "--help" in argv:
                        return subprocess.CompletedProcess(argv, 0, "verify --before-start --switch-interface deactivate", "")
                    if "verify" in argv:
                        js = argv[argv.index("--json") + 1]
                        with open(js, "w", encoding="utf-8") as f:
                            json.dump({"steps": [{"name": "graph", "result": "refused",
                                                  "detail": "PipeWire sgv2-speakers runs with SCHED_OTHER"}]}, f)
                        return subprocess.CompletedProcess(argv, 1, "", "")
                    return subprocess.CompletedProcess(argv, 0, "", "")

                a = types.SimpleNamespace(
                    cmd="run", store=store, adt=None, at_boot=True, force=False, ipsw=None,
                    no_switch=False, chosen=collect.CHOSEN_SPID, installer_dirs=[],
                    scratch=os.path.join(td, "scratch"),
                    seat_pending=os.path.join(td, "seat-pending"),
                    notice=os.path.join(td, "notice"),
                    graph_dir=gdir, off_switch=os.path.join(td, "no-off"),
                )
                patches = [
                    mock.patch.object(up, "PROVISION_CONF", pconf),
                    mock.patch.object(up, "V2_CONF", v2conf),
                    mock.patch.object(up, "PREPARE_LOCK", prep_lock),
                    mock.patch.object(up, "GRAPH_RUN_DIR", gdir),
                    mock.patch.object(up, "LOCK", lock_file),
                    mock.patch.object(up, "check_boot_policy", lambda _a: None),
                    mock.patch.object(collect, "Identity", lambda _=None: types.SimpleNamespace(
                        unit="u1", acoustic="43", board="j815", matches_dt=lambda: True)),
                    mock.patch.object(up, "wait_interface_mode", return_value=("dual", "1")),
                    mock.patch.object(up, "playback_proof", return_value=[{"covers": ["x"]}]),
                    mock.patch.object(up, "card_identity", return_value="AppleJ815"),
                    mock.patch.object(up, "collect_key", return_value="k1"),
                    mock.patch.object(up, "acquire_waiting", return_value=(fake_bundle, fake_prov)),
                    mock.patch.object(up, "same_speaker_card"),
                    mock.patch.object(up, "older_stop"),
                    mock.patch.object(up, "provision"),
                    mock.patch.object(up, "session_pipewire_waiting", return_value=True),
                    mock.patch.object(up, "interface_set"),
                    mock.patch.object(up, "tool", return_value="/usr/lib/speakerguardd-v2/speakerguardd-selfcheck"),
                    mock.patch.object(up, "run", side_effect=fake_run),
                    mock.patch.object(up, "run_v2", side_effect=fake_run),
                    mock.patch.object(up, "graph_activate"),
                    mock.patch.object(up, "wait_session_pipewire", return_value=True),
                    mock.patch.object(up, "rtkit_ready", return_value=True),
                    mock.patch.object(up, "_sleep_watching_seat"),
                    mock.patch.object(up, "seat0_session", return_value=("c1", "scott", "user")),
                    mock.patch.object(up, "seat0_host", return_value="scott"),
                    mock.patch.object(up, "preparing_sink_off"),
                    mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)),
                    mock.patch.object(up, "omarchy_lock_state", side_effect=lambda *args, **kw: next(lock_states)),
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)),
                    mock.patch.object(up, "_session", side_effect=AssertionError("must not call _session(session-stop/start)")),
                    mock.patch.object(up, "schedule_retry", side_effect=lambda d: scheduled.append(d) or True),
                ]
                with contextlib.ExitStack() as stack:
                    for p in patches:
                        stack.enter_context(p)
                    with self.assertRaises(up.SessionDeferred) as ctx:
                        up.cmd_run(a)
                    self.assertIsNotNone(getattr(ctx.exception, "retry_delay", None),
                                         f"mid-flight {mid_state} must arm retry_delay so speakers recover")
                self.assertEqual(deactivate_calls, [], "must never call speakerguardd-provision deactivate on SessionDeferred")
                self.assertFalse(os.path.exists(os.path.join(gdir, "pipewire", "sgv2-j815.conf")))
                self.assertFalse(os.path.exists(os.path.join(gdir, "raw", "50-raw.conf")))
                self.assertFalse(os.path.exists(os.path.join(gdir, "speakerguardd-owns-speakers")))
                with open(os.path.join(gdir, "state"), encoding="utf-8") as f:
                    self.assertEqual(f.read(), "result=off\n")

    def test_repair_lock_held_across_post_restart_rollback_and_prepare_lock_released(self):
        up = self.up
        from aurora_speaker_upgrade import collect

        with tempfile.TemporaryDirectory() as td:
            store = os.path.join(td, "store")
            pconf = os.path.join(td, "provision.conf")
            lock_path = os.path.join(td, "omarchy-audio-repair.lock")
            prep_lock = os.path.join(td, "prepare.lock")
            uid, gid = os.getuid(), os.getgid()
            a = types.SimpleNamespace(
                store=store, adt=None, at_boot=False, force=False, ipsw=None, no_switch=False,
                chosen=collect.CHOSEN_SPID, installer_dirs=[], scratch=os.path.join(td, "s"),
                seat_pending=os.path.join(td, "seat-pending"), notice=os.path.join(td, "notice"),
                graph_dir=td, off_switch=os.path.join(td, "no-off"),
            )
            fake_bundle = {up.audio_tuning.MANIFEST: b'{"unit_id":"u1","aid":"AID43","macos_build":"26B123"}'}
            fake_prov = {"source": "ipsw", "macos_build": "26B123", "aid": "AID43"}
            observations = {}

            def is_locked(path):
                f = open(path, "r+")
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                    return False
                except BlockingIOError:
                    return True
                finally:
                    f.close()

            def fake_systemctl(*args):
                if args and args[0] == "restart":
                    observations["prepare_locked_at_restart"] = is_locked(prep_lock)
                    observations["repair_locked_at_restart"] = is_locked(lock_path)
                if args and args[0] == "daemon-reload":
                    observations["daemon_reloads"] = observations.get("daemon_reloads", 0) + 1
                return types.SimpleNamespace(returncode=0, stdout="")

            orig_back = up.back_to_floor
            def spy_back(*args, **kw):
                observations["repair_locked_at_rollback"] = is_locked(lock_path)
                return orig_back(*args, **kw)

            patches = [
                mock.patch.object(up, "PROVISION_CONF", pconf),
                mock.patch.object(up, "PREPARE_LOCK", prep_lock),
                mock.patch.object(collect, "Identity", lambda _=None: types.SimpleNamespace(
                    unit="u1", acoustic="43", board="j815", matches_dt=lambda: True)),
                mock.patch.object(up, "wait_interface_mode", return_value=("dual", "1")),
                mock.patch.object(up, "playback_proof", return_value=[{"covers": ["x"]}]),
                mock.patch.object(up, "card_identity", return_value="AppleJ815"),
                mock.patch.object(up, "collect_key", return_value="k1"),
                mock.patch.object(up, "acquire_waiting", return_value=(fake_bundle, fake_prov)),
                mock.patch.object(up, "same_speaker_card"),
                mock.patch.object(up, "older_stop"),
                mock.patch.object(up, "provision"),
                mock.patch.object(up, "interface_set"),
                mock.patch.object(up, "selfcheck", return_value=True),
                mock.patch.object(up, "selfcheck_live", side_effect=up.Refused("live failed")),
                mock.patch.object(up, "systemctl", side_effect=fake_systemctl),
                mock.patch.object(up, "wait_v2", return_value=True),
                mock.patch.object(up, "v2_unit", return_value="speakerguardd-v2.service"),
                mock.patch.object(up, "v2_log", return_value=""),
                mock.patch.object(up, "seat0_session", return_value=("c1", "scott", "user")),
                mock.patch.object(up, "seat0_host", return_value="scott"),
                mock.patch.object(up, "preparing_sink_off"),
                mock.patch.object(up, "graph_deactivate"),
                mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)),
                mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"),
                mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)),
                mock.patch.object(up, "_omarchy_user_systemd_env", return_value={"OMARCHY_PATH": td, "LC_ALL": "C.UTF-8"}),
                mock.patch.object(up, "_omarchy_stop_shell", return_value="none"),
                mock.patch.object(up, "_session", return_value=True),
                mock.patch.object(up, "back_to_floor", side_effect=spy_back),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                with self.assertRaises(up.Refused):
                    up._cmd_run(a)

            self.assertFalse(observations.get("prepare_locked_at_restart"),
                             "prepare.lock MUST be released around systemctl restart v2_unit()")
            self.assertTrue(observations.get("repair_locked_at_restart"),
                            "omarchy-audio-repair.lock MUST remain held across restart")
            self.assertTrue(observations.get("repair_locked_at_rollback"),
                            "omarchy-audio-repair.lock MUST remain held during post-restart back_to_floor()")
            self.assertEqual(observations.get("daemon_reloads"), 2,
                             "post-restart rollback must daemon-reload to clear /run/speakerguardd-v2/switched")
            self.assertFalse(is_locked(lock_path),
                             "omarchy-audio-repair.lock MUST be released after _cmd_run exits")

            # Also verify back_to_floor and _omarchy_undo_before_switch on SessionDeferred
            # WITHOUT mocking graph_deactivate: must clear runtime graph drop-ins/raw/UCM
            # and set state=result=off without ever invoking speakerguardd-provision
            # deactivate or systemctl --user stop/start of pipewire/wireplumber.
            gdir = os.path.join(td, "graph-no-restart")
            for sub, fname in (
                ("pipewire", "sgv2-j815.conf"),
                ("wireplumber", "60-sgv2-j815.conf"),
                ("wireplumber", "speaker-target.lua"),
                ("raw", "50-raw.conf"),
            ):
                os.makedirs(os.path.join(gdir, sub), exist_ok=True)
                with open(os.path.join(gdir, sub, fname), "w", encoding="utf-8") as f:
                    f.write("# drop-in\n")
            with open(os.path.join(gdir, "speakerguardd-owns-speakers"), "w", encoding="utf-8") as f:
                f.write("")
            with open(os.path.join(gdir, "state"), "w", encoding="utf-8") as f:
                f.write("result=pass\n")

            calls = []
            cmd_log = []
            st_obj = types.SimpleNamespace(interface=os.path.join(td, "iface"), save=lambda _s: None)
            with mock.patch.object(up, "PROVISION_CONF", pconf), \
                    mock.patch.object(up, "GRAPH_RUN_DIR", gdir), \
                    mock.patch.object(up, "tool", return_value="/usr/lib/speakerguardd-v2/speakerguardd-provision"), \
                    mock.patch.object(up, "run", side_effect=lambda argv, **kw: cmd_log.append(list(argv)) or subprocess.CompletedProcess(argv, 0, "deactivate", "")), \
                    mock.patch.object(up, "run_v2", side_effect=lambda argv, **kw: cmd_log.append(list(argv)) or subprocess.CompletedProcess(argv, 0, "", "")), \
                    mock.patch.object(up, "session_stop", side_effect=up.SessionDeferred("locked")), \
                    mock.patch.object(up, "session_start", side_effect=lambda: calls.append("session_start")), \
                    mock.patch.object(up, "systemctl", side_effect=lambda *args: calls.append(("systemctl",) + args)), \
                    mock.patch.object(up, "v2_unit", return_value="speakerguardd-v2.service"):
                up.back_to_floor(st_obj, {}, "dual", "1")
            self.assertEqual(calls, [("systemctl", "stop", "speakerguardd-v2.service")])
            self.assertEqual(cmd_log, [], "SessionDeferred rollback must NOT invoke speakerguardd-provision deactivate or systemctl --user")
            for rel in (
                "pipewire/sgv2-j815.conf",
                "wireplumber/60-sgv2-j815.conf",
                "wireplumber/speaker-target.lua",
                "raw/50-raw.conf",
                "speakerguardd-owns-speakers",
            ):
                self.assertFalse(os.path.exists(os.path.join(gdir, rel)), f"{rel} should be removed")
            with open(os.path.join(gdir, "state"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "result=off\n")
            self.assertEqual(os.stat(os.path.join(gdir, "state")).st_mode & 0o777, 0o644)

            # Same check for _omarchy_undo_before_switch (mid-flight SessionDeferred during switch)
            for sub, fname in (
                ("pipewire", "sgv2-j815.conf"),
                ("wireplumber", "60-sgv2-j815.conf"),
                ("raw", "50-raw.conf"),
            ):
                with open(os.path.join(gdir, sub, fname), "w", encoding="utf-8") as f:
                    f.write("# drop-in\n")
            with open(os.path.join(gdir, "speakerguardd-owns-speakers"), "w", encoding="utf-8") as f:
                f.write("")
            with open(os.path.join(gdir, "state"), "w", encoding="utf-8") as f:
                f.write("result=pass\n")
            cmd_log.clear()
            undo_a = types.SimpleNamespace(graph_dir=gdir)
            with mock.patch.object(up, "PROVISION_CONF", pconf), \
                    mock.patch.object(up, "tool", return_value="/usr/lib/speakerguardd-v2/speakerguardd-provision"), \
                    mock.patch.object(up, "run", side_effect=lambda argv, **kw: cmd_log.append(list(argv)) or subprocess.CompletedProcess(argv, 0, "deactivate", "")), \
                    mock.patch.object(up, "run_v2", side_effect=lambda argv, **kw: cmd_log.append(list(argv)) or subprocess.CompletedProcess(argv, 0, "", "")):
                up._omarchy_undo_before_switch(st_obj, {}, undo_a)
            self.assertEqual(cmd_log, [], "_omarchy_undo_before_switch must NOT invoke deactivate or restart PipeWire")
            self.assertFalse(os.path.exists(os.path.join(gdir, "pipewire", "sgv2-j815.conf")))
            self.assertFalse(os.path.exists(os.path.join(gdir, "raw", "50-raw.conf")))
            self.assertFalse(os.path.exists(os.path.join(gdir, "speakerguardd-owns-speakers")))
            with open(os.path.join(gdir, "state"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "result=off\n")

    def test_waiting_session_rechecks_pipewire_before_graph_activate_and_guards_handover(self):
        up = self.up
        with tempfile.TemporaryDirectory() as td:
            a = types.SimpleNamespace(scratch=td, at_boot=True, store=td, graph_dir=td,
                                      seat_pending=os.path.join(td, "seat-pending"))
            uid, gid = os.getuid(), os.getgid()
            events = []

            def fake_run(argv, **kw):
                if "--help" in argv:
                    return subprocess.CompletedProcess(argv, 0, "verify --before-start --switch-interface", "")
                if "verify" in argv:
                    js = argv[argv.index("--json") + 1]
                    with open(js, "w", encoding="utf-8") as f:
                        json.dump({"steps": [{"name": "graph", "result": "pass"}]}, f)
                return subprocess.CompletedProcess(argv, 0, "", "")

            # PipeWire started during selfcheck run (session_pipewire_waiting becomes False):
            # selfcheck MUST fall back to guarded session_stop -> graph_activate -> session_start.
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                    mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"), \
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)), \
                    mock.patch.object(up, "tool", return_value="/fake/tool"), \
                    mock.patch.object(up, "run", fake_run), \
                    mock.patch.object(up, "run_v2", fake_run), \
                    mock.patch.object(up, "session_pipewire_waiting", return_value=False), \
                    mock.patch.object(up, "session_stop", side_effect=lambda: events.append("session_stop")), \
                    mock.patch.object(up, "graph_activate", side_effect=lambda: events.append("graph_activate")), \
                    mock.patch.object(up, "session_start", side_effect=lambda: events.append("session_start")):
                with up.omarchy_audio_repair_guard(a):
                    up.selfcheck(a, mode="dual", need_session_uid=uid, sleep=lambda _s: None)
            self.assertEqual(events, ["session_stop", "graph_activate", "session_start"])

            # Direct graph_activate() (e.g. v2-only check_rc=0) and hand_over_if_seat_moved()
            # stop and restore Quickshell when PipeWire is not waiting.
            events.clear()
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                    mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"), \
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)), \
                    mock.patch.object(up, "_omarchy_user_systemd_env", return_value={"OMARCHY_PATH": td, "LC_ALL": "C.UTF-8"}), \
                    mock.patch.object(up, "_omarchy_stop_shell", side_effect=lambda *args: events.append("stop_shell") or "stopped"), \
                    mock.patch.object(up, "_omarchy_bring_back_shell", side_effect=lambda *args: events.append("start_shell")), \
                    mock.patch.object(up, "read_v2_uid", return_value=uid), \
                    mock.patch.object(up, "session_pipewire_waiting", return_value=False), \
                    mock.patch.object(up, "tool", return_value="/usr/lib/speakerguardd-v2/speakerguardd-provision"), \
                    mock.patch.object(up, "run_v2", side_effect=lambda argv, **kw: events.append(argv[1]) or subprocess.CompletedProcess(argv, 0, "", "")):
                with up.omarchy_audio_repair_guard(a):
                    up.graph_activate()
                    up.hand_over_if_seat_moved("speakerguardd-v2.service")
            self.assertEqual(events, ["stop_shell", "activate", "start_shell", "stop_shell", "seat", "start_shell"])

    def test_cmd_check_guards_check_hardware_and_rechecks_off_switch(self):
        up = self.up
        from aurora_speaker_upgrade import collect

        with tempfile.TemporaryDirectory() as td:
            out_json = os.path.join(td, "check.json")
            off = os.path.join(td, "no-off")
            a = types.SimpleNamespace(
                adt=None, store=os.path.join(td, "store"), scratch=os.path.join(td, "scratch"),
                json=out_json, ipsw=None, chosen=collect.CHOSEN_SPID, installer_dirs=[],
                off_switch=off, at_boot=False,
            )
            fake_bundle = {up.audio_tuning.MANIFEST: b'{"unit_id":"u1","aid":"AID43","macos_build":"26B123"}'}
            fake_prov = {"source": "ipsw", "macos_build": "26B123", "aid": "AID43"}

            def fake_run(argv, **kw):
                if "--help" in argv:
                    return subprocess.CompletedProcess(argv, 0, "--switch-interface verify", "")
                if "speakerguardd-provision" in argv[0]:
                    root = argv[argv.index("--root") + 1]
                    params = os.path.join(root, up.PARAMS.lstrip("/"))
                    os.makedirs(os.path.dirname(params), exist_ok=True)
                    with open(params, "wb") as f:
                        f.write(b"blob")
                return subprocess.CompletedProcess(argv, 0, "", "")

            # 1. Locked session -> cmd_check returns EXIT_RETRY (cannot-run) without calling check_hardware.
            patches = [
                mock.patch.object(collect, "Identity", lambda _=None: types.SimpleNamespace(
                    unit="u1", acoustic="43", board="j815", matches_dt=lambda: True)),
                mock.patch.object(up, "interface_mode", return_value=("dual", "1")),
                mock.patch.object(up, "acquire", return_value=(fake_bundle, fake_prov)),
                mock.patch.object(up, "tool", lambda n: f"/usr/lib/speakerguardd-v2/{n}"),
                mock.patch.object(up, "run", side_effect=fake_run),
                mock.patch.object(up, "interface_get", return_value=up.IF_UNLOCK),
                mock.patch.object(up, "omarchy_active_graphical_session", return_value=(1000, True)),
                mock.patch.object(up, "check_hardware", side_effect=AssertionError("must not run check_hardware while locked")),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                rc = up.cmd_check(a)
            self.assertEqual(rc, up.EXIT_RETRY)
            with open(out_json, encoding="utf-8") as f:
                data = json.loads(f.read())
            self.assertEqual(data["result"], "cannot-run")

            # 2. Off switch created during download -> cmd_check returns EXIT_REFUSED without calling check_hardware.
            def acquire_creates_off(*args, **kw):
                open(off, "w").close()
                return fake_bundle, fake_prov

            patches[2] = mock.patch.object(up, "acquire", side_effect=acquire_creates_off)
            patches[6] = mock.patch.object(up, "omarchy_active_graphical_session", return_value=None)
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                rc = up.cmd_check(a)
            self.assertEqual(rc, up.EXIT_REFUSED)
            with open(out_json, encoding="utf-8") as f:
                data = json.loads(f.read())
            self.assertEqual(data["result"], "refused")

    def test_suspend_relock_polls_while_requested_until_secure(self):
        up = self.up
        statuses = iter([
            '{"secure":false,"requested":false}',
            '{"secure":false,"requested":true}',
            '{"secure":true,"requested":false}',
        ])
        calls = []
        now = [0.0]

        def fake_probe(uid, gid, env, cmd, timeout=5):
            calls.append(list(cmd))
            if cmd[1:] == ["lock", "status"]:
                return subprocess.CompletedProcess(cmd, 0, next(statuses), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def fake_sleep(dt):
            now[0] += dt

        ok = up._omarchy_lock_screen(
            1000, 1000, {"LC_ALL": "C.UTF-8"},
            probe=fake_probe,
            find_helper=lambda name, env: f"/usr/share/omarchy/bin/{name}",
            monotonic=lambda: now[0],
            sleep=fake_sleep,
        )
        self.assertTrue(ok)
        # Should request lock once (when idle), NOT re-request while requested=true, and finish only on secure=true.
        lock_cmds = [c for c in calls if c[1:] == ["lock", "lock"]]
        status_cmds = [c for c in calls if c[1:] == ["lock", "status"]]
        self.assertEqual(len(lock_cmds), 1)
        self.assertEqual(len(status_cmds), 3)

    def test_lock_safe_session_guard_defers_when_locked_unknown_or_contended(self):
        up = self.up
        with tempfile.TemporaryDirectory() as td:
            a = types.SimpleNamespace(at_boot=True, store=td, graph_dir=td)
            # 0. No graphical session (early boot) -> switches now, never defers
            entered = False
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=None):
                with up.omarchy_audio_repair_guard(a):
                    entered = True
            self.assertTrue(entered)

            # 1. Locked Omarchy session (even with LockedHint=no) -> SessionDeferred with retry_delay
            entered = False
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(1000, False)), \
                    mock.patch.object(up, "session_pipewire_waiting", return_value=False), \
                    mock.patch.object(up, "omarchy_lock_state", return_value="locked"), \
                    mock.patch.object(up, "next_retry_delay", return_value=30), \
                    mock.patch.object(up, "mark_retry_pending"):
                with self.assertRaises(up.SessionDeferred) as ctx:
                    with up.omarchy_audio_repair_guard(a):
                        entered = True
            self.assertFalse(entered)
            self.assertEqual(ctx.exception.retry_delay, 30)

            # 2a. Early-login "unknown" clears during bounded 3x10s retry -> proceeds without deferring
            sleeps = []
            uid = os.getuid()
            gid = os.getgid()
            entered = False
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                    mock.patch.object(up, "session_pipewire_waiting", return_value=False), \
                    mock.patch.object(up, "omarchy_lock_state", side_effect=["unknown", "unknown", "unlocked"]), \
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)):
                with up.omarchy_audio_repair_guard(a, sleep=sleeps.append):
                    entered = True
            self.assertTrue(entered)
            self.assertEqual(sleeps, [10.0, 10.0])

            # 2b. Persistent "unknown" retries 3x10s then raises SessionDeferred WITHOUT retry_delay (next boot only)
            sleeps = []
            entered = False
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(1000, False)), \
                    mock.patch.object(up, "session_pipewire_waiting", return_value=False), \
                    mock.patch.object(up, "omarchy_lock_state", return_value="unknown"), \
                    mock.patch.object(up, "clear_retry_pending") as clear_mock:
                with self.assertRaises(up.SessionDeferred) as ctx:
                    with up.omarchy_audio_repair_guard(a, sleep=sleeps.append):
                        entered = True
            self.assertFalse(entered)
            self.assertEqual(sleeps, [10.0, 10.0, 10.0])
            self.assertIsNone(getattr(ctx.exception, "retry_delay", None))
            clear_mock.assert_called_once()

            # 3. Contended omarchy-audio-repair.lock -> SessionDeferred; never enters block
            lock_path = os.path.join(td, "omarchy-audio-repair.lock")
            holder = open(lock_path, "w")
            try:
                fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                uid = os.getuid()
                gid = os.getgid()
                entered = False
                with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                        mock.patch.object(up, "session_pipewire_waiting", return_value=False), \
                        mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"), \
                        mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)), \
                        mock.patch.object(up, "next_retry_delay", return_value=60), \
                        mock.patch.object(up, "mark_retry_pending"):
                    with self.assertRaises(up.SessionDeferred) as ctx:
                        with up.omarchy_audio_repair_guard(a):
                            entered = True
                self.assertFalse(entered)
                self.assertEqual(ctx.exception.retry_delay, 60)
            finally:
                fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
                holder.close()

            # 4. Unlocked + uncontended -> acquires lock while inside block, releases after
            uid = os.getuid()
            gid = os.getgid()
            with mock.patch.object(up, "omarchy_active_graphical_session", return_value=(uid, False)), \
                    mock.patch.object(up, "session_pipewire_waiting", return_value=False), \
                    mock.patch.object(up, "omarchy_lock_state", return_value="unlocked"), \
                    mock.patch.object(up, "_omarchy_seat_user_info", return_value=("user", gid, td, td)):
                with up.omarchy_audio_repair_guard(a):
                    probe = open(lock_path, "r+")
                    try:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        probe.close()
                probe = open(lock_path, "r+")
                try:
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
                finally:
                    probe.close()

    @unittest.skipUnless(GATE_JSON and os.path.isfile(GATE_JSON), "AURORA_GATE_JSON not set")
    def test_aid43_has_playback_proof_and_aid38_does_not(self):
        self.assertTrue(self.up.playback_proof(43, paths=(GATE_JSON,)),
                        "AID43 (J815) must have playback_proof after 01-omarchy-aid43-j815.patch")
        self.assertFalse(self.up.playback_proof(38, paths=(GATE_JSON,)),
                         "AID38 (J715) must not be added by 01-omarchy-aid43-j815.patch")


if __name__ == "__main__":
    unittest.main()
