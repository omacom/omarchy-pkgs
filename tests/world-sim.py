#!/usr/bin/env python3
"""TDD regression suite for full-world pre-publish simulation (helpers/world-sim.py).

Exercises real Arch .db/.files tarballs, real .pkg.tar.zst archives (.BUILDINFO,
PROFILE.json, compiled ELF binaries), and real libalpm upgrade/install transactions.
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

        pi = f"pkgname = {name}\npkgver = {version}\narch = {arch}\n".encode("utf-8")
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


def build_elf_needing_soname(work: Path, soname: str, symver: str | None = None) -> bytes:
    """Compile a real ELF binary on Arch requiring `soname` (and optional versioned symbol)."""
    d = work / f"elf_{soname.replace('.', '_')}_{symver or 'none'}"
    d.mkdir(parents=True, exist_ok=True)
    if symver:
        (d / "lib.c").write_text("int omarchy_test_sym(void) { return 42; }\n", encoding="utf-8")
        (d / "lib.map").write_text(f"{symver} {{ global: omarchy_test_sym; local: *; }};\n", encoding="utf-8")
        subprocess.run(
            [
                "gcc", "-shared", "-fPIC",
                f"-Wl,-soname,{soname}",
                f"-Wl,--version-script={d / 'lib.map'}",
                str(d / "lib.c"), "-o", str(d / soname),
            ],
            check=True,
        )
    else:
        (d / "lib.c").write_text("int omarchy_test_sym(void) { return 42; }\n", encoding="utf-8")
        subprocess.run(
            ["gcc", "-shared", "-fPIC", f"-Wl,-soname,{soname}", str(d / "lib.c"), "-o", str(d / soname)],
            check=True,
        )
    (d / "main.c").write_text("extern int omarchy_test_sym(void); int main(void) { return omarchy_test_sym(); }\n", encoding="utf-8")
    out = d / "testbin"
    subprocess.run(
        ["gcc", str(d / "main.c"), str(d / soname), "-Wl,--no-as-needed", "-o", str(out)],
        check=True,
    )
    return out.read_bytes()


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
        self.assertIn("dep-closure", gates, f"Gate A missed #22401: {res['failures']}")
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
        self.assertIn("dep-closure", gates)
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
        self.assertIn("dep-closure", gates)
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

    # --- Test 7: Zero-container ELF DT_NEEDED, DT_VERNEED, and Python ABI checks ---
    def test_07_elf_soname_verneed_and_python_abi(self) -> None:
        elf_bad_soname = build_elf_needing_soname(self.tmp, "libcrypto.so.4")
        elf_bad_glibc = build_elf_needing_soname(self.tmp, "libcrypto.so.3", symver="GLIBC_2.99")
        elf_bad_qt = build_elf_needing_soname(self.tmp, "libcrypto.so.3", symver="Qt_6.12_PRIVATE_API")
        elf_good = build_elf_needing_soname(self.tmp, "libcrypto.so.3")

        pkg_pool = self.tmp / "elf_pkgs"
        p_soname = make_pkg_archive(
            pkg_pool / "sign-tool-1.0-1-x86_64.pkg.tar.zst", "sign-tool", "1.0-1",
            extra_files={"usr/bin/sign-file": elf_bad_soname},
        )
        p_glibc = make_pkg_archive(
            pkg_pool / "new-glibc-tool-1.0-1-x86_64.pkg.tar.zst", "new-glibc-tool", "1.0-1",
            extra_files={"usr/bin/new-tool": elf_bad_glibc},
        )
        p_qt = make_pkg_archive(
            pkg_pool / "qt-app-1.0-1-x86_64.pkg.tar.zst", "qt-app", "1.0-1",
            extra_files={"usr/bin/qt-app": elf_bad_qt},
        )
        p_py = make_pkg_archive(
            pkg_pool / "py-mod-1.0-1-x86_64.pkg.tar.zst", "py-mod", "1.0-1",
            extra_files={"usr/lib/python3.15/site-packages/mod.py": b"x = 1\n"},
        )
        p_ok = make_pkg_archive(
            pkg_pool / "good-tool-1.0-1-x86_64.pkg.tar.zst", "good-tool", "1.0-1",
            extra_files={"usr/bin/good-tool": elf_good, "usr/lib/python3.14/site-packages/ok.py": b"x = 1\n"},
        )

        after = self.tmp / "a_elf"
        core = self._base_core() + [
            {"name": "python", "version": "3.14.10-1", "files": ["usr/bin/python3.14"]},
            {"name": "qt6-base", "version": "6.11.0-1", "files": ["usr/lib/libQt6Core.so.6"]},
        ]
        om = [
            {"name": "sign-tool", "version": "1.0-1", "depends": ["openssl"]},
            {"name": "new-glibc-tool", "version": "1.0-1", "depends": ["glibc", "openssl"]},
            {"name": "qt-app", "version": "1.0-1", "depends": ["qt6-base", "openssl"]},
            {"name": "py-mod", "version": "1.0-1", "depends": ["python"]},
            {"name": "good-tool", "version": "1.0-1", "depends": ["openssl", "python"]},
        ]
        make_repo_db(after / "omarchy.db", om)
        make_repo_db(after / "core.db", core)
        make_repo_db(after / "extra.db", [])
        make_repo_db(after / "multilib.db", [])
        make_files_db(after / "omarchy.files", om)
        make_files_db(after / "core.files", core)
        make_files_db(after / "extra.files", [])
        make_files_db(after / "multilib.files", [])

        rc, res, err = run_sim(
            "--arch", "x86_64",
            "--after-dir", str(after),
            "--pkgbuilds-dir", str(self.meta_dir),
            "--inspect-pkg", str(p_soname),
            "--inspect-pkg", str(p_glibc),
            "--inspect-pkg", str(p_qt),
            "--inspect-pkg", str(p_py),
            "--inspect-pkg", str(p_ok),
            "--audit",
        )
        self.assertEqual(rc, 1, f"Expected FAIL on ELF/Python ABI checks: {res}")
        elf_pkgs = {f["package"] for f in res["failures"] if f["gate"] == "elf-abi"}
        self.assertIn("sign-tool", elf_pkgs)
        self.assertIn("new-glibc-tool", elf_pkgs)
        self.assertIn("qt-app", elf_pkgs)
        self.assertIn("py-mod", elf_pkgs)
        self.assertNotIn("good-tool", elf_pkgs)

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

    # --- Test 9: Differential baseline ignores pre-existing untouched debt ---
    def test_09_differential_mode_ignores_untouched_baseline_debt(self) -> None:
        before = self.tmp / "b_diff"
        after = self.tmp / "a_diff"
        om_b = [
            {"name": "yaru-gtk-theme", "version": "27.04.0-2", "depends": ["gtk-engine-murrine"]},
            {"name": "good-app", "version": "1.0-1"},
        ]
        om_a = [
            {"name": "yaru-gtk-theme", "version": "27.04.0-2", "depends": ["gtk-engine-murrine"]},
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
            any(f["gate"] == "dep-closure" and "yaru-gtk-theme" in f["detail"] for f in res_audit["failures"]),
            f"Expected yaru-gtk-theme dep-closure failure in audit mode: {res_audit['failures']}",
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
            self.assertIn("dep-closure", {f["gate"] for f in res1["failures"]})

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
            self.assertIn("dep-closure", {f["gate"] for f in res["failures"]})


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


    def test_20_conflicting_canonical_profile_fails_audit(self) -> None:
        """Conflicting packages in a canonical profile (e.g. dual-kernel) fail fresh profile install in --audit mode."""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            make_repo_db(d / "core.db", self._base_core() + [{"name": "linux", "version": "6.19.1-1"}])
            make_repo_db(d / "extra.db", [])
            make_repo_db(d / "multilib.db", [])
            make_repo_db(d / "omarchy.db", [
                {"name": "linux-omarchy", "version": "6.19.1-1", "conflicts": ["linux"]},
            ])
            rc, res, err = run_sim("--arch", "x86_64", "--after-dir", str(d), "--pkgbuilds-dir", str(self.meta_dir), "--skip-files", "--audit")
            self.assertEqual(rc, 1, f"expected conflicting canonical profile to fail audit: rc={rc} err={err} res={res}")
            prof_fails = [f for f in res["failures"] if f["gate"] == "alpm-install" and f["package"] == "profile:dual-kernel-nvidia"]
            self.assertTrue(prof_fails, f"expected profile:dual-kernel-nvidia failure, got: {res['failures']}")

    def test_21_elf_abi_rejects_lib32_and_shadowed_arch_soname(self) -> None:
        """A 64-bit ELF needing libfoo.so.1 fails if only usr/lib32 or a shadowed Arch package provides it."""
        if not shutil.which("gcc"):
            self.skipTest("gcc not installed")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Build a tiny 64-bit ELF dynamically linked against libphantom.so.1
            src_lib = root / "libphantom.c"
            src_app = root / "app.c"
            src_lib.write_text("int phantom_fn(void) { return 42; }\n")
            src_app.write_text("int phantom_fn(void); int main(void) { return phantom_fn(); }\n")
            so_path = root / "libphantom.so.1"
            app_path = root / "app"
            subprocess.run(["gcc", "-shared", "-fPIC", "-Wl,-soname,libphantom.so.1", "-o", str(so_path), str(src_lib)], check=True)
            subprocess.run(["gcc", "-o", str(app_path), str(src_app), str(so_path), "-Wl,-rpath,$ORIGIN"], check=True)

            pkg_path = root / "app-1.0-1-x86_64.pkg.tar.zst"
            make_pkg_archive(pkg_path, "app", "1.0-1", extra_files={"usr/bin/app": app_path.read_bytes()})

            # Case 1: libphantom.so.1 exists only in usr/lib32/ -> must FAIL for 64-bit ELF
            d1 = root / "lib32_only"
            make_repo_db(d1 / "core.db", self._base_core())
            make_repo_db(d1 / "extra.db", [])
            make_repo_db(d1 / "multilib.db", [{"name": "lib32-phantom", "version": "1.0-1"}])
            make_repo_db(d1 / "omarchy.db", [{"name": "app", "version": "1.0-1", "depends": ["glibc"]}])
            make_files_db(d1 / "core.files", [{"name": "glibc", "version": "2.42-1", "files": ["usr/lib/libc.so.6"]}])
            make_files_db(d1 / "extra.files", [])
            make_files_db(d1 / "multilib.files", [{"name": "lib32-phantom", "version": "1.0-1", "files": ["usr/lib32/libphantom.so.1"]}])
            make_files_db(d1 / "omarchy.files", [{"name": "app", "version": "1.0-1", "files": ["usr/bin/app"]}])

            rc1, res1, err1 = run_sim("--arch", "x86_64", "--after-dir", str(d1), "--pkgbuilds-dir", str(self.meta_dir), "--inspect-pkg", str(pkg_path), "--audit")
            self.assertEqual(rc1, 1, f"expected 64-bit ELF to reject lib32-only soname: rc={rc1} err={err1} res={res1}")
            self.assertTrue(
                any(f["gate"] == "elf-abi" and f["kind"] == "missing-soname" and "libphantom.so.1" in f["detail"] for f in res1["failures"]),
                f"expected missing-soname for libphantom.so.1, got: {res1['failures']}",
            )

            # Case 2: libphantom.so.1 exists only in shadowed extra/phantom (omarchy/phantom lacks it) -> must FAIL
            d2 = root / "shadowed_only"
            make_repo_db(d2 / "core.db", self._base_core())
            make_repo_db(d2 / "extra.db", [{"name": "phantom", "version": "1.0-1"}])
            make_repo_db(d2 / "multilib.db", [])
            make_repo_db(d2 / "omarchy.db", [
                {"name": "phantom", "version": "2.0-1"},
                {"name": "app", "version": "1.0-1", "depends": ["glibc"]},
            ])
            make_files_db(d2 / "core.files", [{"name": "glibc", "version": "2.42-1", "files": ["usr/lib/libc.so.6"]}])
            make_files_db(d2 / "extra.files", [{"name": "phantom", "version": "1.0-1", "files": ["usr/lib/libphantom.so.1"]}])
            make_files_db(d2 / "multilib.files", [])
            make_files_db(d2 / "omarchy.files", [
                {"name": "phantom", "version": "2.0-1", "files": ["usr/lib/libphantom.so.2"]},
                {"name": "app", "version": "1.0-1", "files": ["usr/bin/app"]},
            ])

            rc2, res2, err2 = run_sim("--arch", "x86_64", "--after-dir", str(d2), "--pkgbuilds-dir", str(self.meta_dir), "--inspect-pkg", str(pkg_path), "--audit")
            self.assertEqual(rc2, 1, f"expected 64-bit ELF to reject shadowed Arch soname: rc={rc2} err={err2} res={res2}")
            self.assertTrue(
                any(f["gate"] == "elf-abi" and f["kind"] == "missing-soname" and "libphantom.so.1" in f["detail"] for f in res2["failures"]),
                f"expected missing-soname for libphantom.so.1, got: {res2['failures']}",
            )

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

if __name__ == "__main__":
    unittest.main(verbosity=2)
