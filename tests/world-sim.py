#!/usr/bin/env python3
"""TDD regression suite for full-world pre-publish simulation (helpers/world-sim.py).

Exercises real Arch .db/.files tarballs, real .pkg.tar.zst archives (.BUILDINFO,
PROFILE.json), and real libalpm upgrade/install transactions.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIM = ROOT / "bin" / "simulate-world"


def _zstd_compress(data: bytes) -> bytes:
    try:
        from compression import zstd
        return zstd.compress(data)
    except ImportError:
        proc = subprocess.run(["zstd", "-q", "-c"], input=data, capture_output=True, check=True)
        return proc.stdout


def make_repo_db(path: Path, packages: list[dict]) -> None:
    """Write a real pacman sync .db (zstd-compressed tar of <name>-<ver>/desc)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        for pkg in packages:
            name = pkg["name"]
            ver = pkg["version"]
            base = pkg.get("base", name)
            arch = pkg.get("arch", "x86_64")
            filename = pkg.get("filename", f"{name}-{ver}-{arch}.pkg.tar.zst")
            lines = [
                f"%FILENAME%\n{filename}\n",
                f"%NAME%\n{name}\n",
                f"%BASE%\n{base}\n",
                f"%VERSION%\n{ver}\n",
                f"%ARCH%\n{arch}\n",
                f"%CSIZE%\n{pkg.get('csize', 1024)}\n",
                f"%ISIZE%\n{pkg.get('isize', 4096)}\n",
            ]
            for key, field in (
                ("depends", "DEPENDS"),
                ("provides", "PROVIDES"),
                ("conflicts", "CONFLICTS"),
                ("replaces", "REPLACES"),
            ):
                vals = pkg.get(key)
                if vals:
                    lines.append(f"%{field}%\n" + "\n".join(vals) + "\n")
            desc = ("\n".join(lines) + "\n").encode("utf-8")
            ti = tarfile.TarInfo(name=f"{name}-{ver}/desc")
            ti.size = len(desc)
            tf.addfile(ti, io.BytesIO(desc))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_zstd_compress(buf.getvalue()))


def make_files_db(path: Path, packages: list[dict]) -> None:
    """Write a real pacman .files archive (desc + files entries)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        for pkg in packages:
            name = pkg["name"]
            ver = pkg["version"]
            base = pkg.get("base", name)
            arch = pkg.get("arch", "x86_64")
            desc = (
                f"%NAME%\n{name}\n\n%BASE%\n{base}\n\n%VERSION%\n{ver}\n\n%ARCH%\n{arch}\n\n"
            ).encode("utf-8")
            ti = tarfile.TarInfo(name=f"{name}-{ver}/desc")
            ti.size = len(desc)
            tf.addfile(ti, io.BytesIO(desc))

            files = pkg.get("files", [])
            fdata = ("%FILES%\n" + "\n".join(files) + "\n").encode("utf-8")
            ti2 = tarfile.TarInfo(name=f"{name}-{ver}/files")
            ti2.size = len(fdata)
            tf.addfile(ti2, io.BytesIO(fdata))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_zstd_compress(buf.getvalue()))


def make_pkg_archive(
    path: Path,
    name: str,
    version: str,
    *,
    arch: str = "x86_64",
    installed: dict[str, str] | None = None,
    extra_files: dict[str, bytes] | None = None,
    depends: list[str] | None = None,
    include_buildinfo: bool = True,
) -> Path:
    """Write a real .pkg.tar.zst containing .BUILDINFO, .PKGINFO, and payload files."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as tf:
        if include_buildinfo:
            bi_lines = [
                f"pkgname = {name}",
                f"pkgbase = {name}",
                f"pkgver = {version}",
                f"pkgarch = {arch}",
            ]
            for dep_name, dep_ver in sorted((installed or {}).items()):
                bi_lines.append(f"installed = {dep_name}-{dep_ver}-{arch}")
            bi = ("\n".join(bi_lines) + "\n").encode("utf-8")
            ti = tarfile.TarInfo(name=".BUILDINFO")
            ti.size = len(bi)
            tf.addfile(ti, io.BytesIO(bi))

        pi_lines = [f"pkgname = {name}", f"pkgbase = {name}", f"pkgver = {version}", "pkgdesc = test", "url = https://example.com", "builddate = 1", "packager = test", "size = 10", f"arch = {arch}", *(f"depend = {d}" for d in (depends or ()))]
        pi = ("\n".join(pi_lines) + "\n").encode("utf-8")
        ti_pi = tarfile.TarInfo(name=".PKGINFO")
        ti_pi.size = len(pi)
        tf.addfile(ti_pi, io.BytesIO(pi))

        for relpath, content in (extra_files or {}).items():
            ti_f = tarfile.TarInfo(name=relpath.lstrip("/"))
            ti_f.size = len(content)
            ti_f.mode = 0o755 if relpath.startswith("usr/bin/") or relpath.endswith(".so") else 0o644
            tf.addfile(ti_f, io.BytesIO(content))

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_zstd_compress(buf.getvalue()))
    return path


def make_metadata(pkgbuilds_dir: Path, pkgbase: str, meta: dict) -> None:
    p = pkgbuilds_dir / pkgbase / ".omarchy" / "package.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def run_sim(*args: str) -> tuple[int, dict, str]:
    cmd = [str(SIM), "--json", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    data = {}
    if proc.stdout.strip():
        data = json.loads(proc.stdout)
    return proc.returncode, data, proc.stderr


class WorldSimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="world-sim-test-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.meta_dir = self.tmp / "pkgbuilds"
        self.meta_dir.mkdir()

    def _base_core(self) -> list[dict]:
        return [
            {"name": "glibc", "version": "2.43-1", "files": ["usr/lib/libc.so.6", "usr/lib/ld-linux-x86-64.so.2"]},
            {"name": "openssl", "version": "3.6.5-1", "files": ["usr/lib/libcrypto.so.3", "usr/lib/libssl.so.3"]},
            {"name": "linux", "version": "7.3.6.arch1-2", "files": ["usr/lib/modules/7.3.6-arch1-2/vmlinuz"]},
            {"name": "linux-lts", "version": "6.18.1-1", "files": ["usr/lib/modules/6.18.1-1-lts/vmlinuz"]},
        ]

    # --- Test 1: Issue #22401 (NVIDIA shadow blocks Arch nvidia-open & nvidia-open-lts) ---
    def test_01_issue_22401_nvidia_shadow_blocks_arch_nvidia_open(self) -> None:
        for base in ("nvidia-utils", "lib32-nvidia-utils", "nvidia-open-dkms", "linux-omarchy"):
            make_metadata(self.meta_dir, base, {"source": "local", "lockstep": "nvidia"})

        before_dir = self.tmp / "before"
        after_bad = self.tmp / "after_bad"
        after_good = self.tmp / "after_good"

        core = self._base_core()
        extra_old = [
            {"name": "nvidia-utils", "version": "620.73.04-1"},
            {"name": "nvidia-open", "version": "620.73.04-3", "depends": ["linux", "nvidia-utils=620.73.04"]},
            {"name": "nvidia-open-lts", "version": "1:620.73.04-4", "depends": ["linux-lts", "nvidia-utils=620.73.04"]},
        ]
        extra_new = [
            {"name": "nvidia-utils", "version": "620.85.02-2"},
            {"name": "nvidia-open", "version": "620.85.02-2", "depends": ["linux", "nvidia-utils=620.85.02"]},
            {"name": "nvidia-open-lts", "version": "1:620.85.02-2", "depends": ["linux-lts", "nvidia-utils=620.85.02"]},
        ]
        om_old = [
            {"name": "linux-omarchy", "version": "1:7.3.6-11"},
            {"name": "linux-omarchy-nvidia-open", "base": "linux-omarchy", "version": "1:7.3.6-11", "depends": ["linux-omarchy=1:7.3.6-11", "nvidia-utils=620.73.04"]},
            {"name": "nvidia-utils", "version": "620.73.04-1"},
            {"name": "lib32-nvidia-utils", "version": "620.73.04-1", "depends": ["nvidia-utils=620.73.04"]},
            {"name": "nvidia-open-dkms", "version": "620.73.04-1", "depends": ["nvidia-utils=620.73.04"]},
        ]
        om_new = [
            {"name": "linux-omarchy", "version": "1:7.3.6-15"},
            {"name": "linux-omarchy-nvidia-open", "base": "linux-omarchy", "version": "1:7.3.6-15", "depends": ["linux-omarchy=1:7.3.6-15", "nvidia-utils=620.85.02"]},
            {"name": "nvidia-utils", "version": "620.85.02-2"},
            {"name": "lib32-nvidia-utils", "version": "620.85.02-2", "depends": ["nvidia-utils=620.85.02"]},
            {"name": "nvidia-open-dkms", "version": "620.85.02-2", "depends": ["nvidia-utils=620.85.02"]},
        ]

        for d, om, ex in ((before_dir, om_old, extra_old), (after_bad, om_new, extra_old), (after_good, om_new, extra_new)):
            make_repo_db(d / "omarchy.db", om)
            make_repo_db(d / "core.db", core)
            make_repo_db(d / "extra.db", ex)
            make_repo_db(d / "multilib.db", [])

        # BAD: promoting nvidia 620.85.02 onto 620.73.04 Arch snapshot MUST FAIL
        rc, res, err = run_sim(
            "--arch", "x86_64",
            "--before-dir", str(before_dir),
            "--after-dir", str(after_bad),
            "--pkgbuilds-dir", str(self.meta_dir),
        )
        self.assertEqual(rc, 1, f"Expected FAIL for #22401, got rc={rc} err={err} res={res}")
        gates = {f["gate"] for f in res["failures"]}
        self.assertIn("alpm-install", gates, f"libalpm shadowed-pair install missed #22401: {res['failures']}")
        self.assertIn("alpm-upgrade", gates, f"Gate B (real libalpm) missed #22401: {res['failures']}")
        self.assertIn("lockstep", gates, f"Gate D missed #22401: {res['failures']}")
        msgs = " ".join(f["detail"] for f in res["failures"])
        self.assertIn("nvidia-open", msgs)
        self.assertIn("nvidia-open-lts", msgs)
        self.assertIn("nvidia-utils=620.73.04", msgs)

        # GOOD: advancing Arch snapshot together with nvidia promotion MUST PASS
        rc2, res2, err2 = run_sim(
            "--arch", "x86_64",
            "--before-dir", str(before_dir),
            "--after-dir", str(after_good),
            "--pkgbuilds-dir", str(self.meta_dir),
        )
        self.assertEqual(rc2, 0, f"Expected PASS when snapshot matches, got rc={rc2} err={err2} res={res2}")

    # --- Test 2: Issue #5089 (aquamarine promotion breaks cua-hyprland-plugin & hyprland) ---
    def test_02_issue_5089_aquamarine_breaks_cua_and_hyprland(self) -> None:
        make_metadata(self.meta_dir, "cua-hyprland-plugin", {"source": "local", "rebuild_on": ["hyprland", "aquamarine"]})
        make_metadata(self.meta_dir, "hyprland", {"source": "local", "rebuild_on": ["aquamarine"]})

        pkg_pool = self.tmp / "pkgs"
        make_pkg_archive(pkg_pool / "aquamarine-0.16.0-1.3-x86_64.pkg.tar.zst", "aquamarine", "0.16.0-1.3")
        make_pkg_archive(pkg_pool / "aquamarine-0.16.0-1.4-x86_64.pkg.tar.zst", "aquamarine", "0.16.0-1.4")
        make_pkg_archive(
            pkg_pool / "hyprland-0.57.2-12-x86_64.pkg.tar.zst", "hyprland", "0.57.2-12",
            installed={"aquamarine": "0.16.0-1.3"},
        )
        make_pkg_archive(
            pkg_pool / "hyprland-0.57.2-13-x86_64.pkg.tar.zst", "hyprland", "0.57.2-13",
            installed={"aquamarine": "0.16.0-1.4"},
        )
        profile_old = json.dumps({
            "hyprland": {"package_version": "0.57.2-12"},
            "runtime": {"packages": {"aquamarine": "0.16.0-1.3"}},
        }).encode("utf-8")
        profile_new = json.dumps({
            "hyprland": {"package_version": "0.57.2-13"},
            "runtime": {"packages": {"aquamarine": "0.16.0-1.4"}},
        }).encode("utf-8")
        make_pkg_archive(
            pkg_pool / "cua-hyprland-plugin-0.47.8-15-x86_64.pkg.tar.zst", "cua-hyprland-plugin", "0.47.8-15",
            installed={"hyprland": "0.57.2-12", "aquamarine": "0.16.0-1.3"},
            extra_files={"usr/share/cua-hyprland-plugin/PROFILE.json": profile_old},
        )
        make_pkg_archive(
            pkg_pool / "cua-hyprland-plugin-0.47.8-16-x86_64.pkg.tar.zst", "cua-hyprland-plugin", "0.47.8-16",
            installed={"hyprland": "0.57.2-13", "aquamarine": "0.16.0-1.4"},
            extra_files={"usr/share/cua-hyprland-plugin/PROFILE.json": profile_new},
        )

        before_dir = self.tmp / "b5089"
        after_bad = self.tmp / "a5089_bad"
        after_good = self.tmp / "a5089_good"

        om_before = [
            {"name": "aquamarine", "version": "0.16.0-1.3"},
            {"name": "hyprland", "version": "0.57.2-12", "depends": ["aquamarine"]},
            {"name": "cua-hyprland-plugin", "version": "0.47.8-15", "depends": ["hyprland", "aquamarine"]},
        ]
        om_bad = [
            {"name": "aquamarine", "version": "0.16.0-1.4"},
            {"name": "hyprland", "version": "0.57.2-12", "depends": ["aquamarine"]},
            {"name": "cua-hyprland-plugin", "version": "0.47.8-15", "depends": ["hyprland", "aquamarine"]},
        ]
        om_good = [
            {"name": "aquamarine", "version": "0.16.0-1.4"},
            {"name": "hyprland", "version": "0.57.2-13", "depends": ["aquamarine"]},
            {"name": "cua-hyprland-plugin", "version": "0.47.8-16", "depends": ["hyprland", "aquamarine"]},
        ]
        for d, om in ((before_dir, om_before), (after_bad, om_bad), (after_good, om_good)):
            make_repo_db(d / "omarchy.db", om)
            make_repo_db(d / "core.db", self._base_core())
            make_repo_db(d / "extra.db", [])
            make_repo_db(d / "multilib.db", [])

        # BAD: promoting aquamarine alone MUST FAIL on both cua-hyprland-plugin AND hyprland
        rc, res, err = run_sim(
            "--arch", "x86_64",
            "--before-dir", str(before_dir),
            "--after-dir", str(after_bad),
            "--pkgbuilds-dir", str(self.meta_dir),
            "--pkg-dir", str(pkg_pool),
        )
        self.assertEqual(rc, 1, f"Expected FAIL for #5089, got rc={rc} err={err} res={res}")
        abi_fails = [f for f in res["failures"] if f["gate"] == "rebuild-abi"]
        pkgs_flagged = {f["package"] for f in abi_fails}
        self.assertIn("cua-hyprland-plugin", pkgs_flagged, f"Missed cua-hyprland-plugin: {abi_fails}")
        self.assertIn("hyprland", pkgs_flagged, f"Missed hyprland: {abi_fails}")

        # GOOD: promoting matched set MUST PASS
        rc2, res2, err2 = run_sim(
            "--arch", "x86_64",
            "--before-dir", str(before_dir),
            "--after-dir", str(after_good),
            "--pkgbuilds-dir", str(self.meta_dir),
            "--pkg-dir", str(pkg_pool),
        )
        self.assertEqual(rc2, 0, f"Expected PASS for matched set, got rc={rc2} err={err2} res={res2}")

    # --- Test 3: Issue #4946 (forward pin & partial lockstep inside omarchy) ---
    def test_03_issue_4946_forward_pin_and_partial_lockstep(self) -> None:
        for base in ("nvidia-utils", "lib32-nvidia-utils", "linux-omarchy"):
            make_metadata(self.meta_dir, base, {"source": "local", "lockstep": "nvidia"})

        after = self.tmp / "a4946"
        make_repo_db(after / "omarchy.db", [
            {"name": "linux-omarchy", "version": "1:7.3.6-13"},
            {"name": "linux-omarchy-nvidia-open", "base": "linux-omarchy", "version": "1:7.3.6-13",
             "depends": ["linux-omarchy=1:7.3.6-13", "nvidia-utils=620.85.02"]},
            {"name": "nvidia-utils", "version": "620.73.04-1"},
            {"name": "lib32-nvidia-utils", "version": "620.73.04-1", "depends": ["nvidia-utils=620.73.04"]},
        ])
        make_repo_db(after / "core.db", self._base_core())
        make_repo_db(after / "extra.db", [{"name": "nvidia-utils", "version": "620.85.02-1"}])
        make_repo_db(after / "multilib.db", [{"name": "lib32-nvidia-utils", "version": "620.85.02-1", "depends": ["nvidia-utils=620.85.02"]}])

        rc, res, err = run_sim("--arch", "x86_64", "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir), "--audit")
        self.assertEqual(rc, 1, f"Expected FAIL for #4946: {res}")
        gates = {f["gate"] for f in res["failures"]}
        self.assertIn("alpm-install", gates)
        self.assertIn("lockstep", gates)

    # --- Test 4: Universal auto-discovery of arbitrary shadowed Arch rdep (openai-codex-voice class) ---
    def test_04_shadowed_arch_rdep_auto_discovery(self) -> None:
        after = self.tmp / "a_codex"
        make_repo_db(after / "omarchy.db", [{"name": "openai-codex", "version": "0.174.0-1"}])
        make_repo_db(after / "core.db", self._base_core())
        make_repo_db(after / "extra.db", [
            {"name": "openai-codex", "version": "0.173.0-1"},
            {"name": "openai-codex-voice", "version": "0.173.0-1", "depends": ["openai-codex=0.173.0-1"]},
        ])
        make_repo_db(after / "multilib.db", [])

        rc, res, err = run_sim("--arch", "x86_64", "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir), "--audit")
        self.assertEqual(rc, 1, f"Expected FAIL for openai-codex-voice: {res}")
        gates = {f["gate"] for f in res["failures"]}
        self.assertIn("alpm-install", gates)
        self.assertIn("alpm-upgrade", gates)
        self.assertTrue(any("openai-codex-voice" in f["detail"] for f in res["failures"]))

    # --- Test 5: Forward dep broken against Arch snapshot (openvino-genai & aurora-audio class) ---
    def test_05_forward_dep_broken_against_arch_snapshot(self) -> None:
        after = self.tmp / "a_fwd"
        make_repo_db(after / "omarchy.db", [
            {"name": "openvino-genai", "version": "1:2026.4.1.0-2", "depends": ["openvino=2026.4.1"]},
            {"name": "aurora-audio", "version": "4.1.aurora3-2", "depends": ["speakersafetyd"]},
        ])
        make_repo_db(after / "core.db", self._base_core())
        make_repo_db(after / "extra.db", [{"name": "openvino", "version": "2026.5.0-1"}])
        make_repo_db(after / "multilib.db", [])

        rc, res, err = run_sim("--arch", "x86_64", "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir), "--audit")
        self.assertEqual(rc, 1, f"Expected FAIL: {res}")
        pkgs = {f["package"] for f in res["failures"]}
        self.assertIn("openvino-genai", pkgs)
        self.assertIn("aurora-audio", pkgs)
        self.assertIn("alpm-install", {f["gate"] for f in res["failures"]})

    # --- Test 6: Dropped provides & transitive conflict breaking pacman -Syu ---
    def test_06_dropped_provides_and_conflict_breaks_sysupgrade(self) -> None:
        before = self.tmp / "b_prov"
        after = self.tmp / "a_prov"
        make_repo_db(before / "omarchy.db", [{"name": "libfoo", "version": "1.0-1", "provides": ["libfoo.so=1-64"]}])
        make_repo_db(after / "omarchy.db", [{"name": "libfoo", "version": "2.0-1", "provides": ["libfoo.so=2-64"]}])
        for d in (before, after):
            make_repo_db(d / "core.db", self._base_core())
            make_repo_db(d / "extra.db", [{"name": "appbar", "version": "1.0-1", "depends": ["libfoo.so=1-64"]}])
            make_repo_db(d / "multilib.db", [])

        rc, res, err = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir))
        self.assertEqual(rc, 1, f"Expected FAIL for dropped provides: {res}")
        self.assertIn("alpm-upgrade", {f["gate"] for f in res["failures"]})
        self.assertTrue(any("libfoo.so=1-64" in f["detail"] for f in res["failures"]))

    # --- Test 8: Cross-repo file-path collisions ---
    def test_08_file_collision_across_repos(self) -> None:
        after_bad = self.tmp / "a_coll_bad"
        after_ok = self.tmp / "a_coll_ok"
        ex = [{"name": "upstream-pkg", "version": "1.0-1", "files": ["usr/share/foo/shared.conf"]}]
        om_bad = [{"name": "omarchy-pkg", "version": "1.0-1", "files": ["usr/share/foo/shared.conf"]}]
        om_ok = [{"name": "omarchy-pkg", "version": "1.0-1", "conflicts": ["upstream-pkg"], "files": ["usr/share/foo/shared.conf"]}]

        for d, om in ((after_bad, om_bad), (after_ok, om_ok)):
            make_repo_db(d / "omarchy.db", om)
            make_repo_db(d / "core.db", self._base_core())
            make_repo_db(d / "extra.db", ex)
            make_repo_db(d / "multilib.db", [])
            make_files_db(d / "omarchy.files", om)
            make_files_db(d / "core.files", self._base_core())
            make_files_db(d / "extra.files", ex)
            make_files_db(d / "multilib.files", [])

        rc, res, _ = run_sim("--arch", "x86_64", "--after-dir", str(after_bad), "--pkgbuilds-dir", str(self.meta_dir), "--audit")
        self.assertEqual(rc, 1, f"Expected FAIL on file collision: {res}")
        self.assertIn("file-collision", {f["gate"] for f in res["failures"]})

        rc2, res2, _ = run_sim("--arch", "x86_64", "--after-dir", str(after_ok), "--pkgbuilds-dir", str(self.meta_dir), "--audit")
        self.assertEqual(rc2, 0, f"Expected PASS when packages conflict: {res2}")

    def test_incomplete_migration_package_version(self) -> None:
        make_metadata(self.meta_dir, "omarchy", {"migration_packages": {"1788996284": ["editor>="]}})
        rc, report, err = run_sim("--arch", "x86_64", "--after-dir", str(self.tmp), "--pkgbuilds-dir", str(self.meta_dir))
        self.assertEqual(rc, 2, (report, err))
        self.assertIn("invalid migration_packages entry 1788996284", f"{report} {err}")

    def test_migration_package_in_candidate_channel(self) -> None:
        migration = "1788996284"
        make_metadata(self.meta_dir, "omarchy", {"migration_packages": {migration: ["editor>=2-1"]}})
        before = self.tmp / "old-release"
        for label, files, editor, expected in (
            ("old-release", [], None, 0),
            ("missing", [migration], None, 1),
            ("outdated", [migration], "1-2", 1),
            ("co-promoted", [migration], "2-1", 0),
        ):
            directory = self.tmp / label
            packages = [{"name": "omarchy", "version": "1-1" if not files else "2-1",
                         "files": [f"usr/share/omarchy/migrations/{m}.sh" for m in files]}]
            if editor:
                packages.append({"name": "editor", "version": editor})
            for repo, rows in (("omarchy", packages), ("core", self._base_core()), ("extra", []), ("multilib", [])):
                make_repo_db(directory / f"{repo}.db", rows)
                make_files_db(directory / f"{repo}.files", rows)
            args = ["--arch", "x86_64", "--after-dir", str(directory), "--pkgbuilds-dir", str(self.meta_dir)]
            if directory != before:
                args.extend(["--before-dir", str(before)])
            rc, report, err = run_sim(*args)
            self.assertEqual(rc, expected, (label, report, err))
            if expected:
                self.assertEqual([f["gate"] for f in report["failures"]], ["migration-package"])
                self.assertIn("editor>=2-1", report["failures"][0]["detail"])

    # --- Test 9: Differential baseline ignores pre-existing untouched debt ---
    def test_09_differential_mode_ignores_untouched_baseline_debt(self) -> None:
        before = self.tmp / "b_diff"
        after = self.tmp / "a_diff"
        om_b = [
            {"name": "yaru-gtk-theme", "version": "27.04.0-2", "depends": ["gtk-engine-murrine"]},
            {"name": "ghost", "base": "ghost", "version": "2.0-1"},
            {"name": "ghost-runtime", "base": "ghost", "version": "1.0-1"},
            {"name": "good-app", "version": "1.0-1"},
        ]
        om_a = [
            {"name": "yaru-gtk-theme", "version": "27.04.0-2", "depends": ["gtk-engine-murrine"]},
            {"name": "ghost", "base": "ghost", "version": "2.0-1"},
            {"name": "ghost-runtime", "base": "ghost", "version": "1.0-1"},
            {"name": "good-app", "version": "1.0-2"},
        ]
        for d, om in ((before, om_b), (after, om_a)):
            make_repo_db(d / "omarchy.db", om)
            make_repo_db(d / "core.db", self._base_core())
            make_repo_db(d / "extra.db", [])
            make_repo_db(d / "multilib.db", [])

        rc, res, err = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir))
        self.assertEqual(rc, 0, f"Expected PASS when only pre-existing debt exists: rc={rc} err={err} res={res}")
        self.assertGreaterEqual(len(res.get("preexisting", [])), 1)

        rc_audit, res_audit, _ = run_sim("--arch", "x86_64", "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir), "--audit")
        self.assertEqual(rc_audit, 1, f"Expected FAIL in --audit mode: {res_audit}")
        self.assertTrue(
            any(f["gate"] == "alpm-install" and "yaru-gtk-theme" in f["detail"] for f in res_audit["failures"]),
            f"Expected yaru-gtk-theme alpm-install failure in audit mode: {res_audit['failures']}",
        )

    # --- Test 10: Fail closed on missing DB or missing .BUILDINFO ---
    def test_10_fail_closed_on_missing_db_or_buildinfo(self) -> None:
        rc, _, err = run_sim("--arch", "x86_64", "--after-dir", str(self.tmp / "does-not-exist"), "--pkgbuilds-dir", str(self.meta_dir), "--audit")
        self.assertEqual(rc, 2)
        self.assertIn("missing repository database", err)

        rc_pb, _, err_pb = run_sim("--arch", "x86_64", "--after-dir", str(self.tmp / "does-not-exist"), "--pkgbuilds-dir", str(self.tmp / "no-such-pkgbuilds"), "--audit")
        self.assertEqual(rc_pb, 2)
        self.assertIn("missing --pkgbuilds-dir", err_pb)

        make_metadata(self.meta_dir, "needs-bi", {"source": "local", "rebuild_on": ["glibc"]})
        pool = self.tmp / "no_bi_pkgs"
        make_pkg_archive(pool / "needs-bi-1.0-1-x86_64.pkg.tar.zst", "needs-bi", "1.0-1", include_buildinfo=False)
        after = self.tmp / "a_nobi"
        make_repo_db(after / "omarchy.db", [{"name": "needs-bi", "version": "1.0-1"}])
        make_repo_db(after / "core.db", self._base_core())
        make_repo_db(after / "extra.db", [])
        make_repo_db(after / "multilib.db", [])

        rc2, res2, _ = run_sim(
            "--arch", "x86_64", "--after-dir", str(after),
            "--pkgbuilds-dir", str(self.meta_dir), "--pkg-dir", str(pool), "--audit",
        )
        self.assertEqual(rc2, 1, f"Expected fail-closed on missing .BUILDINFO: {res2}")
        self.assertIn("rebuild-abi", {f["gate"] for f in res2["failures"]})


    def test_11_dropped_soname_detected_in_differential_mode(self) -> None:
        """Dropping a top-level usr/lib/*.so.* without rebuilding its dependents fails; rebuilding them passes."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before, after, after_fixed = root / "before", root / "after", root / "after_fixed"
            for d in (before, after, after_fixed):
                make_repo_db(d / "core.db", [{"name": "glibc", "version": "2.42-1"}])
                make_repo_db(d / "extra.db", [])
                make_repo_db(d / "multilib.db", [])
                make_files_db(d / "core.files", [{"name": "glibc", "version": "2.42-1", "files": ["usr/lib/libc.so.6"]}])
                make_files_db(d / "extra.files", [])
                make_files_db(d / "multilib.files", [])

            make_repo_db(before / "omarchy.db", [
                {"name": "libfoo", "version": "1.0-1", "depends": ["glibc"]},
                {"name": "foo-app", "version": "1.0-1", "depends": ["glibc", "libfoo"]},
            ])
            make_files_db(before / "omarchy.files", [
                {"name": "libfoo", "version": "1.0-1", "files": ["usr/lib/libfoo.so.1"]},
                {"name": "foo-app", "version": "1.0-1", "files": ["usr/bin/foo-app"]},
            ])

            # Bad bump: libfoo bumps soname .so.1 -> .so.2 without rebuilding foo-app
            make_repo_db(after / "omarchy.db", [
                {"name": "libfoo", "version": "2.0-1", "depends": ["glibc"]},
                {"name": "foo-app", "version": "1.0-1", "depends": ["glibc", "libfoo"]},
            ])
            make_files_db(after / "omarchy.files", [
                {"name": "libfoo", "version": "2.0-1", "files": ["usr/lib/libfoo.so.2"]},
                {"name": "foo-app", "version": "1.0-1", "files": ["usr/bin/foo-app"]},
            ])

            rc, res, err = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir))
            self.assertEqual(rc, 1, f"expected dropped SONAME failure: rc={rc} err={err} res={res}")
            soname_fails = [f for f in res["failures"] if f["gate"] == "soname-drop"]
            self.assertTrue(soname_fails, f"expected soname-drop finding, got: {res['failures']}")
            self.assertIn("libfoo.so.1", soname_fails[0]["detail"])
            self.assertIn("foo-app", soname_fails[0]["detail"])

            # Coordinated bump: foo-app is rebuilt in the same batch -> PASS
            make_repo_db(after_fixed / "omarchy.db", [
                {"name": "libfoo", "version": "2.0-1", "depends": ["glibc"]},
                {"name": "foo-app", "version": "1.0-2", "depends": ["glibc", "libfoo"]},
            ])
            make_files_db(after_fixed / "omarchy.files", [
                {"name": "libfoo", "version": "2.0-1", "files": ["usr/lib/libfoo.so.2"]},
                {"name": "foo-app", "version": "1.0-2", "files": ["usr/bin/foo-app"]},
            ])
            rc2, res2, err2 = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after_fixed), "--pkgbuilds-dir", str(self.meta_dir))
            self.assertEqual(rc2, 0, f"expected PASS when dependent is rebuilt together: rc={rc2} err={err2} res={res2}")

    def test_12_split_package_version_mismatch(self) -> None:
        """Split packages sharing pkgbase must not drift to different versions in omarchy.db."""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            make_repo_db(d / "core.db", [{"name": "glibc", "version": "2.42-1"}])
            make_repo_db(d / "extra.db", [])
            make_repo_db(d / "multilib.db", [])
            make_repo_db(d / "omarchy.db", [
                {"name": "widget", "base": "widget", "version": "2.0-1", "depends": ["glibc", "widget-libs"]},
                {"name": "widget-libs", "base": "widget", "version": "1.9-1", "depends": ["glibc"]},
            ])
            rc, res, err = run_sim("--arch", "x86_64", "--after-dir", str(d), "--pkgbuilds-dir", str(self.meta_dir), "--skip-files")
            self.assertEqual(rc, 1, f"expected split-pkg mismatch failure: rc={rc} err={err} res={res}")
            self.assertIn("split-pkg", {f["gate"] for f in res["failures"]}, f"got: {res['failures']}")

    def test_13_forward_only_version_downgrade_blocked(self) -> None:
        """Differential mode rejects any omarchy package moving backwards under vercmp (including epoch drop)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before, after = root / "before", root / "after"
            for d in (before, after):
                make_repo_db(d / "core.db", [{"name": "glibc", "version": "2.42-1"}])
                make_repo_db(d / "extra.db", [])
                make_repo_db(d / "multilib.db", [])
            make_repo_db(before / "omarchy.db", [
                {"name": "alpha", "version": "2.0-1", "depends": ["glibc"]},
                {"name": "beta", "version": "1:1.0-1", "depends": ["glibc"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "alpha", "version": "1.9-1", "depends": ["glibc"]},
                {"name": "beta", "version": "2.0-1", "depends": ["glibc"]},
            ])
            rc, res, err = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir), "--skip-files")
            self.assertEqual(rc, 1, f"expected downgrade failure: rc={rc} err={err} res={res}")
            down = {f["package"] for f in res["failures"] if f["gate"] == "version-downgrade"}
            self.assertEqual(down, {"omarchy/alpha", "omarchy/beta"}, f"got: {res['failures']}")


    def test_14_soname_patch_bump_passes_and_lib32_cannot_mask_lib64(self) -> None:
        """Backing patch-version bumps with surviving SONAME prefix pass; lib32 cannot mask a dropped usr/lib SONAME."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before, after_patch, after_drop = root / "before", root / "after_patch", root / "after_drop"
            for d in (before, after_patch, after_drop):
                make_repo_db(d / "core.db", [{"name": "glibc", "version": "2.42-1"}])
                make_repo_db(d / "extra.db", [])
                make_repo_db(d / "multilib.db", [])
                make_files_db(d / "core.files", [{"name": "glibc", "version": "2.42-1", "files": ["usr/lib/libc.so.6"]}])
                make_files_db(d / "extra.files", [])
                make_files_db(d / "multilib.files", [])

            make_repo_db(before / "omarchy.db", [
                {"name": "libfoo", "version": "1.2.3-1", "depends": ["glibc"]},
                {"name": "lib32-libfoo", "version": "1.2.3-1", "depends": ["glibc"]},
                {"name": "foo-app", "version": "1.0-1", "depends": ["glibc", "libfoo"]},
            ])
            make_files_db(before / "omarchy.files", [
                {"name": "libfoo", "version": "1.2.3-1", "files": ["usr/lib/libfoo.so.1", "usr/lib/libfoo.so.1.2.3"]},
                {"name": "lib32-libfoo", "version": "1.2.3-1", "files": ["usr/lib32/libfoo.so.1"]},
                {"name": "foo-app", "version": "1.0-1", "files": ["usr/bin/foo-app"]},
            ])

            # Patch bump: libfoo.so.1.2.3 -> 1.2.4 while libfoo.so.1 stays -> PASS
            make_repo_db(after_patch / "omarchy.db", [
                {"name": "libfoo", "version": "1.2.4-1", "depends": ["glibc"]},
                {"name": "lib32-libfoo", "version": "1.2.3-1", "depends": ["glibc"]},
                {"name": "foo-app", "version": "1.0-1", "depends": ["glibc", "libfoo"]},
            ])
            make_files_db(after_patch / "omarchy.files", [
                {"name": "libfoo", "version": "1.2.4-1", "files": ["usr/lib/libfoo.so.1", "usr/lib/libfoo.so.1.2.4"]},
                {"name": "lib32-libfoo", "version": "1.2.3-1", "files": ["usr/lib32/libfoo.so.1"]},
                {"name": "foo-app", "version": "1.0-1", "files": ["usr/bin/foo-app"]},
            ])
            rc_ok, res_ok, err_ok = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after_patch), "--pkgbuilds-dir", str(self.meta_dir))
            self.assertEqual(rc_ok, 0, f"expected patch bump with surviving SONAME prefix to PASS: rc={rc_ok} err={err_ok} res={res_ok}")

            # Drop usr/lib/libfoo.so.1 while usr/lib32/libfoo.so.1 stays -> FAIL
            make_repo_db(after_drop / "omarchy.db", [
                {"name": "libfoo", "version": "2.0.0-1", "depends": ["glibc"]},
                {"name": "lib32-libfoo", "version": "1.2.3-1", "depends": ["glibc"]},
                {"name": "foo-app", "version": "1.0-1", "depends": ["glibc", "libfoo"]},
            ])
            make_files_db(after_drop / "omarchy.files", [
                {"name": "libfoo", "version": "2.0.0-1", "files": ["usr/lib/libfoo.so.2", "usr/lib/libfoo.so.2.0.0"]},
                {"name": "lib32-libfoo", "version": "1.2.3-1", "files": ["usr/lib32/libfoo.so.1"]},
                {"name": "foo-app", "version": "1.0-1", "files": ["usr/bin/foo-app"]},
            ])
            rc_bad, res_bad, err_bad = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after_drop), "--pkgbuilds-dir", str(self.meta_dir))
            self.assertEqual(rc_bad, 1, f"expected usr/lib drop not masked by lib32: rc={rc_bad} err={err_bad} res={res_bad}")
            self.assertIn("soname-drop", {f["gate"] for f in res_bad["failures"]})

    def test_15_corrupt_db_partial_files_and_wrong_arch_fail_closed(self) -> None:
        """Corrupt sync DB and partial *.files fail with rc=2; wrong-arch package fails Gate B."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            corrupt = root / "corrupt"
            corrupt.mkdir()
            (corrupt / "omarchy.db").write_bytes(b"not a valid tar archive at all")
            make_repo_db(corrupt / "core.db", self._base_core())
            make_repo_db(corrupt / "extra.db", [])
            make_repo_db(corrupt / "multilib.db", [])
            rc_c, _, err_c = run_sim("--arch", "x86_64", "--after-dir", str(corrupt), "--pkgbuilds-dir", str(self.meta_dir), "--skip-files", "--audit")
            self.assertEqual(rc_c, 2, f"expected rc=2 on corrupt DB, got rc={rc_c} err={err_c}")
            self.assertIn("omarchy.db", err_c)

            partial = root / "partial"
            make_repo_db(partial / "omarchy.db", [{"name": "good", "version": "1.0-1"}])
            make_repo_db(partial / "core.db", self._base_core())
            make_repo_db(partial / "extra.db", [])
            make_repo_db(partial / "multilib.db", [])
            make_files_db(partial / "omarchy.files", [{"name": "good", "version": "1.0-1", "files": ["usr/bin/good"]}])
            rc_p, _, err_p = run_sim("--arch", "x86_64", "--after-dir", str(partial), "--pkgbuilds-dir", str(self.meta_dir), "--audit")
            self.assertEqual(rc_p, 2, f"expected rc=2 on partial *.files, got rc={rc_p} err={err_p}")
            self.assertIn("partial *.files", err_p)

            wrong_arch = root / "wrong_arch"
            make_repo_db(wrong_arch / "omarchy.db", [{"name": "arm-only", "version": "1.0-1", "arch": "aarch64"}])
            make_repo_db(wrong_arch / "core.db", self._base_core())
            make_repo_db(wrong_arch / "extra.db", [])
            make_repo_db(wrong_arch / "multilib.db", [])
            rc_a, res_a, err_a = run_sim("--arch", "x86_64", "--after-dir", str(wrong_arch), "--pkgbuilds-dir", str(self.meta_dir), "--skip-files", "--audit")
            self.assertEqual(rc_a, 1, f"expected wrong-arch failure: rc={rc_a} err={err_a} res={res_a}")
            self.assertIn("alpm-install", {f["gate"] for f in res_a["failures"]})

    def test_16_rebuild_on_pkgbase_resolution(self) -> None:
        """rebuild_on entries naming a pkgbase (e.g. linux-omarchy-aarch64) resolve to its built package names."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            meta = root / "pkgbuilds"
            pool = root / "pool"
            after_bad, after_ok = root / "after_bad", root / "after_ok"
            make_metadata(meta, "arm-kmod", {"source": "local", "rebuild_on": ["linux-omarchy-aarch64"]})
            make_pkg_archive(
                pool / "arm-kmod-1.0-1-aarch64.pkg.tar.zst", "arm-kmod", "1.0-1",
                arch="aarch64",
                installed={"linux-omarchy-headers": "6.19.0-1"},
            )

            for d, kver in ((after_bad, "6.19.0-2"), (after_ok, "6.19.0-1")):
                make_repo_db(d / "omarchy.db", [
                    {"name": "linux-omarchy", "base": "linux-omarchy-aarch64", "version": kver, "arch": "aarch64"},
                    {"name": "linux-omarchy-headers", "base": "linux-omarchy-aarch64", "version": kver, "arch": "aarch64"},
                    {"name": "arm-kmod", "base": "arm-kmod", "version": "1.0-1", "arch": "aarch64", "depends": ["linux-omarchy"]},
                ])
                make_repo_db(d / "core.db", [{"name": "glibc", "version": "2.42-1", "arch": "aarch64"}])
                make_repo_db(d / "extra.db", [])
                make_repo_db(d / "alarm.db", [])

            rc1, res1, err1 = run_sim("--arch", "aarch64", "--after-dir", str(after_bad), "--pkgbuilds-dir", str(meta), "--pkg-dir", str(pool), "--skip-files", "--audit")
            self.assertEqual(rc1, 1, f"expected pkgbase rebuild_on mismatch to FAIL: rc={rc1} err={err1} res={res1}")
            self.assertIn("rebuild-abi", {f["gate"] for f in res1["failures"]})

            rc2, res2, err2 = run_sim("--arch", "aarch64", "--after-dir", str(after_ok), "--pkgbuilds-dir", str(meta), "--pkg-dir", str(pool), "--skip-files", "--audit")
            self.assertEqual(rc2, 0, f"expected matching pkgbase rebuild_on to PASS: rc={rc2} err={err2} res={res2}")

    def test_17_unversioned_provides_and_versioned_conflicts(self) -> None:
        """Unversioned provides cannot satisfy versioned deps; non-matching conflicts or replaces alone cannot exempt file collisions."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d1 = root / "unver_prov"
            make_repo_db(d1 / "core.db", self._base_core())
            make_repo_db(d1 / "extra.db", [])
            make_repo_db(d1 / "multilib.db", [])
            make_repo_db(d1 / "omarchy.db", [
                {"name": "foo-impl", "version": "5.0-1", "provides": ["foo"]},
                {"name": "needs-foo", "version": "1.0-1", "depends": ["foo>=2.0"]},
            ])
            rc1, res1, err1 = run_sim("--arch", "x86_64", "--after-dir", str(d1), "--pkgbuilds-dir", str(self.meta_dir), "--skip-files", "--audit")
            self.assertEqual(rc1, 1, f"expected unversioned provides to fail versioned dep: rc={rc1} err={err1} res={res1}")
            self.assertIn("alpm-install", {f["gate"] for f in res1["failures"]})

            # Non-matching versioned conflict + replaces-only must NOT hide a file collision
            d2 = root / "ver_conf"
            make_repo_db(d2 / "core.db", self._base_core())
            make_repo_db(d2 / "extra.db", [{"name": "bar", "version": "2.0-1"}])
            make_repo_db(d2 / "multilib.db", [])
            make_repo_db(d2 / "omarchy.db", [
                {"name": "om-bar", "version": "1.0-1", "conflicts": ["bar<1.0"], "replaces": ["bar"]},
            ])
            make_files_db(d2 / "core.files", [])
            make_files_db(d2 / "extra.files", [{"name": "bar", "version": "2.0-1", "files": ["usr/bin/bar"]}])
            make_files_db(d2 / "multilib.files", [])
            make_files_db(d2 / "omarchy.files", [{"name": "om-bar", "version": "1.0-1", "files": ["usr/bin/bar"]}])
            rc2, res2, err2 = run_sim("--arch", "x86_64", "--after-dir", str(d2), "--pkgbuilds-dir", str(self.meta_dir), "--audit")
            self.assertEqual(rc2, 1, f"expected file-collision when conflicts does not match version and only replaces is set: rc={rc2} err={err2} res={res2}")
            self.assertIn("file-collision", {f["gate"] for f in res2["failures"]})

    def test_18_retiring_sole_provider_breaks_arch_consumer(self) -> None:
        """Removing the sole [omarchy] provider of a virtual symbol flags broken Arch consumers in differential mode."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before, after = root / "before", root / "after"
            for d in (before, after):
                make_repo_db(d / "core.db", self._base_core())
                make_repo_db(d / "extra.db", [{"name": "arch-consumer", "version": "1.0-1", "depends": ["virtual-sym"]}])
                make_repo_db(d / "multilib.db", [])
            make_repo_db(before / "omarchy.db", [{"name": "om-provider", "version": "1.0-1", "provides": ["virtual-sym"]}])
            make_repo_db(after / "omarchy.db", [])
            rc, res, err = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir), "--skip-files")
            self.assertEqual(rc, 1, f"expected retiring sole provider to fail: rc={rc} err={err} res={res}")
            self.assertIn("alpm-install", {f["gate"] for f in res["failures"]})


    def test_19_alpm_conflicting_deps_ctypes_path(self) -> None:
        """A newly introduced conflict with an already-installed package exercises ALPM_ERR_CONFLICTING_DEPS."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before, after = root / "before", root / "after"
            for d in (before, after):
                make_repo_db(d / "core.db", self._base_core())
                make_repo_db(d / "multilib.db", [])
            # Before: extra/peer depends on omarchy/tool; both install cleanly together
            make_repo_db(before / "extra.db", [{"name": "peer", "version": "1.0-1", "depends": ["tool"]}])
            make_repo_db(before / "omarchy.db", [{"name": "tool", "version": "1.0-1"}])
            # After: omarchy/tool 2.0-1 introduces an unreplaced conflicts=(peer)
            make_repo_db(after / "extra.db", [{"name": "peer", "version": "1.0-1", "depends": ["tool"]}])
            make_repo_db(after / "omarchy.db", [{"name": "tool", "version": "2.0-1", "conflicts": ["peer"]}])

            rc, res, err = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir), "--skip-files")
            self.assertEqual(rc, 1, f"expected libalpm conflict failure: rc={rc} err={err} res={res}")
            upg = [f for f in res["failures"] if f["gate"] == "alpm-upgrade"]
            self.assertTrue(upg, f"expected alpm-upgrade conflict finding, got: {res['failures']}")
            self.assertTrue(any("conflicts with" in f["detail"] for f in upg), f"expected _AlpmConflict detail, got: {upg}")


    def test_22_missing_archive_source_fails_closed_for_rebuild_on(self) -> None:
        """--after-dir with rebuild_on packages fails with rc=2 if no archive source is given unless --skip-rebuild-abi is set."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            meta = root / "pkgbuilds"
            d = root / "after"
            make_metadata(meta, "abi-plugin", {"source": "local", "rebuild_on": ["glibc"]})
            make_repo_db(d / "core.db", self._base_core())
            make_repo_db(d / "extra.db", [])
            make_repo_db(d / "multilib.db", [])
            make_repo_db(d / "omarchy.db", [{"name": "abi-plugin", "version": "1.0-1", "depends": ["glibc"]}])

            rc1, _, err1 = run_sim("--arch", "x86_64", "--after-dir", str(d), "--pkgbuilds-dir", str(meta), "--skip-files", "--audit")
            self.assertEqual(rc1, 2, f"expected rc=2 when archive source is missing for rebuild_on pkgs: rc={rc1} err={err1}")
            self.assertIn("--skip-rebuild-abi", err1)

            rc2, res2, err2 = run_sim("--arch", "x86_64", "--after-dir", str(d), "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--audit")
            self.assertEqual(rc2, 0, f"expected PASS when --skip-rebuild-abi is explicitly set: rc={rc2} err={err2} res={res2}")


    def test_20_retiring_omarchy_dep_breaks_unchanged_omarchy_consumer(self) -> None:
        """Retiring omarchy/libfoo while leaving unchanged omarchy/app depending on it fails differential mode."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before, after = root / "before", root / "after"
            for d in (before, after):
                make_repo_db(d / "core.db", self._base_core())
                make_repo_db(d / "extra.db", [])
                make_repo_db(d / "multilib.db", [])
            make_repo_db(before / "omarchy.db", [
                {"name": "libfoo", "version": "1.0-1"},
                {"name": "app", "version": "1.0-1", "depends": ["libfoo"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "app", "version": "1.0-1", "depends": ["libfoo"]},
            ])
            rc, res, err = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir), "--skip-files")
            self.assertEqual(rc, 1, f"expected retiring omarchy dep to fail unchanged omarchy consumer: rc={rc} err={err} res={res}")
            self.assertTrue(any(f["gate"] == "alpm-install" and f["package"] == "app" for f in res["failures"]), f"got: {res['failures']}")

    def test_21_new_arch_consumer_of_unchanged_shadowed_pkg(self) -> None:
        """A newly added Arch package pinning a newer version of an unchanged shadowed [omarchy] pkg fails differential mode."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before, after = root / "before", root / "after"
            for d in (before, after):
                make_repo_db(d / "core.db", self._base_core())
                make_repo_db(d / "multilib.db", [])
                make_repo_db(d / "omarchy.db", [{"name": "tool", "version": "1.0-1"}])
            make_repo_db(before / "extra.db", [{"name": "tool", "version": "1.0-1"}])
            make_repo_db(after / "extra.db", [
                {"name": "tool", "version": "2.0-1"},
                {"name": "voice", "version": "2.0-1", "depends": ["tool=2.0-1"]},
            ])
            rc, res, err = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir), "--skip-files")
            self.assertEqual(rc, 1, f"expected new Arch consumer of unchanged shadowed pkg to fail: rc={rc} err={err} res={res}")
            self.assertTrue(any(f["gate"] == "alpm-install" and f["package"] == "extra/voice" for f in res["failures"]), f"got: {res['failures']}")


    def test_23_unchanged_consumer_with_preexisting_missing_dep_ignored(self) -> None:
        """Advancing foo 1->2 does not fail differential mode on an unchanged app whose unrelated dep was already missing."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before, after = root / "before", root / "after"
            for d in (before, after):
                make_repo_db(d / "core.db", self._base_core())
                make_repo_db(d / "extra.db", [])
                make_repo_db(d / "multilib.db", [])
            make_repo_db(before / "omarchy.db", [
                {"name": "foo", "version": "1.0-1"},
                {"name": "app", "version": "1.0-1", "depends": ["foo>=1.0", "ghost-missing"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "foo", "version": "2.0-1"},
                {"name": "app", "version": "1.0-1", "depends": ["foo>=1.0", "ghost-missing"]},
            ])
            rc, res, err = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(self.meta_dir), "--skip-files")
            self.assertEqual(rc, 0, f"expected safe foo bump to PASS despite pre-existing missing ghost-missing: rc={rc} err={err} res={res}")
            self.assertTrue(any(f["gate"] == "alpm-install" and f["package"] == "app" for f in res.get("preexisting", [])), f"expected preexisting app finding, got: {res}")


    def test_24_allow_pending_rebuilds_defers_only_declared_downstream(self) -> None:
        """--allow-pending-rebuilds defers only untouched rebuild_on consumers, never untracked apps or collisions."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            meta = root / "pkgbuilds"
            before, after = root / "before", root / "after"
            make_metadata(meta, "plugin", {"source": "local", "rebuild_on": ["comp"]})
            make_metadata(meta, "comp", {"source": "local"})
            make_metadata(meta, "untracked", {"source": "local"})
            for d in (before, after):
                make_repo_db(d / "core.db", self._base_core())
                make_repo_db(d / "extra.db", [])
                make_repo_db(d / "multilib.db", [])
            make_repo_db(before / "omarchy.db", [
                {"name": "comp", "version": "1.0-1"},
                {"name": "plugin", "version": "1.0-1", "depends": ["comp=1.0-1"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "comp", "version": "2.0-1"},
                {"name": "plugin", "version": "1.0-1", "depends": ["comp=1.0-1"]},
            ])
            rc0, res0, err0 = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi")
            self.assertEqual(rc0, 1, f"strict differential must fail: rc={rc0} err={err0} res={res0}")
            self.assertTrue(any("plugin" in f["package"] and "comp=1.0-1" in f["detail"] for f in res0["failures"]), f"expected plugin comp=1.0-1 failure: {res0['failures']}")

            rc1, res1, err1 = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--allow-pending-rebuilds")
            self.assertEqual(rc1, 0, f"expected PASS with --allow-pending-rebuilds: rc={rc1} err={err1} res={res1}")
            self.assertTrue(res1.get("pending_rebuilds"), f"expected pending_rebuilds populated: {res1}")

            make_repo_db(before / "omarchy.db", [
                {"name": "comp", "version": "1.0-1"},
                {"name": "plugin", "version": "1.0-1", "depends": ["comp=1.0-1"]},
                {"name": "untracked", "version": "1.0-1", "depends": ["comp=1.0-1"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "comp", "version": "2.0-1"},
                {"name": "plugin", "version": "1.0-1", "depends": ["comp=1.0-1"]},
                {"name": "untracked", "version": "1.0-1", "depends": ["comp=1.0-1"]},
            ])
            rc2, res2, err2 = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--allow-pending-rebuilds")
            self.assertEqual(rc2, 1, f"untracked consumer without rebuild_on must still fail: rc={rc2} err={err2} res={res2}")
            self.assertTrue(any("untracked" in f["package"] for f in res2["failures"]), f"expected untracked failure: {res2['failures']}")

            # An unrelated missing dep on the rebuild_on consumer itself MUST NOT be deferred.
            make_repo_db(before / "omarchy.db", [
                {"name": "comp", "version": "1.0-1"},
                {"name": "plugin", "version": "1.0-1", "depends": ["comp=1.0-1"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "comp", "version": "2.0-1"},
                {"name": "plugin", "version": "1.0-1", "depends": ["comp>=1.0", "unrelated-missing"]},
            ])
            rc_unrel, res_unrel, err_unrel = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--allow-pending-rebuilds")
            self.assertEqual(rc_unrel, 1, f"unrelated failure on rebuild_on consumer must not be deferred: rc={rc_unrel} err={err_unrel} res={res_unrel}")
            self.assertTrue(any("unrelated-missing" in f["detail"] for f in res_unrel["failures"]), f"expected unrelated-missing failure: {res_unrel['failures']}")

            # Multi-package PR: comp (in plugin rebuild_on) AND other (not in rebuild_on) both move -> breakage on other MUST NOT be deferred.
            make_metadata(meta, "other", {"source": "local"})
            make_repo_db(before / "omarchy.db", [
                {"name": "comp", "version": "1.0-1"},
                {"name": "other", "version": "1.0-1"},
                {"name": "plugin", "version": "1.0-1", "depends": ["comp=1.0-1", "other=1.0-1"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "comp", "version": "2.0-1"},
                {"name": "other", "version": "2.0-1"},
                {"name": "plugin", "version": "1.0-1", "depends": ["comp=1.0-1", "other=1.0-1"]},
            ])
            rc_multi, res_multi, err_multi = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--allow-pending-rebuilds")
            self.assertEqual(rc_multi, 1, f"non-trigger dep breakage in multi-pkg PR must not be deferred: rc={rc_multi} err={err_multi} res={res_multi}")
            self.assertTrue(any("other=1.0-1" in f["detail"] for f in res_multi["failures"]), f"expected other=1.0-1 failure: {res_multi['failures']}")

            # Multi-package PR SONAME drop: comp (in plugin rebuild_on) and other (NOT in rebuild_on) both change;
            # other dropping libother.so.1 used by plugin MUST NOT be deferred.
            for d in (before, after):
                make_files_db(d / "core.files", self._base_core())
                make_files_db(d / "extra.files", [])
                make_files_db(d / "multilib.files", [])
            make_repo_db(before / "omarchy.db", [
                {"name": "comp", "version": "1.0-1"},
                {"name": "other", "version": "1.0-1"},
                {"name": "plugin", "version": "1.0-1", "depends": ["comp", "other"]},
            ])
            make_files_db(before / "omarchy.files", [
                {"name": "comp", "version": "1.0-1", "files": ["usr/lib/libcomp.so.1"]},
                {"name": "other", "version": "1.0-1", "files": ["usr/lib/libother.so.1"]},
                {"name": "plugin", "version": "1.0-1", "files": ["usr/lib/plugin.so"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "comp", "version": "2.0-1"},
                {"name": "other", "version": "2.0-1"},
                {"name": "plugin", "version": "1.0-1", "depends": ["comp", "other"]},
            ])
            make_files_db(after / "omarchy.files", [
                {"name": "comp", "version": "2.0-1", "files": ["usr/lib/libcomp.so.2"]},
                {"name": "other", "version": "2.0-1", "files": ["usr/lib/libother.so.2"]},
                {"name": "plugin", "version": "1.0-1", "files": ["usr/lib/plugin.so"]},
            ])
            rc_so, res_so, err_so = run_sim("--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after), "--pkgbuilds-dir", str(meta), "--skip-rebuild-abi", "--allow-pending-rebuilds")
            self.assertEqual(rc_so, 1, f"non-trigger SONAME drop must not be deferred: rc={rc_so} err={err_so} res={res_so}")
            self.assertTrue(any(f["gate"] == "soname-drop" and "libother.so.1" in f["detail"] for f in res_so["failures"]), f"expected libother.so.1 soname-drop failure: {res_so['failures']}")
            self.assertTrue(any(f["gate"] == "soname-drop" and "libcomp.so.1" in f["detail"] for f in res_so["pending_rebuilds"]), f"expected libcomp.so.1 soname-drop deferred: {res_so['pending_rebuilds']}")

            rc3, _, err3 = run_sim("--arch", "x86_64", "--after-dir", str(after), "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--audit", "--allow-pending-rebuilds")
            self.assertEqual(rc3, 2, f"expected rc=2 when combining --audit and --allow-pending-rebuilds: rc={rc3} err={err3}")
            self.assertIn("--allow-pending-rebuilds cannot be combined with --audit", err3)

    def test_25_multi_pkg_base_url_fallback(self) -> None:
        """Repeatable --pkg-base-url falls back on HTTP 404 (e.g. destination -> source channel during promote)."""
        import http.server
        import threading

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            meta = root / "pkgbuilds"
            d = root / "after"
            to_dir, from_dir = root / "to", root / "from"
            to_dir.mkdir()
            from_dir.mkdir()
            make_metadata(meta, "abi-in-to", {"source": "local", "rebuild_on": ["glibc"]})
            make_metadata(meta, "abi-in-from", {"source": "local", "rebuild_on": ["glibc"]})
            make_repo_db(d / "core.db", self._base_core())
            make_repo_db(d / "extra.db", [])
            make_repo_db(d / "multilib.db", [])
            make_repo_db(d / "omarchy.db", [
                {"name": "abi-in-to", "version": "1.0-1", "depends": ["glibc"]},
                {"name": "abi-in-from", "version": "1.0-1", "depends": ["glibc"]},
            ])
            make_pkg_archive(to_dir / "abi-in-to-1.0-1-x86_64.pkg.tar.zst", "abi-in-to", "1.0-1", installed={"glibc": "2.43-1"})
            make_pkg_archive(from_dir / "abi-in-from-1.0-1-x86_64.pkg.tar.zst", "abi-in-from", "1.0-1", installed={"glibc": "2.43-1"})

            class QuietHandler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *a, **kw):
                    super().__init__(*a, directory=str(root), **kw)
                def log_message(self, *a):
                    pass

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                rc, res, err = run_sim(
                    "--arch", "x86_64", "--after-dir", str(d), "--pkgbuilds-dir", str(meta),
                    "--pkg-base-url", f"http://127.0.0.1:{port}/to",
                    "--pkg-base-url", f"http://127.0.0.1:{port}/from",
                    "--skip-files", "--audit",
                )
                self.assertEqual(rc, 0, f"expected 404 fallback to second --pkg-base-url to PASS: rc={rc} err={err} res={res}")
                self.assertEqual(res["universe"]["rebuild_abi_checked"], 2)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_26_add_pkg_and_omarchy_overlay_via_channel(self) -> None:
        """--channel with --add-pkg stages via repo-add (pruning stale -debug) and --before/after-omarchy skips CDN omarchy.db."""
        import http.server
        import importlib.machinery
        import importlib.util
        import threading
        from unittest import mock

        spec = importlib.util.spec_from_loader("world_sim_mod", importlib.machinery.SourceFileLoader("world_sim_mod", str(ROOT / "helpers" / "world-sim.py")))
        assert spec and spec.loader
        ws = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ws)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            srv_root = root / "srv"
            meta = root / "pkgbuilds"
            make_metadata(meta, "foo", {"source": "local", "rebuild_on": ["glibc"]})

            for repo_name, entries in (("core", self._base_core()), ("extra", []), ("multilib", [])):
                make_repo_db(srv_root / "arch" / f"{repo_name}.db", entries)
                make_files_db(srv_root / "arch" / f"{repo_name}.files", entries)
            om_before = srv_root / "omarchy"
            make_repo_db(om_before / "omarchy.db", [
                {"name": "foo", "base": "foo", "version": "1.0-1", "depends": ["glibc"]},
                {"name": "foo-debug", "base": "foo", "version": "1.0-1"},
            ])
            make_files_db(om_before / "omarchy.files", [
                {"name": "foo", "base": "foo", "version": "1.0-1", "files": ["usr/bin/foo"]},
                {"name": "foo-debug", "base": "foo", "version": "1.0-1", "files": ["usr/lib/debug/foo"]},
            ])
            make_pkg_archive(om_before / "foo-1.0-1-x86_64.pkg.tar.zst", "foo", "1.0-1", installed={"glibc": "2.43-1"}, depends=["glibc"])

            cand_ok = root / "foo-2.0-1-x86_64.pkg.tar.zst"
            make_pkg_archive(cand_ok, "foo", "2.0-1", installed={"glibc": "2.43-1"}, depends=["glibc"], extra_files={"usr/bin/foo": b"ok"})
            cand_bad = root / "foo-2.0-2-x86_64.pkg.tar.zst"
            make_pkg_archive(cand_bad, "foo", "2.0-2", installed={"glibc": "2.43-1"}, depends=["missing-dep"], extra_files={"usr/bin/foo": b"bad"})

            class QuietHandler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *a, **kw):
                    super().__init__(*a, directory=str(srv_root), **kw)
                def log_message(self, *a):
                    pass

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base_arch = f"http://127.0.0.1:{port}/arch/{{repo}}.{{ext}}"
                base_om = f"http://127.0.0.1:{port}/omarchy"
                with mock.patch.dict(ws.CHANNEL_ARCH_MIRRORS, {("x86_64", "edge"): base_arch}), \
                     mock.patch.object(ws, "OMARCHY_CHANNEL_URL", f"http://127.0.0.1:{port}/omarchy/omarchy.{{ext}}"):
                    rc_ok = ws.main(["--channel", "edge", "--arch", "x86_64", "--pkgbuilds-dir", str(meta), "--add-pkg", str(cand_ok), "--pkg-base-url", base_om])
                    self.assertEqual(rc_ok, 0, "expected valid --add-pkg to PASS")
                    buf = io.StringIO()
                    import contextlib
                    with contextlib.redirect_stdout(buf):
                        rc_bad = ws.main(["--channel", "edge", "--arch", "x86_64", "--pkgbuilds-dir", str(meta), "--add-pkg", str(cand_bad), "--pkg-base-url", base_om, "--json"])
                    self.assertEqual(rc_bad, 1, f"expected broken --add-pkg to FAIL: {buf.getvalue()}")
                    bad_rep = json.loads(buf.getvalue())
                    self.assertTrue(any(f["gate"] == "alpm-install" and "missing-dep" in f["detail"] for f in bad_rep["failures"]), f"expected missing-dep failure: {bad_rep['failures']}")

                    after_om = root / "after-om"
                    make_repo_db(after_om / "omarchy.db.tar.zst", [{"name": "foo", "base": "foo", "version": "2.0-1", "depends": ["glibc"]}])
                    make_files_db(after_om / "omarchy.files.tar.zst", [{"name": "foo", "base": "foo", "version": "2.0-1", "files": ["usr/bin/foo"]}])
                    with mock.patch.object(ws, "OMARCHY_CHANNEL_URL", "http://127.0.0.1:1/unreachable/omarchy.{ext}"):
                        rc_ov = ws.main([
                            "--channel", "edge", "--arch", "x86_64", "--pkgbuilds-dir", str(meta),
                            "--before-omarchy", str(om_before), "--after-omarchy", str(after_om),
                            "--pkg-dir", str(root), "--pkg-base-url", base_om,
                        ])
                        self.assertEqual(rc_ov, 0, "expected --before-omarchy/--after-omarchy to PASS without touching OMARCHY_CHANNEL_URL")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_27_ci_workflows_enforce_world_sim(self) -> None:
        """All four mutation workflows and the scheduled audit workflow enforce bin/simulate-world."""
        import yaml

        bp = yaml.safe_load((ROOT / ".github/workflows/build-pr.yml").read_text(encoding="utf-8"))
        self.assertIn("simulate", bp["jobs"], "build-pr.yml must define a simulate job")
        self.assertIn("simulate", bp["jobs"]["result"]["needs"], "build-pr.yml result must depend on simulate")
        sim_run = "\n".join(s.get("run", "") for s in bp["jobs"]["simulate"]["steps"])
        self.assertIn("simulate-world", sim_run)

        pub = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
        self.assertIn("bin/publish-artifact --remote R2:omarchy-pkgs --simulate-world", pub)
        self.assertIn("bin/promote-channel --remote R2:omarchy-pkgs --simulate-world --fast-ring", pub)

        pro = (ROOT / ".github/workflows/promote.yml").read_text(encoding="utf-8")
        self.assertIn("--dry-run --simulate-world", pro)
        self.assertNotIn("--allow-pending-rebuilds", pro)

        rc_wf = (ROOT / ".github/workflows/release-rc.yml").read_text(encoding="utf-8")
        self.assertEqual(rc_wf.count("bin/publish-artifact --remote R2:omarchy-pkgs --simulate-world"), 2)

        unp = (ROOT / ".github/workflows/unpublish.yml").read_text(encoding="utf-8")
        self.assertIn("bin/unpublish-packages --remote R2:omarchy-pkgs --simulate-world", unp)

        aud_path = ROOT / ".github/workflows/simulate-world.yml"
        self.assertTrue(aud_path.is_file(), "simulate-world.yml scheduled audit workflow must exist")
        aud = yaml.safe_load(aud_path.read_text(encoding="utf-8"))
        aud_on = aud.get("on", aud.get(True, {}))
        self.assertIn("schedule", aud_on)
        self.assertIn("workflow_dispatch", aud_on)
        aud_text = aud_path.read_text(encoding="utf-8")
        self.assertIn("--audit", aud_text)
        self.assertIn("BASECAMP_CHATBOT_URL", aud_text)

    def test_28_allow_pending_rebuilds_diamond_chain(self) -> None:
        """Diamond rebuild_on chain (A -> B -> C where C rebuild_on [A, B]): advancing B after A on edge must not deadlock on C's pre-existing A drift."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            meta = root / "pkgbuilds"
            pool = root / "pkgs"
            before, after = root / "before", root / "after"
            make_metadata(meta, "linux-omarchy-aarch64", {"source": "local"})
            make_metadata(meta, "linux-omarchy-dtbs", {"source": "local", "rebuild_on": ["linux-omarchy-aarch64"]})
            make_metadata(meta, "linux-omarchy-efi-signed", {"source": "local", "rebuild_on": ["linux-omarchy-aarch64", "linux-omarchy-dtbs"]})

            # linux-omarchy already advanced 7.3.6-52 -> 7.3.8-1 on edge; now PR advances linux-omarchy-dtbs 7.3-149 -> 7.3-150
            # while linux-omarchy-efi-signed 7.3-20 waits for dtbs 7.3-150 before sync-rebuilds bumps it.
            make_pkg_archive(
                pool / "linux-omarchy-dtbs-7.3-149-aarch64.pkg.tar.zst",
                "linux-omarchy-dtbs", "7.3-149", arch="aarch64",
                installed={"linux-omarchy": "7.3.6-52"},
            )
            make_pkg_archive(
                pool / "linux-omarchy-dtbs-7.3-150-aarch64.pkg.tar.zst",
                "linux-omarchy-dtbs", "7.3-150", arch="aarch64",
                installed={"linux-omarchy": "7.3.8-1"},
            )
            make_pkg_archive(
                pool / "linux-omarchy-efi-signed-7.3-20-aarch64.pkg.tar.zst",
                "linux-omarchy-efi-signed", "7.3-20", arch="aarch64",
                installed={"linux-omarchy": "7.3.6-52", "linux-omarchy-dtbs": "7.3-149"},
            )
            make_pkg_archive(
                pool / "linux-omarchy-efi-signed-7.3-21-aarch64.pkg.tar.zst",
                "linux-omarchy-efi-signed", "7.3-21", arch="aarch64",
                installed={"linux-omarchy": "7.3.6-52", "linux-omarchy-dtbs": "7.3-150"},
            )

            arm_core = [{"name": "glibc", "version": "2.43-1", "arch": "aarch64"}]
            for d in (before, after):
                make_repo_db(d / "core.db", arm_core)
                make_repo_db(d / "extra.db", [])
                make_repo_db(d / "alarm.db", [])

            make_repo_db(before / "omarchy.db", [
                {"name": "linux-omarchy", "base": "linux-omarchy-aarch64", "version": "7.3.8-1", "arch": "aarch64"},
                {"name": "linux-omarchy-dtbs", "base": "linux-omarchy-dtbs", "version": "7.3-149", "arch": "aarch64", "depends": ["linux-omarchy>=7.3.6-52"]},
                {"name": "linux-omarchy-efi-signed", "base": "linux-omarchy-efi-signed", "version": "7.3-20", "arch": "aarch64", "depends": ["linux-omarchy", "linux-omarchy-dtbs"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "linux-omarchy", "base": "linux-omarchy-aarch64", "version": "7.3.8-1", "arch": "aarch64"},
                {"name": "linux-omarchy-dtbs", "base": "linux-omarchy-dtbs", "version": "7.3-150", "arch": "aarch64", "depends": ["linux-omarchy>=7.3.8-1"]},
                {"name": "linux-omarchy-efi-signed", "base": "linux-omarchy-efi-signed", "version": "7.3-20", "arch": "aarch64", "depends": ["linux-omarchy", "linux-omarchy-dtbs"]},
            ])

            # Edge (--allow-pending-rebuilds): PASS with both efi-signed mismatches deferred.
            rc_edge, res_edge, err_edge = run_sim(
                "--arch", "aarch64", "--before-dir", str(before), "--after-dir", str(after),
                "--pkgbuilds-dir", str(meta), "--pkg-dir", str(pool),
                "--skip-files", "--allow-pending-rebuilds",
            )
            self.assertEqual(rc_edge, 0, f"diamond rebuild_on on edge must PASS: rc={rc_edge} err={err_edge} res={res_edge}")
            edge_deferred_keys = {f["key"] for f in res_edge.get("pending_rebuilds", [])}
            self.assertEqual(
                edge_deferred_keys,
                {
                    "rebuild-abi:linux-omarchy-efi-signed:linux-omarchy:7.3.6-52->7.3.8-1",
                    "rebuild-abi:linux-omarchy-efi-signed:linux-omarchy-dtbs:7.3-149->7.3-150",
                },
                f"expected both efi-signed triggers deferred: {res_edge}",
            )

            # Promotion (no --allow-pending-rebuilds): MUST FAIL.
            rc_strict, res_strict, err_strict = run_sim(
                "--arch", "aarch64", "--before-dir", str(before), "--after-dir", str(after),
                "--pkgbuilds-dir", str(meta), "--pkg-dir", str(pool),
                "--skip-files",
            )
            self.assertEqual(rc_strict, 1, f"strict differential must FAIL on un-rebuilt efi-signed: rc={rc_strict} err={err_strict} res={res_strict}")
            strict_keys = {f["key"] for f in res_strict.get("failures", [])}
            self.assertIn("rebuild-abi:linux-omarchy-efi-signed:linux-omarchy:7.3.6-52->7.3.8-1", strict_keys, f"expected linux-omarchy ABI failure: {res_strict['failures']}")
            self.assertIn("rebuild-abi:linux-omarchy-efi-signed:linux-omarchy-dtbs:7.3-149->7.3-150", strict_keys, f"expected linux-omarchy-dtbs ABI failure: {res_strict['failures']}")

            # If efi-signed itself changes without fixing linux-omarchy ABI, edge MUST STILL FAIL.
            after_rebuilt_bad = root / "after_rebuilt_bad"
            make_repo_db(after_rebuilt_bad / "core.db", arm_core)
            make_repo_db(after_rebuilt_bad / "extra.db", [])
            make_repo_db(after_rebuilt_bad / "alarm.db", [])
            make_repo_db(after_rebuilt_bad / "omarchy.db", [
                {"name": "linux-omarchy", "base": "linux-omarchy-aarch64", "version": "7.3.8-1", "arch": "aarch64"},
                {"name": "linux-omarchy-dtbs", "base": "linux-omarchy-dtbs", "version": "7.3-150", "arch": "aarch64", "depends": ["linux-omarchy>=7.3.8-1"]},
                {"name": "linux-omarchy-efi-signed", "base": "linux-omarchy-efi-signed", "version": "7.3-21", "arch": "aarch64", "depends": ["linux-omarchy", "linux-omarchy-dtbs"]},
            ])
            rc_bad, res_bad, err_bad = run_sim(
                "--arch", "aarch64", "--before-dir", str(before), "--after-dir", str(after_rebuilt_bad),
                "--pkgbuilds-dir", str(meta), "--pkg-dir", str(pool),
                "--skip-files", "--allow-pending-rebuilds",
            )
            self.assertEqual(rc_bad, 1, f"rebuilt efi-signed with stale linux-omarchy ABI must FAIL: rc={rc_bad} err={err_bad} res={res_bad}")
            bad_keys = {f["key"] for f in res_bad.get("failures", [])}
            self.assertEqual(
                bad_keys,
                {"rebuild-abi:linux-omarchy-efi-signed:linux-omarchy:7.3.6-52->7.3.8-1"},
                f"expected rebuilt efi-signed stale linux-omarchy ABI failure: {res_bad['failures']}",
            )

            # Diamond alpm-install case: C depends on exact A=1.0-1 and B=1.0-1; A already at 2.0-1 in before, PR moves B 1.0-1 -> 2.0-1.
            make_metadata(meta, "dep-a", {"source": "local"})
            make_metadata(meta, "dep-b", {"source": "local", "rebuild_on": ["dep-a"]})
            make_metadata(meta, "leaf-c", {"source": "local", "rebuild_on": ["dep-a", "dep-b"]})
            b_alpm, a_alpm, a_alpm_bad = root / "b_alpm", root / "a_alpm", root / "a_alpm_bad"
            for d in (b_alpm, a_alpm, a_alpm_bad):
                make_repo_db(d / "core.db", self._base_core())
                make_repo_db(d / "extra.db", [])
                make_repo_db(d / "multilib.db", [])
            make_repo_db(b_alpm / "omarchy.db", [
                {"name": "dep-a", "version": "2.0-1"},
                {"name": "dep-b", "version": "1.0-1", "depends": ["dep-a"]},
                {"name": "leaf-c", "version": "1.0-1", "depends": ["dep-a=1.0-1", "dep-b=1.0-1"]},
            ])
            make_repo_db(a_alpm / "omarchy.db", [
                {"name": "dep-a", "version": "2.0-1"},
                {"name": "dep-b", "version": "2.0-1", "depends": ["dep-a"]},
                {"name": "leaf-c", "version": "1.0-1", "depends": ["dep-a=1.0-1", "dep-b=1.0-1"]},
            ])
            rc_alpm, res_alpm, err_alpm = run_sim(
                "--arch", "x86_64", "--before-dir", str(b_alpm), "--after-dir", str(a_alpm),
                "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--allow-pending-rebuilds",
            )
            self.assertEqual(rc_alpm, 0, f"diamond alpm-install with declared triggers must PASS on edge: rc={rc_alpm} err={err_alpm} res={res_alpm}")
            self.assertTrue(
                any(f["gate"] == "alpm-install" and f["package"] == "leaf-c" for f in res_alpm.get("pending_rebuilds", [])),
                f"expected leaf-c alpm-install deferred: {res_alpm}",
            )

            # Adding an undeclared missing dep to leaf-c must NOT be deferred.
            make_repo_db(a_alpm_bad / "omarchy.db", [
                {"name": "dep-a", "version": "2.0-1"},
                {"name": "dep-b", "version": "2.0-1", "depends": ["dep-a"]},
                {"name": "leaf-c", "version": "1.0-1", "depends": ["dep-a=1.0-1", "dep-b=1.0-1", "undeclared-missing"]},
            ])
            rc_alpm_bad, res_alpm_bad, err_alpm_bad = run_sim(
                "--arch", "x86_64", "--before-dir", str(b_alpm), "--after-dir", str(a_alpm_bad),
                "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--allow-pending-rebuilds",
            )
            self.assertEqual(rc_alpm_bad, 1, f"undeclared missing dep on diamond leaf must FAIL: rc={rc_alpm_bad} err={err_alpm_bad} res={res_alpm_bad}")
            self.assertTrue(
                any(f["gate"] == "alpm-install" and f["package"] == "leaf-c" and "undeclared-missing" in f["detail"] for f in res_alpm_bad.get("failures", [])),
                f"expected leaf-c undeclared-missing failure: {res_alpm_bad['failures']}",
            )


    def test_rebuild_in_pr_never_deferred_on_edge(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ws-in-pr-") as td:
            root = Path(td)
            before, after, meta, pool = root / "before", root / "after", root / "pkgbuilds", root / "pool"
            for d in (before, after, meta, pool):
                d.mkdir()
            make_metadata(meta, "linux-omarchy-aarch64", {"source": "local"})
            make_metadata(meta, "linux-omarchy-dtbs", {"source": "local", "rebuild_on": ["linux-omarchy-aarch64"], "rebuild_in_pr": True})
            make_metadata(meta, "linux-omarchy-efi-signed", {"source": "local", "rebuild_on": ["linux-omarchy-aarch64", "linux-omarchy-dtbs"], "rebuild_in_pr": True})
            make_pkg_archive(pool / "linux-omarchy-dtbs-7.3-176-aarch64.pkg.tar.zst", "linux-omarchy-dtbs", "7.3-176", installed={"linux-omarchy": "7.3.8-18"})
            make_pkg_archive(pool / "linux-omarchy-efi-signed-7.3-24-aarch64.pkg.tar.zst", "linux-omarchy-efi-signed", "7.3-24",
                             installed={"linux-omarchy": "7.3.8-18", "linux-omarchy-dtbs": "7.3-176"})
            for d, kver in ((before, "7.3.8-18"), (after, "7.3.8-19")):
                for db in ("core.db", "extra.db", "alarm.db"):
                    make_repo_db(d / db, [])
                make_repo_db(d / "omarchy.db", [
                    {"name": "linux-omarchy", "base": "linux-omarchy-aarch64", "version": kver, "arch": "aarch64"},
                    {"name": "linux-omarchy-dtbs", "base": "linux-omarchy-dtbs", "version": "7.3-176", "arch": "aarch64", "depends": ["linux-omarchy>=7.3.8-18"]},
                    {"name": "linux-omarchy-efi-signed", "base": "linux-omarchy-efi-signed", "version": "7.3-24", "arch": "aarch64", "depends": ["linux-omarchy=7.3.8-18"]},
                ])
            rc, res, err = run_sim("--arch", "aarch64", "--before-dir", str(before), "--after-dir", str(after),
                                   "--pkgbuilds-dir", str(meta), "--pkg-dir", str(pool), "--skip-files", "--allow-pending-rebuilds")
            self.assertEqual(rc, 1, f"rebuild_in_pr skew must FAIL: rc={rc} err={err} res={res}")
            self.assertEqual(res.get("pending_rebuilds", []), [])
            fail_keys = {f["key"] for f in res.get("failures", [])}
            self.assertTrue(any(k.startswith("alpm-install:linux-omarchy-efi-signed:") for k in fail_keys), fail_keys)
            self.assertIn("rebuild-abi:linux-omarchy-efi-signed:linux-omarchy:7.3.8-18->7.3.8-19", fail_keys)
            self.assertIn("rebuild-abi:linux-omarchy-dtbs:linux-omarchy:7.3.8-18->7.3.8-19", fail_keys)


    def test_allow_pending_rebuilds_requires_trigger_in_after(self) -> None:
        """Unpublishing a shadowed trigger defers rebuild_on consumers, but removing the last provider fails closed."""
        with tempfile.TemporaryDirectory(prefix="ws-unpub-trig-") as td:
            root = Path(td)
            before, after, meta = root / "before", root / "after", root / "pkgbuilds"
            for d in (before, after, meta):
                d.mkdir()
            make_metadata(meta, "only-omarchy", {"source": "local"})
            make_metadata(meta, "consumer-only", {"source": "local", "rebuild_on": ["only-omarchy"]})
            make_metadata(meta, "shadow-lib", {"source": "local"})
            make_metadata(meta, "consumer-shadow", {"source": "local", "rebuild_on": ["shadow-lib"]})

            # Case 1: removing the last provider of only-omarchy must FAIL even with --allow-pending-rebuilds.
            for d in (before, after):
                make_repo_db(d / "core.db", self._base_core())
                make_repo_db(d / "extra.db", [])
                make_repo_db(d / "multilib.db", [])
            make_repo_db(before / "omarchy.db", [
                {"name": "only-omarchy", "version": "1.0-1"},
                {"name": "consumer-only", "version": "1.0-1", "depends": ["only-omarchy"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "consumer-only", "version": "1.0-1", "depends": ["only-omarchy"]},
            ])
            rc_gone, res_gone, err_gone = run_sim(
                "--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after),
                "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--allow-pending-rebuilds",
            )
            self.assertEqual(rc_gone, 1, f"removing last provider must FAIL: rc={rc_gone} err={err_gone} res={res_gone}")
            self.assertTrue(any("consumer-only" in f["package"] for f in res_gone["failures"]), res_gone["failures"])

            # Case 2: retiring a shadow that still exists in [core] defers its rebuild_on consumer on edge.
            for d in (before, after):
                make_repo_db(d / "core.db", self._base_core() + [{"name": "shadow-lib", "version": "2.0-1"}])
            make_repo_db(before / "omarchy.db", [
                {"name": "shadow-lib", "version": "1.0-1.1"},
                {"name": "consumer-shadow", "version": "1.0-1", "depends": ["shadow-lib=1.0-1.1"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "consumer-shadow", "version": "1.0-1", "depends": ["shadow-lib=1.0-1.1"]},
            ])
            rc_sh, res_sh, err_sh = run_sim(
                "--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after),
                "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--allow-pending-rebuilds",
            )
            self.assertEqual(rc_sh, 0, f"retiring shadow with core fallback must PASS: rc={rc_sh} err={err_sh} res={res_sh}")
            self.assertTrue(res_sh.get("pending_rebuilds"), res_sh)

            # Case 3: retiring a shadow that solely provided a virtual symbol must FAIL.
            for d in (before, after):
                make_repo_db(d / "core.db", self._base_core() + [{"name": "shadow-lib", "version": "2.0-1"}])
            make_repo_db(before / "omarchy.db", [
                {"name": "shadow-lib", "version": "1.0-1.1", "provides": ["legacy-api"]},
                {"name": "consumer-shadow", "version": "1.0-1", "depends": ["legacy-api"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "consumer-shadow", "version": "1.0-1", "depends": ["legacy-api"]},
            ])
            rc_prov, res_prov, err_prov = run_sim(
                "--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after),
                "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--allow-pending-rebuilds",
            )
            self.assertEqual(rc_prov, 1, f"retiring shadow that drops sole virtual provides must FAIL: rc={rc_prov} err={err_prov} res={res_prov}")
            self.assertTrue(any("consumer-shadow" in f["package"] for f in res_prov["failures"]), res_prov["failures"])

            # Case 4: retiring a shadow when core is still older (downgrade) must NOT defer consumer.
            for d in (before, after):
                make_repo_db(d / "core.db", self._base_core() + [{"name": "shadow-lib", "version": "1.0-1"}])
            make_repo_db(before / "omarchy.db", [
                {"name": "shadow-lib", "version": "1.0-1.1"},
                {"name": "consumer-shadow", "version": "1.0-1", "depends": ["shadow-lib=1.0-1.1"]},
            ])
            make_repo_db(after / "omarchy.db", [
                {"name": "consumer-shadow", "version": "1.0-1", "depends": ["shadow-lib=1.0-1.1"]},
            ])
            rc_down, res_down, err_down = run_sim(
                "--arch", "x86_64", "--before-dir", str(before), "--after-dir", str(after),
                "--pkgbuilds-dir", str(meta), "--skip-files", "--skip-rebuild-abi", "--allow-pending-rebuilds",
            )
            self.assertEqual(rc_down, 1, f"retiring shadow onto older core version must FAIL: rc={rc_down} err={err_down} res={res_down}")
            self.assertTrue(any("consumer-shadow" in f["package"] for f in res_down["failures"]), res_down["failures"])

if __name__ == "__main__":
    unittest.main(verbosity=2)
