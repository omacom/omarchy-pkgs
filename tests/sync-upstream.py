#!/usr/bin/env python3
"""Offline tests for bin/sync-upstream watch/hook orchestration, netrc scoping, and hooks."""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load_sync_upstream():
    path = ROOT / "bin/sync-upstream"
    loader = importlib.machinery.SourceFileLoader("sync_upstream", str(path))
    spec = importlib.util.spec_from_loader("sync_upstream", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sync_upstream"] = mod
    loader.exec_module(mod)
    return mod


su = load_sync_upstream()


def write_pkg(root: Path, name: str, pkgbuild: str, meta: dict | None = None, hook: str | None = None) -> Path:
    pkg = root / name
    (pkg / ".omarchy").mkdir(parents=True, exist_ok=True)
    (pkg / "PKGBUILD").write_text(pkgbuild, encoding="utf-8")
    if meta is not None:
        (pkg / ".omarchy/package.json").write_text(json.dumps(meta), encoding="utf-8")
    if hook is not None:
        hook_path = pkg / ".omarchy/upstream.sh"
        hook_path.write_text(hook, encoding="utf-8")
        hook_path.chmod(0o755)
    return pkg


def run_validate_metadata(pkg_dir: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", 'source "$1/helpers/package-metadata.sh"; validate_package_metadata "$2"', "_", str(ROOT), str(pkg_dir)],
        text=True, capture_output=True,
    )


class PolicyAndRewriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sync-upstream-test-")
        self.root = Path(self.tmp.name)
        self.now = dt.datetime(2026, 6, 10, 12, 0, 0, tzinfo=dt.timezone.utc)
        self.young = (self.now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.old2d = (self.now - dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def tearDown(self):
        self.tmp.cleanup()

    def test_quarantine_duration_and_manifest_validation(self):
        self.assertEqual(su.release_age_status({"pkgver": "1.9.0", "published_at": self.old2d}, 86400, now=self.now), 0)
        self.assertEqual(su.release_age_status({"pkgver": "2.0.0", "published_at": self.young}, 86400, now=self.now), 1)
        self.assertEqual(su.release_age_status({"pkgver": "2.0.0", "published_at": self.young}, 0, now=self.now), 0)
        self.assertEqual(su.release_age_status({"pkgver": "2.0.0", "published_at": self.young}, 86400, bypass=True, now=self.now), 0)
        self.assertEqual(su.release_age_status({"pkgver": "2.0.0"}, 86400, now=self.now), 2)
        self.assertEqual(su.release_age_status({"pkgver": "2.0.0", "published_at": "2 days ago"}, 86400, now=self.now), 2)
        offset_ts = (self.now - dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        self.assertEqual(su.release_age_status({"pkgver": "1.9.0", "published_at": offset_ts}, 86400, now=self.now), 0)

        for raw, expected in [("24h", 86400), ("90m", 5400), ("2d", 172800), (3600, 3600), ("600s", 600), ("010h", 36000)]:
            self.assertEqual(su.parse_min_release_age({"min_release_age": raw}), expected)
        for bad in ["abc", "24hh", False, True, "", "9999999999"]:
            with self.assertRaisesRegex(su.SyncError, "invalid min_release_age"):
                su.parse_min_release_age({"min_release_age": bad})

        vpkg = write_pkg(self.root, "val", "pkgver=1.0.0\n", {"source": "local"})
        invalid_metas = [
            {"source": "local", "upstream": False},
            {"source": "local", "upstream": {}},
            {"source": "local", "upstream": {"watch": "bad"}},
            {"source": "local", "upstream": {"watch": {"github": "a/b", "pattern": "v(?P<version>[0-9.]+)"}, "extra": True}},
            {"source": "local", "upstream": {"github": "example/tool", "digests": True, "assets": {"x86_64": "a"}}},
            {"source": "local", "upstream": {"git_tags": "https://example/tool.git", "tag_pattern": "v{pkgver}", "sources": {"any": ["https://example/a"]}}},
            {"source": "local", "upstream": {"npm": "tool", "sources": {"any": ["{npm_tarball}"]}}},
            {"source": "local", "upstream": {"debian": "https://example/Packages", "package": "tool", "sources": {"any": ["https://example/a"]}}},
        ]
        for meta in invalid_metas:
            (vpkg / ".omarchy/package.json").write_text(json.dumps(meta), encoding="utf-8")
            res = run_validate_metadata(vpkg)
            self.assertNotEqual(res.returncode, 0, f"expected rejection for {meta}")
            self.assertIn("invalid upstream for val", res.stdout + res.stderr)
            self.assertEqual(su.has_watch(meta), (True, False))

        valid_meta = {"source": "local", "upstream": {"watch": {"github": "example/tool", "pattern": r"v(?P<version>[0-9]+(?:\.[0-9]+)*)"}}}
        (vpkg / ".omarchy/package.json").write_text(json.dumps(valid_meta), encoding="utf-8")
        self.assertEqual(run_validate_metadata(vpkg).returncode, 0)
        self.assertEqual(su.has_watch(valid_meta), (True, True))

        hook_path = vpkg / ".omarchy/upstream.sh"
        hook_path.write_text("#!/bin/bash\necho {}\n", encoding="utf-8")
        res = run_validate_metadata(vpkg)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("cannot declare both upstream.watch and .omarchy/upstream.sh", res.stdout + res.stderr)
        hook_path.unlink()

    def test_commented_array_rewrite_rollback_and_explicit_pkgrel(self):
        c_sum = "c" * 64
        cpkg = write_pkg(self.root, "commented", (
            "pkgver=1.0.0\npkgrel=1\n"
            "sha256sums_x86_64=(\n"
            "    # Binaries\n"
            "    'aaaa'  # tool\n"
            "    # Sidecar (new in v0.7.5)\n"
            "    'bbbb'  # sidecar (x86_64)\n"
            ")\n"
            "sha256sums=( # support files (arch-independent)\n"
            "    'dddd'\n"
            ")\n"
            "package() { :; }\n"
        ))
        su.apply_release(cpkg, {"pkgver": "2.0.0", "sha256sums": {"x86_64": [c_sum, c_sum], "any": [c_sum]}}, "2.0.0", "1")
        out = subprocess.check_output(
            ["bash", "-c", 'source "$1"; printf "%s|%s|%s" "${sha256sums_x86_64[*]}" "${sha256sums[*]}" "$(declare -F package)"', "_", str(cpkg / "PKGBUILD")],
            text=True,
        )
        self.assertEqual(out, f"{c_sum} {c_sum}|{c_sum}|package")

        bad_pb = cpkg / "PKGBUILD"
        before = bad_pb.read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            su.apply_release(cpkg, {"pkgver": "3.0.0", "sha256sums": {"aarch64": [c_sum]}}, "3.0.0", "1")
        self.assertEqual(bad_pb.read_text(encoding="utf-8"), before)
        self.assertEqual(list(cpkg.glob(".PKGBUILD.sync-upstream.*")), [])

        new_sum = "b" * 64
        rpkg = write_pkg(self.root, "relpkg", f"pkgver=7.45.2\npkgrel=1\nsha256sums_x86_64=('{'a' * 64}')\n")
        good_rel = {"pkgver": "7.45.2", "pkgrel": "2", "sha256sums": {"x86_64": [new_sum]}}
        bad_rel = {"pkgver": "7.45.2", "pkgrel": "0", "sha256sums": {"x86_64": [new_sum]}}
        self.assertTrue(su.validate_release(good_rel))
        self.assertFalse(su.validate_release(bad_rel))
        self.assertFalse(su.version_is_newer("7.45.2-1", "7.45.2-1"))
        self.assertTrue(su.version_is_newer("7.45.2-2", "7.45.2-1"))
        su.apply_release(rpkg, good_rel, "7.45.2", "2")
        self.assertEqual(su.read_pkgbuild_scalar(rpkg / "PKGBUILD", "pkgrel"), "2")


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sync-upstream-orch-")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_lanes_hooks_backstop_downgrade_and_watch_isolation(self):
        self.assertTrue(su.package_in_lane(None, "reviewed"))
        self.assertFalse(su.package_in_lane(None, "auto-merge"))
        self.assertTrue(su.package_in_lane({"auto_merge": True}, "auto-merge"))
        self.assertFalse(su.package_in_lane({"auto_merge": True, "sync_cadence": "five-minute"}, "auto-merge"))
        self.assertTrue(su.package_in_lane({"auto_merge": True, "sync_cadence": "five-minute"}, "five-minute"))
        self.assertTrue(su.package_in_lane({"auto_merge": True, "sync_cadence": "five-minute"}, "all"))

        s_old, s_new = "a" * 64, "b" * 64
        base_pb = f"pkgver=1.0.0\npkgrel=1\nsha256sums=('{s_old}')\n"

        env_dump = self.root / "hook-env.txt"
        write_pkg(self.root, "hook-rel", base_pb, {"source": "local", "min_release_age": "1h"}, hook=(
            "#!/bin/bash\n"
            f'printf "%s|%s|%s|%s" "$PACKAGE_NAME" "$MIN_RELEASE_AGE_SECONDS" "$BYPASS_MIN_RELEASE_AGE" "${{CURL_HOME:-}}" > "{env_dump}"\n'
            f'printf \'{{"pkgver":"1.0.0","pkgrel":"2","published_at":"2020-01-01T00:00:00Z","sha256sums":{{"any":["{s_new}"]}}}}\'\n'
        ))
        young = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        write_pkg(self.root, "hook-young", base_pb, {"source": "local", "min_release_age": "24h"}, hook=(
            f'#!/bin/bash\nprintf \'{{"pkgver":"2.0.0","published_at":"{young}","sha256sums":{{"any":["{s_new}"]}}}}\'\n'
        ))
        write_pkg(self.root, "hook-nots", base_pb, {"source": "local", "min_release_age": "24h"}, hook=(
            f'#!/bin/bash\nprintf \'{{"pkgver":"2.0.0","sha256sums":{{"any":["{s_new}"]}}}}\'\n'
        ))
        write_pkg(self.root, "hook-old", base_pb, {"source": "local"}, hook=(
            f'#!/bin/bash\nprintf \'{{"pkgver":"0.9.0","sha256sums":{{"any":["{s_new}"]}}}}\'\n'
        ))
        write_pkg(self.root, "hook-badjson", base_pb, {"source": "local"}, hook="#!/bin/bash\necho not-json\n")
        write_pkg(self.root, "hook-fail", base_pb, {"source": "local"}, hook="#!/bin/bash\nexit 7\n")
        write_pkg(self.root, "held", base_pb, {"source": "local", "sync": False}, hook="#!/bin/bash\nexit 1\n")
        write_pkg(self.root, "both", base_pb, {"source": "local", "upstream": {"watch": {"github": "a/b"}}}, hook="#!/bin/bash\necho {}\n")
        write_pkg(self.root, "legacy", base_pb, {"source": "local", "upstream": {"github": "a/b"}})
        write_pkg(self.root, "plain", base_pb, {"source": "local"})
        write_pkg(self.root, "watch-err", base_pb, {"source": "local", "upstream": {"watch": {"github": "a/b"}}})

        env = {**os.environ, "CURL_HOME": "/tmp/fake-curl-home", "BYPASS_MIN_RELEASE_AGE": ""}
        runner = su.SyncRunner(self.root, "all", None, env, specific_mode=True)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for name in ("hook-rel", "hook-young", "hook-nots", "hook-old", "hook-badjson", "hook-fail", "held", "both", "legacy", "plain"):
                runner.sync_package(name)
            with mock.patch.object(su.watch, "sync", side_effect=tarfile.ReadError("bad tar")):
                runner.sync_package("watch-err")
            runner.sync_in_lane("../escape")

        self.assertEqual(env_dump.read_text(), "hook-rel|3600||/tmp/fake-curl-home")
        self.assertEqual(su.read_pkgbuild_scalar(self.root / "hook-rel/PKGBUILD", "pkgrel"), "2")
        self.assertEqual(su.read_pkgbuild_scalar(self.root / "hook-young/PKGBUILD", "pkgver"), "1.0.0")
        self.assertEqual(su.read_pkgbuild_scalar(self.root / "hook-old/PKGBUILD", "pkgver"), "1.0.0")
        self.assertEqual((runner.updated, runner.skipped, runner.failed), (1, 3, 8))
        self.assertIn("no usable published_at", err.getvalue())
        self.assertIn("did not report valid JSON", err.getvalue())
        self.assertIn("Upstream hook failed for hook-fail", err.getvalue())
        self.assertIn("both an upstream watch and an upstream.sh hook", err.getvalue())
        self.assertIn("expected upstream.watch", err.getvalue())
        self.assertIn("neither an upstream watch nor .omarchy/upstream.sh", err.getvalue())
        self.assertIn("Upstream watch failed for watch-err", err.getvalue())
        self.assertIn("Invalid package name", err.getvalue())

    def test_lockstep_rollback_duplicate_args_corrupt_abort_and_intermixed_cli(self):
        key = "https://example.test/repo.git#main"
        meta = {"source": "local", "upstream": {"watch": {"git_branch": "https://example.test/repo.git", "branch": "main"}}}
        pb_a = write_pkg(self.root, "pair-a", "pkgver=1.0\npkgrel=1\n_commit=aaa\n", meta) / "PKGBUILD"
        pb_b = write_pkg(self.root, "pair-b", "pkgver=1.0\npkgrel=1\n_commit=aaa\n", meta) / "PKGBUILD"
        self.assertEqual(su.expand_siblings(["pair-a", "pair-a"], {"pair-a": key, "pair-b": key}, {key: ["pair-a", "pair-b"]}), ["pair-a", "pair-b"])

        runner = su.SyncRunner(self.root, "all", None, dict(os.environ), watch_keys={"pair-a": key, "pair-b": key})

        def fake_watch_sync(pkg_dir, fetcher, min_age=0):
            if pkg_dir.name == "pair-a":
                pb = pkg_dir / "PKGBUILD"
                if "_commit=bbb" in pb.read_text():
                    return {"status": "skipped", "reason": "already current"}
                pb.write_text("pkgver=2.0\npkgrel=1\n_commit=bbb\n", encoding="utf-8")
                return {"status": "updated", "before": "1.0-1", "after": "2.0-1"}
            raise RuntimeError("boom")

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(su.watch, "sync", side_effect=fake_watch_sync):
            runner.sync_in_lane("pair-a")
            runner.sync_in_lane("pair-a")
            runner.sync_in_lane("pair-b")
            runner.enforce_branch_lockstep()
        self.assertEqual(pb_a.read_text(), "pkgver=1.0\npkgrel=1\n_commit=aaa\n")
        self.assertEqual(pb_b.read_text(), "pkgver=1.0\npkgrel=1\n_commit=aaa\n")
        self.assertEqual(runner.updated, 0)
        self.assertGreaterEqual(runner.failed, 2)
        self.assertIn("Lockstep violation", err.getvalue())

        corrupt_root = self.root / "corrupt-abort"
        s_old, s_new = "a" * 64, "b" * 64
        healthy_pb = write_pkg(corrupt_root, "healthy", f"pkgver=1.0.0\npkgrel=1\nsha256sums=('{s_old}')\n", {"source": "local"}, hook=(
            f'#!/bin/bash\nprintf \'{{"pkgver":"2.0.0","sha256sums":{{"any":["{s_new}"]}}}}\'\n'
        )) / "PKGBUILD"
        corrupt = write_pkg(corrupt_root, "corrupt", "pkgver=1.0.0\npkgrel=1\n")
        (corrupt / ".omarchy/package.json").write_text("{broken json", encoding="utf-8")
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"PKGBUILDS_DIR": str(corrupt_root)}), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = su.main(["healthy"])
        self.assertEqual(rc, 1)
        self.assertIn("Invalid metadata for corrupt", err.getvalue())
        self.assertEqual(su.read_pkgbuild_scalar(healthy_pb, "pkgver"), "1.0.0")

        intermixed_root = self.root / "intermixed"
        write_pkg(intermixed_root, "rev-a", f"pkgver=1.0.0\npkgrel=1\nsha256sums=('{s_old}')\n", {"source": "local"}, hook="#!/bin/bash\necho {}\n")
        write_pkg(intermixed_root, "auto-b", f"pkgver=1.0.0\npkgrel=1\nsha256sums=('{s_old}')\n", {"source": "local", "auto_merge": True}, hook="#!/bin/bash\nexit 9\n")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"PKGBUILDS_DIR": str(intermixed_root)}), contextlib.redirect_stdout(out):
            rc = su.main(["rev-a", "--lane", "reviewed", "auto-b"])
        self.assertEqual(rc, 0)
        self.assertIn("Skipping auto-b: not in the reviewed lane", out.getvalue())

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = su.main(["--lane", "reviewed", "self-test"])
        self.assertEqual(rc, 1)
        self.assertIn("self-test takes no additional", err.getvalue())

    def test_self_writing_shadowed_hook_lifts_pkgrel_and_rolls_back_on_stale_official(self):
        import tarfile

        def make_db(dest: Path, entries: list[tuple[str, str]]) -> None:
            with tarfile.open(dest, "w:gz") as tf:
                for name, version in entries:
                    desc = f"%NAME%\n{name}\n\n%VERSION%\n{version}\n".encode()
                    info = tarfile.TarInfo(f"{name}-{version}/desc")
                    info.size = len(desc)
                    tf.addfile(info, io.BytesIO(desc))

        root = self.root / "self-writing-shadow"
        pkgbuilds = root / "pkgbuilds"
        (root / "release").mkdir(parents=True)
        (root / "release/shadowed-packages.txt").write_text("nvidia-utils\nlib32-nvidia-utils\n", encoding="utf-8")

        empty_db = root / "empty.db"
        x86_db = root / "x86.db"
        make_db(empty_db, [])
        make_db(x86_db, [("nvidia-utils", "620.90.01-2"), ("lib32-nvidia-utils", "620.90.01-3")])

        class FakeFetcher:
            def __init__(self, db_path: Path) -> None:
                self.db_path = db_path

            def file(self, url: str) -> Path:
                if url.endswith("/extra.db") and "x86_64" in url:
                    return self.db_path
                return empty_db

        hook = (
            "#!/bin/bash\nset -euo pipefail\n"
            "sed -i -e 's/^pkgver=.*/pkgver=620.90.01/' -e 's/^pkgrel=.*/pkgrel=1/' PKGBUILD ../lib32-nvidia-utils/PKGBUILD\n"
            "echo '{}'\n"
        )
        nu_pb = write_pkg(
            pkgbuilds, "nvidia-utils",
            "pkgname=nvidia-utils\npkgver=620.85.02\npkgrel=2\narch=('x86_64')\n",
            {"source": "local", "lockstep": "nvidia"},
            hook=hook,
        ) / "PKGBUILD"
        lib32_pb = write_pkg(
            pkgbuilds, "lib32-nvidia-utils",
            "pkgname=lib32-nvidia-utils\npkgver=620.85.02\npkgrel=1.1\narch=('x86_64')\n",
            {"source": "local", "lockstep": "nvidia"},
        ) / "PKGBUILD"

        runner = su.SyncRunner(pkgbuilds, "all", FakeFetcher(x86_db), dict(os.environ))
        with contextlib.redirect_stdout(io.StringIO()):
            runner.sync_package("nvidia-utils")
        self.assertEqual(runner.failed, 0)
        self.assertEqual(su.read_pkgbuild_scalar(nu_pb, "pkgver"), "620.90.01")
        self.assertEqual(su.read_pkgbuild_scalar(nu_pb, "pkgrel"), "3")
        self.assertEqual(su.read_pkgbuild_scalar(lib32_pb, "pkgver"), "620.90.01")
        self.assertEqual(su.read_pkgbuild_scalar(lib32_pb, "pkgrel"), "3.1")

        # Stale official version (621.00.00-1 > 620.90.01) must fail and roll back both recipes
        stale_db = root / "stale.db"
        make_db(stale_db, [("nvidia-utils", "621.00.00-1")])
        nu_orig = "pkgname=nvidia-utils\npkgver=620.85.02\npkgrel=2\narch=('x86_64')\n"
        lib32_orig = "pkgname=lib32-nvidia-utils\npkgver=620.85.02\npkgrel=1.1\narch=('x86_64')\n"
        nu_pb.write_text(nu_orig, encoding="utf-8")
        lib32_pb.write_text(lib32_orig, encoding="utf-8")
        err = io.StringIO()
        runner2 = su.SyncRunner(pkgbuilds, "all", FakeFetcher(stale_db), dict(os.environ))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            runner2.sync_package("nvidia-utils")
        self.assertEqual(runner2.failed, 1)
        self.assertIn("behind official 621.00.00-1", err.getvalue())
        self.assertEqual(nu_pb.read_text(encoding="utf-8"), nu_orig)
        self.assertEqual(lib32_pb.read_text(encoding="utf-8"), lib32_orig)

        # Corrupt zstd official DB must also fail and roll back every modified recipe
        from compression import zstd
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w") as tf:
            payload = b"x" * 200000
            info = tarfile.TarInfo("nvidia-utils-620.90.01-1/desc")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
        compressed = bytearray(zstd.compress(tar_buf.getvalue()))
        compressed[-20:-10] = b"\xff" * 10
        corrupt_zst = root / "corrupt.db"
        corrupt_zst.write_bytes(bytes(compressed))
        err2 = io.StringIO()
        runner3 = su.SyncRunner(pkgbuilds, "all", FakeFetcher(corrupt_zst), dict(os.environ))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err2):
            runner3.sync_package("nvidia-utils")
        self.assertEqual(runner3.failed, 1)
        self.assertIn("unreadable official repo database", err2.getvalue())
        self.assertEqual(nu_pb.read_text(encoding="utf-8"), nu_orig)
        self.assertEqual(lib32_pb.read_text(encoding="utf-8"), lib32_orig)

    def test_hourly_fast_ring_shadowed_hook_ignores_official_pkgrel(self):
        root = self.root / "fast-shadow"
        pkgbuilds = root / "pkgbuilds"
        (root / "release").mkdir(parents=True)
        (root / "release/shadowed-packages.txt").write_text("browser\nselfwriter\n", encoding="utf-8")

        def make_db(dest: Path, version: str) -> Path:
            with tarfile.open(dest, "w:gz") as tf:
                for name in ("browser", "selfwriter"):
                    desc = f"%NAME%\n{name}\n\n%VERSION%\n{version}\n".encode()
                    info = tarfile.TarInfo(f"{name}-{version}/desc")
                    info.size = len(desc)
                    tf.addfile(info, io.BytesIO(desc))
            return dest

        class FakeFetcher:
            def __init__(self, db_path: Path) -> None:
                self.db_path = db_path

            def file(self, url: str) -> Path:
                return self.db_path

        def run(name: str, db: Path) -> tuple[int, str]:
            err = io.StringIO()
            runner = su.SyncRunner(pkgbuilds, "all", FakeFetcher(db), dict(os.environ))
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                runner.sync_package(name)
            return runner.failed, err.getvalue()

        meta = {"source": "local", "release_ring": "fast", "auto_merge": True}
        recipe = "pkgname={}\npkgver=1.0\npkgrel=3\narch=('x86_64')\nsha256sums=('" + "a" * 64 + "')\n"
        release = json.dumps({"pkgver": "2.0", "sha256sums": {"any": ["b" * 64]}})
        hooks = {
            "browser": f"#!/bin/bash\necho '{release}'\n",
            "selfwriter": "#!/bin/bash\nsed -i -e 's/^pkgver=.*/pkgver=2.0/' -e 's/^pkgrel=.*/pkgrel=1/' PKGBUILD\necho '{}'\n",
        }
        same_db = make_db(root / "same.db", "2.0-2")
        newer_db = make_db(root / "newer.db", "2.1-1")
        for name, hook in hooks.items():
            with self.subTest(name=name):
                orig = recipe.format(name)
                pb = write_pkg(pkgbuilds, name, orig, meta, hook=hook) / "PKGBUILD"
                self.assertEqual(run(name, same_db), (0, ""))
                self.assertEqual(su.read_pkgbuild_scalar(pb, "pkgver"), "2.0")
                self.assertEqual(su.read_pkgbuild_scalar(pb, "pkgrel"), "1")

                pb.write_text(orig, encoding="utf-8")
                failed, err = run(name, newer_db)
                self.assertEqual(failed, 1)
                self.assertIn("behind official 2.1-1", err)
                self.assertEqual(pb.read_text(encoding="utf-8"), orig)


class NetrcTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sync-upstream-http-")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_netrc_scoping_with_real_curl(self):
        with self.assertRaisesRegex(su.SyncError, "control characters"):
            su.setup_github_api_netrc(self.root, {"UPSTREAM_GITHUB_TOKEN": "bad\ntoken"})

        requests_log: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests_log.append(f"{self.headers.get('Host')} {self.headers.get('Authorization') or '-'}")
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://example.com/landed")
                else:
                    self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def hook_curl(env: dict[str, str], *extra: str, stdin_data: str | None = None):
                cmd = [
                    "curl", "--noproxy", "*", "-fsS", "-o", os.devnull,
                    "--connect-to", f"api.github.com:80:127.0.0.1:{port}",
                    "--connect-to", f"example.com:80:127.0.0.1:{port}",
                    *extra,
                ]
                if stdin_data is None:
                    subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, check=True)
                else:
                    subprocess.run(cmd, env=env, input=stdin_data, text=True, check=True)

            none_dir = self.root / "none"
            none_dir.mkdir()
            env_none = {k: v for k, v in os.environ.items() if k != "CURL_HOME"}
            env_none["UPSTREAM_GITHUB_TOKEN"] = ""
            su.setup_github_api_netrc(none_dir, env_none)
            self.assertNotIn("CURL_HOME", env_none)
            self.assertEqual(list(none_dir.iterdir()), [])

            auth_dir = self.root / "auth"
            auth_dir.mkdir(mode=0o700)
            env_auth = {**env_none, "UPSTREAM_GITHUB_TOKEN": "job-token"}
            su.setup_github_api_netrc(auth_dir, env_auth)
            self.assertEqual(env_auth["CURL_HOME"], str(auth_dir))
            self.assertEqual(stat.S_IMODE((auth_dir / "netrc").stat().st_mode), 0o600)

            basic = "Basic " + base64.b64encode(b"x-access-token:job-token").decode()

            hook_curl(env_auth, "http://api.github.com/repos/owner/repo/releases")
            self.assertEqual(requests_log[-1], f"api.github.com {basic}")

            hook_curl(env_auth, "http://example.com/")
            self.assertEqual(requests_log[-1], "example.com -")

            hook_curl(env_auth, "-L", "http://api.github.com/redirect")
            self.assertEqual(requests_log[-2:], [f"api.github.com {basic}", "example.com -"])

            hook_curl(env_auth, "--config", "-", "http://api.github.com/", stdin_data='header = "Authorization: Bearer job-token"\n')
            self.assertEqual(requests_log[-1], "api.github.com Bearer job-token")

            hook_curl(env_none, "http://api.github.com/")
            self.assertEqual(requests_log[-1], "api.github.com -")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


class PackageHookTests(unittest.TestCase):
    def test_package_local_upstream_hook_tests(self):
        for rel in (
            "pkgbuilds/chromium/.omarchy/upstream-test.sh",
            "pkgbuilds/cua-driver-bin/.omarchy/upstream-test.sh",
            "pkgbuilds/flea/.omarchy/upstream-test.sh",
            "pkgbuilds/tmog-bin/.omarchy/upstream-test.sh",
            "pkgbuilds/notion-desktop/.omarchy/upstream-test.sh",
        ):
            with self.subTest(rel):
                res = subprocess.run(["bash", str(ROOT / rel)], text=True, capture_output=True)
                self.assertEqual(res.returncode, 0, f"{rel} failed:\n{res.stdout}\n{res.stderr}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
