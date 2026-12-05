#!/usr/bin/env python3
"""Unit tests for helpers/splice-repo-db.py."""

import base64
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parent.parent
SPLICE = REPO / "helpers" / "splice-repo-db.py"


def make_db(path: Path, entries: dict[str, tuple[str, str | None]]) -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        names = []
        for dirname, (desc, files_txt) in entries.items():
            d = root / dirname
            d.mkdir()
            (d / "desc").write_text(desc, encoding="utf-8")
            if files_txt is not None:
                (d / "files").write_text(files_txt, encoding="utf-8")
            names.append(dirname)
        cmd = ["bsdtar", "--zstd", "-cf", str(path), "-C", str(root)]
        cmd.extend(["--", *sorted(names)] if names else ["-T", "/dev/null"])
        subprocess.run(cmd, check=True)


def desc_for(
    name: str,
    ver: str,
    *,
    csize: int = 123,
    sha256: str = "a" * 64,
    sig: bytes | None = b"fake-sig",
) -> str:
    lines = [
        "%FILENAME%",
        f"{name}-{ver}-x86_64.pkg.tar.zst",
        "",
        "%NAME%",
        name,
        "",
        "%VERSION%",
        ver,
        "",
        "%CSIZE%",
        str(csize),
        "",
        "%SHA256SUM%",
        sha256,
        "",
    ]
    if sig is not None:
        lines.extend(["%PGPSIG%", base64.b64encode(sig).decode("ascii"), ""])
    return "\n".join(lines) + "\n"


def list_dirs(archive: Path) -> list[str]:
    out = subprocess.check_output(["bsdtar", "-tf", str(archive)], text=True)
    return sorted(line.rstrip("/") for line in out.splitlines() if line.endswith("/"))


class SpliceRepoDbTests(unittest.TestCase):
    def test_splice_init_update_optional_pgpsig_and_orphan_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sig_alpha = b"sig-alpha-2"
            src_db = root / "src.db.tar.zst"
            src_files = root / "src.files.tar.zst"
            make_db(
                src_db,
                {
                    "alpha-1.0-2": (desc_for("alpha", "1.0-2", csize=456, sha256="1" * 64, sig=sig_alpha), None),
                    "legacy-1.0-1": (desc_for("legacy", "1.0-1", csize=789, sha256="2" * 64, sig=None), None),
                    "held-1.0-2": (desc_for("held", "1.0-2"), None),
                },
            )
            make_db(
                src_files,
                {
                    "alpha-1.0-2": (desc_for("alpha", "1.0-2", csize=456, sha256="1" * 64, sig=sig_alpha), "%FILES%\nusr/bin/a\n"),
                    "legacy-1.0-1": (desc_for("legacy", "1.0-1", csize=789, sha256="2" * 64, sig=None), "%FILES%\nusr/bin/l\n"),
                    "held-1.0-2": (desc_for("held", "1.0-2"), "%FILES%\nusr/bin/h\n"),
                },
            )

            # 1. --init splice (no destination DB)
            out_db = root / "init.db.tar.zst"
            out_files = root / "init.files.tar.zst"
            manifest = root / "init.manifest"
            subprocess.run(
                [
                    sys.executable, str(SPLICE),
                    "--src-db", str(src_db), "--src-files", str(src_files),
                    "--out-db", str(out_db), "--out-files", str(out_files),
                    "--manifest", str(manifest),
                    "alpha", "legacy",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(list_dirs(out_db), ["alpha-1.0-2", "legacy-1.0-1"])
            self.assertEqual(list_dirs(out_files), ["alpha-1.0-2", "legacy-1.0-1"])
            self.assertEqual(
                manifest.read_text(encoding="utf-8").splitlines(),
                [
                    f"alpha-1.0-2-x86_64.pkg.tar.zst\t456\t{'1' * 64}\tpkg",
                    f"alpha-1.0-2-x86_64.pkg.tar.zst.sig\t{len(sig_alpha)}\t{hashlib.md5(sig_alpha).hexdigest()}\tsig",
                    f"legacy-1.0-1-x86_64.pkg.tar.zst\t789\t{'2' * 64}\tpkg",
                    "legacy-1.0-1-x86_64.pkg.tar.zst.sig\t-\t-\tsig",
                ],
            )

            # 2. Update destination DB with stale orphan in dst.files
            dst_db = root / "dst.db.tar.zst"
            dst_files = root / "dst.files.tar.zst"
            make_db(
                dst_db,
                {
                    "alpha-1.0-1": (desc_for("alpha", "1.0-1"), None),
                    "keep-1.0-1": (desc_for("keep", "1.0-1"), None),
                },
            )
            make_db(
                dst_files,
                {
                    "alpha-1.0-1": (desc_for("alpha", "1.0-1"), "%FILES%\nusr/bin/old\n"),
                    "alpha-1.0-0": (desc_for("alpha", "1.0-0"), "%FILES%\nusr/bin/orphan\n"),
                    "keep-1.0-1": (desc_for("keep", "1.0-1"), "%FILES%\nusr/bin/k\n"),
                },
            )
            upd_db = root / "upd.db.tar.zst"
            upd_files = root / "upd.files.tar.zst"
            upd_manifest = root / "upd.manifest"
            subprocess.run(
                [
                    sys.executable, str(SPLICE),
                    "--src-db", str(src_db), "--src-files", str(src_files),
                    "--dst-db", str(dst_db), "--dst-files", str(dst_files),
                    "--out-db", str(upd_db), "--out-files", str(upd_files),
                    "--manifest", str(upd_manifest),
                    "alpha",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(list_dirs(upd_db), ["alpha-1.0-2", "keep-1.0-1"])
            self.assertEqual(list_dirs(upd_files), ["alpha-1.0-2", "keep-1.0-1"])

    def test_refuses_bad_sha256_bad_pgpsig_and_diverged_dst(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_db = root / "src.db.tar.zst"
            src_files = root / "src.files.tar.zst"
            make_db(src_db, {"badsha-1.0-1": (desc_for("badsha", "1.0-1", sha256="not-hex"), None)})
            make_db(src_files, {"badsha-1.0-1": (desc_for("badsha", "1.0-1", sha256="not-hex"), "%FILES%\n")})
            res = subprocess.run(
                [
                    sys.executable, str(SPLICE),
                    "--src-db", str(src_db), "--src-files", str(src_files),
                    "--out-db", str(root / "o.db"), "--out-files", str(root / "o.files"),
                    "--manifest", str(root / "m"),
                    "badsha",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("SHA256SUM", res.stderr)

            make_db(src_db, {"ok-1.0-1": (desc_for("ok", "1.0-1"), None)})
            make_db(src_files, {"ok-1.0-1": (desc_for("ok", "1.0-1"), "%FILES%\n")})
            dst_db = root / "dst.db.tar.zst"
            dst_files = root / "dst.files.tar.zst"
            make_db(dst_db, {"keep-1.0-1": (desc_for("keep", "1.0-1"), None)})
            make_db(dst_files, {"keep-1.0-1": (desc_for("keep", "1.0-1"), "%FILES%\n"), "stray-1.0-1": (desc_for("stray", "1.0-1"), "%FILES%\n")})
            res2 = subprocess.run(
                [
                    sys.executable, str(SPLICE),
                    "--src-db", str(src_db), "--src-files", str(src_files),
                    "--dst-db", str(dst_db), "--dst-files", str(dst_files),
                    "--out-db", str(root / "o2.db"), "--out-files", str(root / "o2.files"),
                    "--manifest", str(root / "m2"),
                    "ok",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res2.returncode, 0)
            self.assertIn("diverge", res2.stderr)


    def test_refuses_dirname_collision_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_db = root / "src.db.tar.zst"
            src_files = root / "src.files.tar.zst"
            dst_db = root / "dst.db.tar.zst"
            dst_files = root / "dst.files.tar.zst"
            make_db(dst_db, {"a-b-1-1": (desc_for("a", "b-1-1"), None)})
            make_db(dst_files, {"a-b-1-1": (desc_for("a", "b-1-1"), "%FILES%\n")})
            make_db(src_db, {"a-b-1-1": (desc_for("a-b", "1-1"), None)})
            make_db(src_files, {"a-b-1-1": (desc_for("a-b", "1-1"), "%FILES%\n")})
            res = subprocess.run(
                [
                    sys.executable, str(SPLICE),
                    "--src-db", str(src_db), "--src-files", str(src_files),
                    "--dst-db", str(dst_db), "--dst-files", str(dst_files),
                    "--out-db", str(root / "o.db"), "--out-files", str(root / "o.files"),
                    "--manifest", str(root / "m"),
                    "a-b",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("conflicting entry", res.stderr)
            self.assertNotIn("Traceback", res.stderr)

            # Symlink member in archive must be rejected.
            outside = root / "outside"
            outside.mkdir()
            (outside / "desc").write_text(desc_for("sym", "1.0-1"), encoding="utf-8")
            stage = root / "symstage"
            stage.mkdir()
            (stage / "sym-1.0-1").symlink_to(outside)
            sym_db = root / "sym.db.tar.zst"
            subprocess.run(["bsdtar", "--zstd", "-cf", str(sym_db), "-C", str(stage), "--", "sym-1.0-1"], check=True)
            res2 = subprocess.run(
                [
                    sys.executable, str(SPLICE),
                    "--src-db", str(sym_db), "--src-files", str(sym_db),
                    "--out-db", str(root / "o2.db"), "--out-files", str(root / "o2.files"),
                    "--manifest", str(root / "m2"),
                    "sym",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res2.returncode, 0)
            self.assertIn("splice-repo-db:", res2.stderr)

    def test_prunes_stale_debug_and_recovers_partial_files_upload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_db = root / "src.db.tar.zst"
            src_files = root / "src.files.tar.zst"
            dst_db = root / "dst.db.tar.zst"
            dst_files = root / "dst.files.tar.zst"
            make_db(src_db, {"alpha-1.0-3": (desc_for("alpha", "1.0-3"), None)})
            make_db(src_files, {"alpha-1.0-3": (desc_for("alpha", "1.0-3"), "%FILES%\nusr/bin/alpha\n")})
            make_db(dst_db, {
                "alpha-1.0-1": (desc_for("alpha", "1.0-1"), None),
                "alpha-debug-1.0-1": (desc_for("alpha-debug", "1.0-1"), None),
                "keep-1.0-1": (desc_for("keep", "1.0-1"), None),
            })
            # Simulate a prior crashed run that left alpha-1.0-2 + alpha-debug-1.0-2 in dst_files
            make_db(dst_files, {
                "alpha-1.0-2": (desc_for("alpha", "1.0-2"), "%FILES%\n"),
                "alpha-debug-1.0-2": (desc_for("alpha-debug", "1.0-2"), "%FILES%\n"),
                "keep-1.0-1": (desc_for("keep", "1.0-1"), "%FILES%\n"),
            })
            out_db = root / "out.db.tar.zst"
            out_files = root / "out.files.tar.zst"
            res = subprocess.run(
                [
                    sys.executable, str(SPLICE),
                    "--src-db", str(src_db), "--src-files", str(src_files),
                    "--dst-db", str(dst_db), "--dst-files", str(dst_files),
                    "--out-db", str(out_db), "--out-files", str(out_files),
                    "--manifest", str(root / "m.tsv"),
                    "--prune", "alpha-debug",
                    "alpha",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(list_dirs(out_db), ["alpha-1.0-3", "keep-1.0-1"])
            self.assertEqual(list_dirs(out_files), ["alpha-1.0-3", "keep-1.0-1"])

            # Refuses promoting and pruning the same package name.
            res_bad = subprocess.run(
                [
                    sys.executable, str(SPLICE),
                    "--src-db", str(src_db), "--src-files", str(src_files),
                    "--out-db", str(root / "o2.db"), "--out-files", str(root / "o2.files"),
                    "--manifest", str(root / "m2.tsv"),
                    "--prune", "alpha",
                    "alpha",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertIn("same package", res_bad.stderr)

if __name__ == "__main__":
    unittest.main()
