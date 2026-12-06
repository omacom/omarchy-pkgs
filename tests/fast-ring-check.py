#!/usr/bin/env python3
"""Offline tests for helpers/fast-ring-check.py, bin/check-fast-ring, and bin/check-promotion."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load_fast_ring_check():
    spec = importlib.util.spec_from_file_location("fast_ring_check", ROOT / "helpers/fast-ring-check.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fast_ring_check"] = mod
    spec.loader.exec_module(mod)
    return mod


frc = load_fast_ring_check()


def make_db(
    db_path: Path, entries: dict[str, dict[str, str]], *, zstd: bool = False, dot_prefix: bool = False
) -> None:
    """Create a pacman .db archive (gzip or zstd) via bsdtar."""
    with tempfile.TemporaryDirectory(prefix="make-db-") as td:
        base = Path(td)
        for dirname, files in entries.items():
            d = base / dirname
            d.mkdir(parents=True, exist_ok=True)
            for fname, content in files.items():
                (d / fname).write_text(content, encoding="utf-8")
        comp = ["--zstd"] if zstd else ["-z"]
        if not entries:
            subprocess.run(["bsdtar", *comp, "-cf", str(db_path.resolve()), "-T", "/dev/null"], check=True)
        elif dot_prefix:
            subprocess.run(["bsdtar", *comp, "-cf", str(db_path.resolve()), "-C", str(base), "."], check=True)
        else:
            subprocess.run(["bsdtar", *comp, "-cf", str(db_path.resolve()), "-C", str(base), "--", *sorted(entries)], check=True)


def db_top_dirs(db_path: Path) -> list[str]:
    out = subprocess.check_output(["bsdtar", "-tf", str(db_path)], text=True)
    return sorted(line for line in out.splitlines() if line.endswith("/"))


class FastRingUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fast-ring-test-")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ldd_problems_elf_kind_and_rebuild_sonames(self):
        ldd_out = "\n".join([
            "\tlinux-vdso.so.1 (0x00007ffd)",
            "\tlibavcodec.so.62 => not found",
            "\tlibc.so.6 => /usr/lib/libc.so.6 (0x00007f)",
            "/usr/bin/app: /usr/lib/libc.so.6: version `GLIBC_2.43' not found (required by /usr/bin/app)",
            "undefined symbol: _ZN7QWidget4showEv, version Qt_6\t(/usr/bin/app)",
            "undefined symbol: nautilus_menu_item_new\t(/usr/lib/ext.so)",
        ])
        strict = frc.ldd_problems("strict", ldd_out)
        self.assertEqual(len(strict), 4)
        self.assertTrue(any("libavcodec.so.62 => not found" in l for l in strict))
        self.assertTrue(any("GLIBC_2.43" in l for l in strict))

        plugin = frc.ldd_problems("plugin", ldd_out)
        self.assertEqual(len(plugin), 3)
        self.assertFalse(any("nautilus_menu_item_new" in l for l in plugin))
        self.assertEqual(frc.ldd_problems("strict", "\tlibc.so.6 => /usr/lib/libc.so.6 (0x1)"), [])

        self.assertEqual(frc.elf_kind("/usr/bin/app", "  INTERP  0x318"), "strict")
        self.assertEqual(frc.elf_kind("/usr/lib/libexample.so.1", ""), "strict")
        self.assertEqual(frc.elf_kind("/usr/lib/nautilus/extensions-4/libext.so", ""), "plugin")
        self.assertEqual(
            frc.rebuild_sonames(["libQt6Core.so.6", "libpython3.14.so.1.0", "libQt5Gui.so.5", "libgtk-4.so.1", "libc.so.6"]),
            ["libQt6Core.so.6", "libpython3.14.so.1.0", "libQt5Gui.so.5"],
        )

    def test_is_elf_bundled_dir_and_channel_failures(self):
        good = self.root / "elf-good"
        good.write_bytes(b"\x7fELF")
        self.assertTrue(frc.is_elf(good))
        self.assertTrue(frc.is_elf("/usr/bin/bash"))
        for name, data in [
            ("nul-prefix", b"\x00\x7fELF"), ("nul-mid", b"\x7f\x00ELF"),
            ("nl-prefix", b"\n\x7fELF"), ("space-prefix", b" \x7fELF"),
            ("short", b"\x7fEL"), ("empty", b""), ("text", b"plain text\n"),
        ]:
            p = self.root / name
            p.write_bytes(data)
            self.assertFalse(frc.is_elf(p), name)
        self.assertFalse(frc.is_elf(self.root / "does-not-exist"))
        if os.geteuid() != 0:
            unreadable = self.root / "unreadable"
            unreadable.write_bytes(b"\x7fELF")
            unreadable.chmod(0)
            try:
                self.assertFalse(frc.is_elf(unreadable))
            finally:
                unreadable.chmod(0o600)

        self.assertEqual(frc.bundled_dir("/opt/a/bin/app", ["/opt/b/lib", "/opt/a/lib"]), "/opt/a/lib")
        self.assertEqual(frc.bundled_dir("/opt/app/bin/tool", ["/opt/app/bin/assets/legacy/lib", "/opt/app/bin"]), "/opt/app/bin")

        edge, stable = self.root / "edge", self.root / "stable"
        edge.write_text("link\t/usr/lib/app/libtrace.so\tliblttng-ust.so.0 => not found\n", encoding="utf-8")
        stable.write_text(
            "link\t/usr/lib/app/libtrace.so\tliblttng-ust.so.0 => not found\n"
            "link\t/usr/bin/app\tlibavcodec.so.62 => not found\n"
            "rule\t/usr/bin/qtapp\tlinks libQt6Core.so.6, which needs rebuilds the fast ring cannot give it\n",
            encoding="utf-8",
        )
        diff = frc.channel_failures(edge, stable)
        self.assertFalse(any("liblttng" in l for l in diff))
        self.assertTrue(any("libavcodec.so.62" in l for l in diff))
        self.assertTrue(any("libQt6Core" in l for l in diff))

        clean_edge = self.root / "clean-edge"
        clean_edge.write_text("", encoding="utf-8")
        self.assertEqual(len(frc.channel_failures(clean_edge, stable)), 3)
        self.assertEqual(len(frc.channel_failures(stable, stable)), 1)
        self.assertTrue(frc.channel_failures(stable, stable)[0].startswith("rule\t"))
        cli_out = subprocess.check_output([str(ROOT / "helpers/fast-ring-check.py"), "diff", str(edge), str(stable)], text=True)
        self.assertEqual(cli_out.splitlines(), diff)

    def test_inspect_files_python_rules_musl_qt_bundled_and_interp(self):
        self.assertEqual(frc.inspect_files([]), [])
        self.assertEqual(frc.inspect_files(["/usr/bin/bash"]), [])

        py_rule = frc.inspect_files(["/usr/lib/python3.14/site-packages/x.py"])
        self.assertEqual(len(py_rule), 1)
        self.assertTrue(py_rule[0].startswith("rule\t/usr/lib/python3.14/site-packages/x.py\t"))

        promo_missing = frc.inspect_files(["/usr/lib/python3.99/site-packages/x.py", "/usr/lib/python3.99/site-packages/y.py"], promotion=True)
        self.assertEqual(len(promo_missing), 1)
        self.assertTrue(promo_missing[0].startswith("link\t/usr/lib/python3.99\t") and "no Python 3.99" in promo_missing[0])

        py_bin = next((p for p in sorted(Path("/usr/bin").glob("python3.[0-9]*")) if re.fullmatch(r"python(3\.[0-9]+)", p.name) and os.access(p, os.X_OK)), None)
        if py_bin is not None:
            ver = py_bin.name.removeprefix("python")
            self.assertEqual(frc.inspect_files([f"/usr/lib/python{ver}/site-packages/x.py"], promotion=True), [])

        orig_run = subprocess.run
        def fake_musl_ldd(cmd, *a, **kw):
            if cmd and cmd[0] == "ldd":
                return subprocess.CompletedProcess(cmd, 1, "\tnot a dynamic executable\n", "")
            return orig_run(cmd, *a, **kw)
        with mock.patch.object(subprocess, "run", side_effect=fake_musl_ldd):
            self.assertEqual(frc.inspect_files(["/usr/bin/bash"]), [])

        # Interpreter path containing ']' must match greedily to the final ']'
        def fake_bracket_interp(cmd, *a, **kw):
            if cmd[:2] == ["readelf", "-l"]:
                return subprocess.CompletedProcess(cmd, 0, "  INTERP\n      [Requesting program interpreter: /lib64/ld-linux-x86-64.so.2]missing]\n", "")
            return orig_run(cmd, *a, **kw)
        with mock.patch.object(subprocess, "run", side_effect=fake_bracket_interp):
            interp_res = frc.inspect_files(["/usr/bin/bash"])
        self.assertEqual(interp_res, ["link\t/usr/bin/bash\tinterpreter /lib64/ld-linux-x86-64.so.2]missing not found"])

        # Synthetic ELF linked against libQt6Core.so.999 with -rpath,$ORIGIN
        qt_lib, qt_test = self.root / "libQt6Core.so.999", self.root / "libqt-test.so"
        subprocess.run(["gcc", "-shared", "-Wl,-soname,libQt6Core.so.999", "-x", "c", os.devnull, "-o", str(qt_lib)], check=True)
        subprocess.run(["gcc", "-shared", "-Wl,--no-as-needed", "-Wl,-rpath,$ORIGIN", str(qt_lib), "-o", str(qt_test)], check=True)
        self.assertEqual(frc.inspect_files([str(qt_test)], compiled=False), [])
        compiled_res = frc.inspect_files([str(qt_test)], compiled=True)
        self.assertEqual(len(compiled_res), 1)
        self.assertTrue(compiled_res[0].startswith("rule\t") and "libQt6Core" in compiled_res[0])

        # Bundled LD_LIBRARY_PATH retry: binary without -rpath fails alone, passes alongside bundled .so
        bundle_dir = self.root / "bundle"
        bundle_dir.mkdir()
        bundled_lib = bundle_dir / "libbundled.so.1"
        no_rpath = self.root / "libno-rpath.so"
        subprocess.run(["gcc", "-shared", "-Wl,-soname,libbundled.so.1", "-x", "c", os.devnull, "-o", str(bundled_lib)], check=True)
        subprocess.run(["gcc", "-shared", "-Wl,--no-as-needed", str(bundled_lib), "-o", str(no_rpath)], check=True)
        self.assertEqual(len(frc.inspect_files([str(no_rpath)])), 1)
        self.assertEqual(frc.inspect_files([str(no_rpath), str(bundled_lib)]), [])

        qt_lib.unlink()
        missing_res = frc.inspect_files([str(qt_test)], compiled=False)
        self.assertEqual(len(missing_res), 1)
        self.assertTrue(missing_res[0].startswith("link\t") and "libQt6Core.so.999" in missing_res[0])

    def test_split_db_zstd_dot_prefix_relative_and_corrupt_refusals(self):
        # Live omarchy.db files are zstd-compressed; test zstd + ./ prefix + relative output path
        chan, from_db, promoted = self.root / "chan.db", self.root / "from.db", self.root / "promoted.db"
        make_db(chan, {"keep-1-1": {"desc": "%NAME%\nkeep\n"}, "moved-1-1": {"desc": "%NAME%\nmoved\n"}}, zstd=True, dot_prefix=True)
        make_db(from_db, {"moved-1-2": {"desc": "%NAME%\nmoved\n"}, "new-1-1": {"desc": "%NAME%\nnew\n"}, "other-1-9": {"desc": "%NAME%\nother\n"}}, zstd=True, dot_prefix=True)

        old_cwd = os.getcwd()
        os.chdir(self.root)
        try:
            frc.split_db(Path("chan.db"), Path("from.db"), Path("promoted.db"), ["moved", "new"])
        finally:
            os.chdir(old_cwd)
        self.assertEqual(db_top_dirs(promoted), ["moved-1-2/", "new-1-1/"])
        self.assertEqual(db_top_dirs(chan), ["keep-1-1/"])
        self.assertEqual(promoted.stat().st_mode & 0o777, 0o644)
        self.assertFalse(any(l.startswith("./") for l in subprocess.check_output(["bsdtar", "-tf", str(promoted)], text=True).splitlines()))

        before = chan.read_bytes()
        with self.assertRaisesRegex(frc.CheckError, "not in the source database"):
            frc.split_db(chan, from_db, self.root / "missing.db", ["missing"])
        self.assertEqual(chan.read_bytes(), before)

        not_tar = self.root / "not-tar.db"
        not_tar.write_text("not a tarball\n", encoding="utf-8")
        with self.assertRaisesRegex(frc.CheckError, "cannot read database"):
            frc.split_db(not_tar, from_db, self.root / "not-tar-out.db", ["moved"])

        only, from2 = self.root / "only.db", self.root / "from2.db"
        make_db(only, {"keep-1-1": {"desc": "%NAME%\nkeep\n"}})
        make_db(from2, {"keep-1-2": {"desc": "%NAME%\nkeep\n"}})
        frc.split_db(only, from2, self.root / "promoted2.db", ["keep"])
        self.assertEqual(db_top_dirs(only), [])

        empty = self.root / "empty.db"
        make_db(empty, {})
        frc.split_db(empty, from2, self.root / "promoted3.db", ["keep"])
        self.assertEqual(db_top_dirs(self.root / "promoted3.db"), ["keep-1-2/"])
        self.assertEqual(db_top_dirs(empty), [])

        for label, entries in [
            ("missing-desc", {"broken-1-1": {}}),
            ("missing-name", {"broken-1-1": {"desc": "%VERSION%\n1-1\n"}}),
            ("empty-name", {"broken-1-1": {"desc": "%NAME%\n\n"}}),
        ]:
            bad = self.root / f"{label}.db"
            make_db(bad, entries)
            orig = bad.read_bytes()
            with self.assertRaisesRegex(frc.CheckError, "missing %NAME%"):
                frc.split_db(bad, from_db, self.root / f"{label}-out.db", ["moved"])
            self.assertEqual(bad.read_bytes(), orig)

        bad_from = self.root / "bad-from.db"
        make_db(bad_from, {"moved-1-2": {"desc": "%NAME%\nmoved\n"}, "broken-1-1": {}})
        with self.assertRaisesRegex(frc.CheckError, "missing %NAME%"):
            frc.split_db(chan, bad_from, self.root / "bad-from-out.db", ["moved"])
        self.assertEqual(chan.read_bytes(), before)

    def test_prepare_and_pacman_conf_rewriting(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(frc.main(["prepare", "bogus", "x86_64"]), 2)
        self.assertIn("unknown channel bogus for x86_64", err.getvalue())

        # Whitespace-only line inside [omarchy] must not leak stale Server into preceding [extra]
        prep_conf, prep_mirror = self.root / "prep.conf", self.root / "prep.mirrorlist"
        prep_conf.write_text("[extra]\nServer = extra-mirror\n[omarchy]\n   \nServer = stale-omarchy\n\n[core]\n", encoding="utf-8")
        calls: list[list[str]] = []
        def fake_prep_ok(cmd, *a, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "edge-only\n" if cmd[:2] == ["pacman", "-Qmq"] else "", "")
        with mock.patch.dict(os.environ, {"OMARCHY_PKGS_BASE": "", "PACMAN_CONF": str(prep_conf), "PACMAN_MIRRORLIST": str(prep_mirror)}), \
             mock.patch.object(subprocess, "run", side_effect=fake_prep_ok):
            frc.prepare("rc", "x86_64")
        self.assertEqual(calls, [
            ["pacman", "-Syy", "--noconfirm"],
            ["pacman", "-Qmq"],
            ["pacman", "-Rdd", "--noconfirm", "edge-only"],
            ["pacman", "-Suu", "--noconfirm"],
        ])
        conf_text = prep_conf.read_text()
        self.assertNotIn("stale-omarchy", conf_text)
        self.assertIn("Server = https://pkgs.omarchy.org/rc/x86_64", conf_text)

        calls.clear()
        with mock.patch.dict(os.environ, {"PACMAN_CONF": str(prep_conf), "PACMAN_MIRRORLIST": str(prep_mirror)}), \
             mock.patch.object(subprocess, "run", side_effect=lambda cmd, *a, **kw: (calls.append(cmd), (_ for _ in ()).throw(subprocess.CalledProcessError(1, cmd)))):
            with self.assertRaises(subprocess.CalledProcessError):
                frc.prepare("rc", "x86_64")
        self.assertEqual(calls, [["pacman", "-Syy", "--noconfirm"]])

    def test_prepare_view_and_warm_cache(self):
        chan_db, from_db = self.root / "v-chan.db", self.root / "v-from.db"
        make_db(chan_db, {"keep-1-1": {"desc": "%NAME%\nkeep\n"}, "moved-1-1": {"desc": "%NAME%\nmoved\n"}}, zstd=True)
        make_db(from_db, {"moved-1-2": {"desc": "%NAME%\nmoved\n"}, "new-1-1": {"desc": "%NAME%\nnew\n"}}, zstd=True)
        view_dir = self.root / "view"
        sync_dir = view_dir / "sync"
        sync_dir.mkdir(parents=True)
        view_conf = view_dir / "pacman.conf"

        def run_view(dest_code: str, src_code: str, *, dest_rc: int = 0, via_main: bool = False):
            view_conf.write_text("[options]\n[core]\n", encoding="utf-8")
            for f in sync_dir.iterdir():
                f.unlink()
            prep_calls: list[tuple[str, str, bool]] = []
            def fake_prepare(ch, arch, *, no_omarchy=False):
                prep_calls.append((ch, arch, no_omarchy))
                if not no_omarchy:
                    frc._rewrite_pacman_conf(view_conf, insert_before="[core]", block="[omarchy]\nServer = stub\n\n")
            orig_run = subprocess.run
            def fake_curl(cmd, *a, **kw):
                if not cmd or cmd[0] != "curl":
                    return orig_run(cmd, *a, **kw)
                out_file = Path(cmd[cmd.index("-o") + 1])
                if "/rc/x86_64/omarchy.db" in cmd[-1]:
                    if dest_code == "200":
                        shutil.copyfile(chan_db, out_file)
                    return subprocess.CompletedProcess(cmd, dest_rc, dest_code, "")
                if "/edge/x86_64/omarchy.db" in cmd[-1]:
                    if src_code == "200":
                        shutil.copyfile(from_db, out_file)
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    return subprocess.CompletedProcess(cmd, 22, "", "")
                raise AssertionError(f"unexpected cmd: {cmd}")
            with mock.patch.dict(os.environ, {"PACMAN_CONF": str(view_conf), "PACMAN_SYNC": str(sync_dir), "PKG_CACHE_DIR": str(view_dir / "cache")}), \
                 mock.patch.object(frc, "prepare", side_effect=fake_prepare), \
                 mock.patch.object(subprocess, "run", side_effect=fake_curl):
                if via_main:
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        return frc.main(["prepare-view", "rc", "edge", "x86_64", "moved", "new"]), err.getvalue()
                frc.prepare_view("rc", "edge", "x86_64", ["moved", "new"])
            return prep_calls

        self.assertEqual(run_view("404", "200"), [("rc", "x86_64", True)])
        self.assertFalse((sync_dir / "omarchy.db").exists())
        self.assertEqual(db_top_dirs(sync_dir / "promoted.db"), ["moved-1-2/", "new-1-1/"])
        self.assertEqual([l.strip() for l in view_conf.read_text().splitlines() if l.strip() in ("[promoted]", "[omarchy]", "[core]")], ["[promoted]", "[core]"])
        self.assertIn("ParallelDownloads = 8", view_conf.read_text())

        for dest_code, dest_rc, src_code in [("503", 0, "200"), ("200", 18, "200"), ("404", 18, "200")]:
            with self.assertRaisesRegex(frc.CheckError, "cannot fetch"):
                run_view(dest_code, src_code, dest_rc=dest_rc)
        # Source 404 exits 1 via CLI (matching Bash)
        rc, stderr_out = run_view("200", "404", via_main=True)
        self.assertEqual(rc, 1)
        self.assertIn("cannot fetch", stderr_out)

        self.assertEqual(run_view("200", "200"), [("rc", "x86_64", False)])
        self.assertEqual(db_top_dirs(sync_dir / "omarchy.db"), ["keep-1-1/"])
        self.assertEqual([l.strip() for l in view_conf.read_text().splitlines() if l.strip() in ("[promoted]", "[omarchy]", "[core]")], ["[promoted]", "[omarchy]", "[core]"])

        # warm_cache dedup, empty resolution, and per-package fallback
        warm_cmds: list[list[str]] = []
        def fake_warm(cmd, *a, **kw):
            if "--print" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "promoted/alpha\ncore/dep\ncore/dep\n", "")
            warm_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(subprocess, "run", side_effect=fake_warm):
            frc.warm_cache(str(self.root / "warm"), ["alpha", "beta"])
        self.assertEqual(warm_cmds, [["pacman", "-Sddw", "--noconfirm", "--ask", "4", "--cachedir", str(self.root / "warm"), "core/dep", "promoted/alpha"]])

        warm_cmds.clear()
        with mock.patch.object(subprocess, "run", side_effect=lambda cmd, *a, **kw: subprocess.CompletedProcess(cmd, 1, "", "") if "--print" in cmd else warm_cmds.append(cmd)):
            frc.warm_cache(str(self.root / "warm"), ["alpha"])
        self.assertEqual(warm_cmds, [])

        warm_cmds.clear()
        def fake_warm_conflict(cmd, *a, **kw):
            if "--print" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "promoted/alpha\npromoted/beta\n", "")
            warm_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 1 if cmd[1] == "-Sddw" else 0, "", "")
        with mock.patch.object(subprocess, "run", side_effect=fake_warm_conflict):
            frc.warm_cache(str(self.root / "warm"), ["alpha", "beta"])
        self.assertEqual([c[1] for c in warm_cmds], ["-Sddw", "-Sw", "-Sw"])
        self.assertEqual([warm_cmds[1][-1], warm_cmds[2][-1]], ["promoted/alpha", "promoted/beta"])

    def test_check_resolvable_deps_and_check_plan(self):
        pkg_dir = self.root / "pkg"
        pkg_dir.mkdir()
        (pkg_dir / ".PKGINFO").write_text("pkgname = yaru-gtk-theme\npkgver = 1-1\ndepend = gtk-engine-murrine\ndepend = gtk3>=3.24\ndepend = yaru-icon-theme\ndepend = glib2\n")
        subprocess.run(["bsdtar", "-cf", str(self.root / "a.pkg.tar"), "-C", str(pkg_dir), ".PKGINFO"], check=True)
        (pkg_dir / ".PKGINFO").write_text("pkgname = yaru-icon-theme\npkgver = 1-1\nprovides = yaru-icons=1\ndepend = hicolor-icon-theme\n")
        subprocess.run(["bsdtar", "-cf", str(self.root / "b.pkg.tar"), "-C", str(pkg_dir), ".PKGINFO"], check=True)

        installed_deps: list[str] = []
        orig_run = subprocess.run
        def fake_dep_pacman(cmd, *a, **kw):
            if cmd and cmd[0] == "pacman":
                installed_deps.extend(x for x in cmd[1:] if not x.startswith("-") and x != "4")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return orig_run(cmd, *a, **kw)
        with mock.patch.object(subprocess, "run", side_effect=fake_dep_pacman):
            self.assertTrue(frc.install_resolvable_dependencies(
                'Enter a number (default=1): warning: cannot resolve "gtk-engine-murrine", a dependency of "yaru-gtk-theme"',
                [str(self.root / "a.pkg.tar"), str(self.root / "b.pkg.tar")],
            ))
        self.assertEqual(sorted(installed_deps), ["glib2", "gtk3>=3.24", "hicolor-icon-theme"])

        res_file = self.root / "check.res"
        def run_check(*, q_out: str, ql_rc: int = 0, dep_rc: int = 0):
            def _handler(cmd, *a, **kw):
                if not cmd or cmd[0] != "pacman":
                    return orig_run(cmd, *a, **kw)
                if cmd[1] == "-U":
                    return subprocess.CompletedProcess(cmd, 1, 'warning: cannot resolve "gtk-engine-murrine", a dependency of "yaru-gtk-theme"\n', "")
                if cmd[1] == "-S":
                    return subprocess.CompletedProcess(cmd, dep_rc, "", "")
                if cmd[1] == "-Q":
                    return subprocess.CompletedProcess(cmd, 0, q_out, "")
                if cmd[1] == "-Qlq":
                    return subprocess.CompletedProcess(cmd, ql_rc, "/usr/\n", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            err = io.StringIO()
            with mock.patch.object(subprocess, "run", side_effect=_handler), contextlib.redirect_stderr(err):
                frc.check(res_file, [str(self.root / "a.pkg.tar")])
            return res_file.read_text(), err.getvalue()

        res, err_text = run_check(q_out="yaru-gtk-theme 1-1\n")
        self.assertIn('cannot resolve "gtk-engine-murrine"', err_text)
        self.assertEqual(res, "link\t-\tyaru-gtk-theme needs gtk-engine-murrine, which this channel cannot provide\n")

        res, _ = run_check(q_out="other 1-1\n")
        self.assertEqual(res.splitlines(), [
            "link\t-\tyaru-gtk-theme needs gtk-engine-murrine, which this channel cannot provide",
            "rule\t-\tyaru-gtk-theme 1-1 was not installed (other 1-1)",
        ])

        res, _ = run_check(q_out="yaru-gtk-theme 1-1\n", dep_rc=1)
        self.assertEqual(res, "rule\t-\tthe packages' other dependencies cannot be installed on this channel\n")

        res, _ = run_check(q_out="yaru-gtk-theme 1-1\n", ql_rc=1)
        self.assertIn("rule\t-\tpacman could not list the installed files", res)

        # check_plan: cache precedence, served-version mismatch, and download failure
        plan_cache, plan_rw = self.root / "plan-cache", self.root / "plan-rw"
        plan_cache.mkdir()
        plan_rw.mkdir()
        (plan_cache / "alpha-1-1-x86_64.pkg.tar.zst").write_text("cached")
        checked_files: list[list[str]] = []
        with mock.patch.dict(os.environ, {"PACMAN_PKG_DIR": str(plan_rw), "PKG_CACHE_DIR": str(plan_cache)}), \
             mock.patch.object(subprocess, "run", side_effect=lambda cmd, *a, **kw: subprocess.CompletedProcess(cmd, 0, "alpha-1-1-x86_64.pkg.tar.zst\n" if cmd[1] == "-Sddp" else "", "")), \
             mock.patch.object(frc, "check", side_effect=lambda r, files: checked_files.append(files)):
            frc.check_plan(self.root / "plan1.out", ["alpha=alpha-1-1-x86_64.pkg.tar.zst"])
            (plan_rw / "alpha-1-1-x86_64.pkg.tar.zst").write_text("fresh")
            frc.check_plan(self.root / "plan2.out", ["alpha=alpha-1-1-x86_64.pkg.tar.zst"])
        self.assertEqual(checked_files, [[str(plan_cache / "alpha-1-1-x86_64.pkg.tar.zst")], [str(plan_rw / "alpha-1-1-x86_64.pkg.tar.zst")]])

        mismatch = self.root / "plan-mismatch.out"
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "alpha-2-1-x86_64.pkg.tar.zst\n", "")):
            frc.check_plan(mismatch, ["alpha=alpha-1-1-x86_64.pkg.tar.zst"])
        self.assertIn("not the planned alpha-1-1-x86_64.pkg.tar.zst", mismatch.read_text())

        dl_fail = self.root / "plan-dl-fail.out"
        with mock.patch.object(subprocess, "run", side_effect=lambda cmd, *a, **kw: subprocess.CompletedProcess(cmd, 0 if cmd[1] == "-Sddp" else 1, "alpha-1-1-x86_64.pkg.tar.zst\n", "")):
            frc.check_plan(dl_fail, ["alpha=alpha-1-1-x86_64.pkg.tar.zst"])
        self.assertIn("cannot be downloaded from the promotion's source", dl_fail.read_text())

    def test_repo_invariants(self):
        self.assertEqual(frc.channel_mirror("stable", "x86_64"), "https://stable-mirror.omarchy.org/$repo/os/$arch")
        self.assertEqual(frc.channel_mirror("rc", "aarch64"), "https://arm-rc-mirror.omarchy.org/$arch/$repo")
        dockerfile = (ROOT / "build/Dockerfile").read_text(encoding="utf-8")
        for arch in ("x86_64", "aarch64"):
            for ch in ("stable", "rc", "edge"):
                self.assertIn(f"Server = {frc.channel_mirror(ch, arch)}", dockerfile)
        self.assertIn("-e PROMOTION=1", (ROOT / "bin/check-promotion").read_text(encoding="utf-8"))
        self.assertNotIn("ARCH == aarch64", (ROOT / "bin/check-fast-ring").read_text(encoding="utf-8"))
        promote_lines = [l for l in (ROOT / ".github/workflows/promote.yml").read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("#")]
        check_idx = next((i for i, l in enumerate(promote_lines) if "bin/check-promotion --arch" in l), -1)
        pub_idx = next((i for i, l in enumerate(promote_lines) if 'run "$arch" record.jsonl --expect ' in l), -1)
        self.assertTrue(0 <= check_idx < pub_idx, "promote.yml must check promoted files before publishing")
        for rel_dir in ("build", "bin", "helpers"):
            for path in (ROOT / rel_dir).rglob("*"):
                if path.is_file():
                    self.assertNotIn("archlinuxarm.org", path.read_text(errors="ignore"), f"archlinuxarm.org found in {path}")


class WrapperIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="promo-check-test-")
        self.root = Path(self.tmp.name)
        self.fakebin = self.root / "fakebin"
        self.fakebin.mkdir()
        docker_stub = self.fakebin / "docker"
        docker_stub.write_text(
            r"""#!/bin/bash
set -euo pipefail
cmd=${1:-}; shift || true
case "$cmd" in
  info|image) exit 0 ;;
  create)
    sub="" ch=""
    while (( $# )); do
      if [[ $1 == prepare-view || $1 == prepare ]]; then sub=$1; ch=${2:-}; break; fi
      shift
    done
    printf '%s %s\n' "$sub" "$ch" >> "$FAKE_LOG"
    printf 'cid-%s\n' "$ch"
    ;;
  start)
    cname=${*: -1}
    if [[ ${FAKE_FAIL_PREPARE:-} == "${cname##*-}" ]]; then
      echo "simulated prepare failure on ${cname##*-}"
      exit 1
    fi
    exit 0
    ;;
  commit|rmi) exit 0 ;;
  rm)
    if [[ ${1:-} == -f ]]; then shift; printf 'rm-f %s\n' "$*" >> "$FAKE_LOG"; exit 0; fi
    [[ -z ${FAKE_FAIL_RM:-} ]]
    ;;
  run)
    # bin/check-fast-ring path: verify exact helper invocation and write to bind-mounted /results
    if [[ " $* " == *"/helpers/fast-ring-check.py prepare"* && " $* " == *":/results"* ]]; then
      res_dir="" ch=""
      prev=""
      for arg in "$@"; do
        if [[ $prev == -v && $arg == *:/results ]]; then res_dir=${arg%:/results}; fi
        if [[ $prev == _ ]]; then ch=$arg; break; fi
        prev=$arg
      done
      printf 'fast-ring %s\n' "$ch" >> "$FAKE_LOG"
      case "${FAKE_CASE:-}:$ch" in
        fr-pass:edge|fr-pass:stable) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n' > "$res_dir/$ch" ;;
        fr-fail:edge) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n' > "$res_dir/$ch" ;;
        fr-fail:stable) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\nlink\t/usr/bin/a\tlibnew.so => not found\n' > "$res_dir/$ch" ;;
      esac
      exit 0
    fi
    ch="" pkg=""
    for arg in "$@"; do
      case "$arg" in omarchy-promotion-check:*-*) ch=${arg##*-} ;; esac
    done
    if [[ " $* " == *" warm-cache "* ]]; then printf 'warm-cache %s\n' "$ch" >> "$FAKE_LOG"; exit 0; fi
    last=${!#}
    if [[ $last == https://* ]]; then pkg=${*: -2:1}; pkg=${pkg%%-*}; else pkg=${last%%=*}; fi
    printf 'inspect %s %s\n' "$ch" "$pkg" >> "$FAKE_LOG"
    case "${FAKE_CASE:-}:$ch:$pkg" in
      clean-erc:rc:*|clean-rs:stable:*) ;;
      rule-only:rc:alpha) echo "error: failed to commit transaction (conflicting files)" >&2; printf 'rule\t-\tthe packages cannot be installed on this channel\n' ;;
      excused-erc:rc:alpha|excused-erc:edge:alpha) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n' ;;
      baseline-err-erc:rc:alpha) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n' ;;
      baseline-err-erc:edge:alpha) echo "  /not/a/problem: raw container stderr must be indented" >&2; printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'; exit 1 ;;
      multi-rs:stable:clean) ;;
      multi-rs:stable:excused|multi-rs:rc:excused|multi-rs:edge:excused) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n' ;;
      multi-rs:stable:unrelated) printf 'link\t/usr/bin/u\tlibcrypto.so.4 => not found\n' ;;
      multi-rs:rc:unrelated) printf 'link\t/usr/lib/other.so\tlibother.so => not found\n' ;;
      multi-rs:stable:brokenrc|multi-rs:rc:brokenrc) printf 'link\t/usr/bin/b\tlibbroken.so => not found\n' ;;
      multi-rs:edge:brokenrc) ;;
      multi-rs:stable:toerr) echo "simulated container crash" >&2; exit 1 ;;
      edge-err-rs:stable:alpha|edge-err-rs:rc:alpha) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n' ;;
      edge-err-rs:edge:alpha) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'; exit 1 ;;
      late-prep-fail:rc:rulepkg) echo "error: failed to commit transaction (conflicting files)" >&2; printf 'rule\t-\tthe packages cannot be installed on this channel\n' ;;
      late-prep-fail:rc:linkpkg) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n' ;;
      same-pkg-rule-link:rc:alpha) echo "error: alpha was replaced during install" >&2; printf 'link\t-\talpha needs missing-dep, which this channel cannot provide\n'; printf 'rule\t-\talpha 1-1 was not installed (other 1-1)\n' ;;
      same-pkg-rule-link:edge:alpha) exit 1 ;;
      to-crash-partial:rc:alpha) printf 'rule\t-\tpartial output from crashed destination check\n'; exit 1 ;;
      edge-fail-unshared:stable:alpha) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n'; printf 'link\t/usr/bin/u\tlibunshared.so => not found\n' ;;
      edge-fail-unshared:rc:alpha) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n' ;;
      edge-fail-unshared:edge:alpha) exit 1 ;;
      baseline-rule-erc:rc:alpha) printf 'link\t/usr/lib/p.so\tlibopt.so => not found\n' ;;
      baseline-rule-erc:edge:alpha) printf "rule\t-\tthe packages cannot be downloaded from the promotion's source\n" ;;
    esac
    ;;
esac
""",
            encoding="utf-8",
        )
        docker_stub.chmod(0o755)
        self.plan_one = self.root / "plan-one"
        self.plan_one.write_text("alpha\talpha\talpha-1-1-aarch64.pkg.tar.zst\n")
        self.plan_multi = self.root / "plan-multi"
        self.plan_multi.write_text("\n".join(f"{n}\t{n}\t{n}-1-1-aarch64.pkg.tar.zst" for n in ("clean", "excused", "unrelated", "brokenrc", "toerr")) + "\n")
        self.plan_late = self.root / "plan-late"
        self.plan_late.write_text("rulepkg\trulepkg\trulepkg-1-1-aarch64.pkg.tar.zst\nlinkpkg\tlinkpkg\tlinkpkg-1-1-aarch64.pkg.tar.zst\n")

    def tearDown(self):
        self.tmp.cleanup()

    def _run_promo(self, case: str, src: str, dst: str, plan: Path, *, fail_prep: str = "", fail_rm: str = ""):
        log_file = self.root / "fake.log"
        log_file.write_text("")
        env = {
            **os.environ,
            "PATH": f"{self.fakebin}:{os.environ['PATH']}",
            "CONTAINER_ENGINE": "docker",
            "CHECK_PROMOTION_JOBS": "2",
            "FAKE_CASE": case,
            "FAKE_LOG": str(log_file),
            "FAKE_FAIL_PREPARE": fail_prep,
            "FAKE_FAIL_RM": fail_rm,
        }
        proc = subprocess.run(
            [str(ROOT / "bin/check-promotion"), "--arch", "aarch64", "--from", src, "--to", dst, str(plan)],
            env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        return proc.returncode, proc.stdout, log_file.read_text().splitlines()

    def test_check_fast_ring_wrapper(self):
        pkg = self.root / "demo-1-1-x86_64.pkg.tar.zst"
        pkg.write_text("stub")
        log_file = self.root / "fr.log"
        base_env = {**os.environ, "PATH": f"{self.fakebin}:{os.environ['PATH']}", "CONTAINER_ENGINE": "docker", "FAKE_LOG": str(log_file)}

        log_file.write_text("")
        p = subprocess.run(
            [str(ROOT / "bin/check-fast-ring"), "--arch", "x86_64", "--channels", "edge stable", str(pkg)],
            env={**base_env, "FAKE_CASE": "fr-pass"}, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(log_file.read_text().splitlines(), ["fast-ring edge", "fast-ring stable"])

        log_file.write_text("")
        p = subprocess.run(
            [str(ROOT / "bin/check-fast-ring"), "--arch", "x86_64", "--channels", "edge stable", str(pkg)],
            env={**base_env, "FAKE_CASE": "fr-fail"}, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("  /usr/bin/a: libnew.so => not found", p.stdout)
        self.assertNotIn("libopt.so", p.stdout)

    def test_check_promotion_scenarios(self):
        rc, out, log = self._run_promo("clean-erc", "edge", "rc", self.plan_one)
        self.assertEqual(rc, 0)
        self.assertEqual([l for l in log if not l.startswith("rm-f ")], ["prepare-view rc", "inspect rc alpha"])
        self.assertIn("[1/1] alpha on rc (aarch64): ok (", out)
        self.assertNotRegex(out, r"(?m)^  [^ ]")

        rc, _, log = self._run_promo("clean-rs", "rc", "stable", self.plan_one)
        self.assertEqual(rc, 0)
        self.assertEqual([l for l in log if not l.startswith("rm-f ")], ["prepare-view stable", "inspect stable alpha"])

        rc, out, log = self._run_promo("rule-only", "edge", "rc", self.plan_one)
        self.assertNotEqual(rc, 0)
        self.assertEqual([l for l in log if not l.startswith("rm-f ")], ["prepare-view rc", "inspect rc alpha"])
        self.assertRegex(out, r"(?m)^  -: the packages cannot be installed on this channel$")

        rc, _, log = self._run_promo("excused-erc", "edge", "rc", self.plan_one)
        self.assertEqual(rc, 0)
        self.assertEqual([l for l in log if not l.startswith("rm-f ")], ["prepare-view rc", "inspect rc alpha", "prepare-view edge", "inspect edge alpha"])

        rc, out, _ = self._run_promo("baseline-err-erc", "edge", "rc", self.plan_one)
        self.assertNotEqual(rc, 0)
        self.assertIn("alpha: the check itself failed on aarch64", out)
        self.assertIn("    |   /not/a/problem: raw container stderr must be indented", out)
        self.assertNotRegex(out, r"(?m)^  /not/a/problem:")

        rc, out, log = self._run_promo("multi-rs", "rc", "stable", self.plan_multi)
        self.assertNotEqual(rc, 0)
        for expected in ("prepare-view stable", "warm-cache stable", "prepare-view rc", "warm-cache rc", "prepare edge"):
            self.assertIn(expected, log)
        self.assertNotIn("warm-cache edge", log)
        self.assertEqual(sorted(l for l in log if l.startswith("inspect rc ")), ["inspect rc brokenrc", "inspect rc excused", "inspect rc unrelated"])
        self.assertEqual(sorted(l for l in log if l.startswith("inspect edge ")), ["inspect edge brokenrc", "inspect edge excused"])
        self.assertIn("  /usr/bin/u: libcrypto.so.4 => not found", out)
        self.assertIn("  /usr/bin/b: libbroken.so => not found", out)
        self.assertIn("toerr: the check itself failed on aarch64", out)
        self.assertNotIn("excused does not run", out)
        self.assertNotIn("clean does not run", out)

        rc, out, _ = self._run_promo("edge-err-rs", "rc", "stable", self.plan_one)
        self.assertNotEqual(rc, 0)
        self.assertIn("alpha: the check itself failed on aarch64", out)

        rc, out, _ = self._run_promo("late-prep-fail", "edge", "rc", self.plan_late, fail_prep="edge")
        self.assertNotEqual(rc, 0)
        self.assertEqual(out.count("error: failed to commit transaction"), 1)
        self.assertRegex(out, r"(?s)rulepkg does not run on rc.*?\n  -: the packages cannot be installed on this channel\n    \| error: failed to commit transaction")
        self.assertIn("linkpkg: the check itself failed on aarch64", out)
        self.assertNotIn("linkpkg does not run", out)
        self.assertIn("Leave these out until rc's Arch snapshot", out)

        rc, out, log = self._run_promo("clean-erc", "edge", "rc", self.plan_one, fail_prep="rc")
        self.assertNotEqual(rc, 0)
        self.assertEqual([l for l in log if not l.startswith("rm-f ")], ["prepare-view rc"])
        self.assertIn("Could not prepare rc", out)
        self.assertNotIn("Leave these out", out)

        rc, out, _ = self._run_promo("same-pkg-rule-link", "edge", "rc", self.plan_one)
        self.assertNotEqual(rc, 0)
        self.assertIn("alpha: the check itself failed on aarch64", out)
        self.assertNotIn("  -: alpha needs missing-dep", out)
        self.assertEqual(out.count("error: alpha was replaced"), 1)
        self.assertRegex(out, r"(?s)alpha does not run on rc.*?\n  -: alpha 1-1 was not installed.*?\n    \| error: alpha was replaced")

        rc, out, _ = self._run_promo("to-crash-partial", "edge", "rc", self.plan_one)
        self.assertNotEqual(rc, 0)
        self.assertIn("alpha: the check itself failed on aarch64", out)
        self.assertNotIn("alpha does not run on rc", out)
        self.assertNotIn("Leave these out", out)

        rc, out, _ = self._run_promo("baseline-rule-erc", "edge", "rc", self.plan_one)
        self.assertNotEqual(rc, 0)
        self.assertIn("alpha: the check itself failed on aarch64", out)
        self.assertIn("    | the packages cannot be downloaded from the promotion's source", out)
        self.assertNotIn("alpha does not run on rc", out)
        self.assertNotIn("Leave these out", out)

        rc, out, _ = self._run_promo("edge-fail-unshared", "rc", "stable", self.plan_one)
        self.assertNotEqual(rc, 0)
        self.assertIn("alpha: the check itself failed on aarch64", out)
        self.assertIn("  /usr/bin/u: libunshared.so => not found", out)
        self.assertNotIn("  /usr/lib/p.so:", out)

        rc, _, log = self._run_promo("excused-erc", "edge", "rc", self.plan_one, fail_rm="1")
        self.assertEqual(rc, 0)
        self.assertTrue(any(re.match(r"^rm-f .*-rc .*-edge$", l) for l in log))


if __name__ == "__main__":
    unittest.main(verbosity=2)
