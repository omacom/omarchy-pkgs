#!/usr/bin/env python3
"""Offline tests for bin/sync-upstream providers, curl/netrc behavior, orchestration, and hooks."""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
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


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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


class FakeClient(su.NetworkClient):
    def __init__(self, *, releases: str = "[]", checksums: str = "", refs: str = "", npm: str = "{}", debian: str = "", fetch_source_fn=None):
        super().__init__(dict(os.environ))
        self.releases = releases
        self.checksums = checksums
        self.refs = refs
        self.npm = npm
        self.debian = debian
        self.fetch_source_fn = fetch_source_fn or (lambda url, dest: dest.write_text(f"remote fixture for {url}\n", encoding="utf-8"))
        self.checksum_calls = 0
        self.source_calls = 0

    def github_fetch_releases(self, repo: str) -> str:
        return self.releases

    def github_fetch_checksums(self, repo: str, tag: str, asset: str) -> str:
        self.checksum_calls += 1
        return self.checksums

    def git_tags_fetch_refs(self, repo: str) -> str:
        return self.refs

    def npm_fetch_metadata(self, package: str) -> str:
        return self.npm

    def debian_fetch_packages(self, url: str) -> str:
        return self.debian

    def fetch_source(self, url: str, dest: Path) -> None:
        self.source_calls += 1
        self.fetch_source_fn(url, dest)


def run_validate_metadata(pkg_dir: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", 'source "$1/helpers/package-metadata.sh"; validate_package_metadata "$2"', "_", str(ROOT), str(pkg_dir)],
        text=True, capture_output=True,
    )


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sync-upstream-test-")
        self.root = Path(self.tmp.name)
        self.now = dt.datetime(2026, 6, 10, 12, 0, 0, tzinfo=dt.timezone.utc)
        self.young = (self.now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.old2d = (self.now - dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.old3d = (self.now - dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.sum_x19 = "a" * 64
        self.sum_a19 = "b" * 64
        self.sum_x20 = "c" * 64
        self.sum_a20 = "d" * 64

    def tearDown(self):
        self.tmp.cleanup()

    def _github_meta(self, **extra):
        up = {
            "github": "example/tool",
            "checksums": "SHASUMS256.txt",
            "assets": {"x86_64": "tool-{tag}-x64.tar.xz", "aarch64": "tool-v{pkgver}-arm64.tar.xz"},
        }
        up.update(extra)
        return {"source": "local", "min_release_age": "24h", "upstream": up}

    def test_github_release_selection_quarantine_and_bypass(self):
        meta = self._github_meta()
        pkg = write_pkg(self.root, "tool", "pkgver=1.0.0\npkgrel=1\n", meta)
        releases = json.dumps([
            {"tag_name": "v2.0.0", "published_at": self.young, "draft": False, "prerelease": False},
            {"tag_name": "v1.9.9", "published_at": self.old2d, "draft": False, "prerelease": True},
            {"tag_name": "v1.9.8", "published_at": self.old2d, "draft": True, "prerelease": False},
            {"tag_name": "v1.9.0", "published_at": self.old2d, "draft": False, "prerelease": False},
            {"tag_name": "v1.8.0", "published_at": self.old3d, "draft": False, "prerelease": False},
        ])
        checksums = "\n".join([
            f"{self.sum_x19}  ./tool-v1.9.0-x64.tar.xz",
            f"{self.sum_a19}  tool-v1.9.0-arm64.tar.xz",
            f"{self.sum_x20}  *tool-v2.0.0-x64.tar.xz",
            f"{self.sum_a20}  tool-v2.0.0-arm64.tar.xz",
        ])
        client = FakeClient(releases=releases, checksums=checksums)

        out = su.github_upstream_release(pkg, meta, 86400, client, now=self.now)
        self.assertEqual(out["pkgver"], "1.9.0")
        self.assertEqual(out["published_at"], self.old2d)
        self.assertEqual(out["sha256sums"], {"x86_64": [self.sum_x19], "aarch64": [self.sum_a19]})

        out = su.github_upstream_release(pkg, meta, 0, client, now=self.now)
        self.assertEqual(out["pkgver"], "2.0.0")

        with contextlib.redirect_stderr(io.StringIO()):
            out = su.github_upstream_release(pkg, meta, 86400, client, bypass=True, now=self.now)
        self.assertEqual(out["pkgver"], "2.0.0")
        self.assertEqual(out["sha256sums"]["x86_64"], [self.sum_x20])

        latest_meta = self._github_meta(latest_only=True)
        latest_client = FakeClient(
            releases=json.dumps([
                {"tag_name": "v1.9.0", "published_at": self.old2d, "draft": False, "prerelease": False},
                {"tag_name": "v0.4.1-8", "published_at": self.old2d, "draft": False, "prerelease": False},
            ]),
            checksums=f"{self.sum_x19}  ./tool-v1.9.0-x64.tar.xz\n{self.sum_a19}  ./tool-v1.9.0-arm64.tar.xz\n",
        )
        self.assertEqual(su.github_upstream_release(pkg, latest_meta, 0, latest_client, now=self.now)["pkgver"], "1.9.0")

        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(su.github_upstream_release(pkg, meta, 8640000, client, now=self.now), {})

        (pkg / "PKGBUILD").write_text("pkgver=1.9.0\npkgrel=1\n", encoding="utf-8")
        before_calls = client.checksum_calls
        self.assertEqual(su.github_upstream_release(pkg, meta, 86400, client, now=self.now), {})
        self.assertEqual(client.checksum_calls, before_calls)

    def test_github_failure_paths(self):
        meta = self._github_meta()
        pkg = write_pkg(self.root, "tool", "pkgver=1.0.0\npkgrel=1\n", meta)

        cases = [
            ("invalid published_at", json.dumps([{"tag_name": "v1.9.0", "published_at": "not-a-date", "draft": False, "prerelease": False}]), "", "invalid published_at"),
            ("unusable tag", json.dumps([{"tag_name": "release 1.9!", "published_at": self.old2d, "draft": False, "prerelease": False}]), "", "unusable tag"),
            ("missing aarch64 checksum", json.dumps([{"tag_name": "v1.9.0", "published_at": self.old2d, "draft": False, "prerelease": False}]), f"{self.sum_x19}  ./tool-v1.9.0-x64.tar.xz\n", "no valid checksum"),
            ("no stable releases", json.dumps([{"tag_name": "v1.9.0", "published_at": self.old2d, "draft": True, "prerelease": False}]), "", "no stable releases"),
            ("non-array feed", json.dumps({"message": "rate limit"}), "", "not a JSON array"),
        ]
        for label, releases, checksums, msg in cases:
            with self.subTest(label):
                with self.assertRaisesRegex(su.SyncError, msg):
                    su.github_upstream_release(pkg, meta, 86400, FakeClient(releases=releases, checksums=checksums), now=self.now)

    def test_github_digests_and_ordered_assets_with_sources(self):
        meta = {
            "source": "local",
            "upstream": {
                "github": "example/tool",
                "digests": True,
                "assets": {
                    "x86_64": "tool-{pkgver}-1-x86_64.pkg.tar.zst",
                    "aarch64": "tool-{pkgver}-1-aarch64.pkg.tar.zst",
                },
            },
        }
        pkg = write_pkg(self.root, "dig", "pkgver=1.0.0\npkgrel=1\n", meta)
        client = FakeClient(
            releases=json.dumps([{
                "tag_name": "v1.9.0", "published_at": self.old2d, "draft": False, "prerelease": False,
                "assets": [
                    {"name": "tool-1.9.0-1-x86_64.pkg.tar.zst", "digest": f"sha256:{self.sum_x19}"},
                    {"name": "tool-1.9.0-1-aarch64.pkg.tar.zst", "digest": f"sha256:{self.sum_a19}"},
                    {"name": "tool-1.9.0-1-x86_64.rpm", "digest": "sha256:" + "0" * 64},
                ],
            }]),
            checksums="manifest must not be consulted",
        )
        out = su.github_upstream_release(pkg, meta, 0, client, now=self.now)
        self.assertEqual(out["sha256sums"], {"x86_64": [self.sum_x19], "aarch64": [self.sum_a19]})
        self.assertEqual(client.checksum_calls, 0)

        bad_feeds = [
            ("missing digest", [{"name": "tool-1.9.0-1-x86_64.pkg.tar.zst", "digest": f"sha256:{self.sum_x19}"}, {"name": "tool-1.9.0-1-aarch64.pkg.tar.zst"}]),
            ("wrong relnum", [{"name": "tool-1.9.0-1-x86_64.pkg.tar.zst", "digest": f"sha256:{self.sum_x19}"}, {"name": "tool-1.9.0-2-aarch64.pkg.tar.zst", "digest": f"sha256:{self.sum_x19}"}]),
            ("unprefixed digest", [{"name": "tool-1.9.0-1-x86_64.pkg.tar.zst", "digest": self.sum_x19}, {"name": "tool-1.9.0-1-aarch64.pkg.tar.zst", "digest": f"sha256:{self.sum_a19}"}]),
        ]
        for label, assets in bad_feeds:
            with self.subTest(label):
                feed = json.dumps([{"tag_name": "v1.9.0", "published_at": self.old2d, "draft": False, "prerelease": False, "assets": assets}])
                with self.assertRaisesRegex(su.SyncError, "no valid checksum"):
                    su.github_upstream_release(pkg, meta, 0, FakeClient(releases=feed), now=self.now)

        with self.assertRaisesRegex(su.SyncError, "not both"):
            su._validate_github_config({**meta["upstream"], "checksums": "SHASUMS256.txt"})
        with self.assertRaisesRegex(su.SyncError, "true or false"):
            su._validate_github_config({**meta["upstream"], "digests": "true"})

        sig_x, sig_a = "1" * 64, "2" * 64
        multi_meta = {
            "source": "local",
            "upstream": {
                "github": "example/tool",
                "digests": True,
                "assets": {
                    "x86_64": ["tool-{pkgver}-x86_64", "tool-{pkgver}-x86_64.asc"],
                    "aarch64": ["tool-{pkgver}-aarch64", "tool-{pkgver}-aarch64.asc"],
                },
                "sources": {"any": ["https://example.test/tool/{tag}/support.txt"]},
            },
        }
        mpkg = write_pkg(self.root, "multi", "pkgver=1.0.0\npkgrel=1\n", multi_meta)
        mclient = FakeClient(releases=json.dumps([{
            "tag_name": "v1.9.0", "published_at": self.old2d, "draft": False, "prerelease": False,
            "assets": [
                {"name": "tool-1.9.0-x86_64", "digest": f"sha256:{self.sum_x19}"},
                {"name": "tool-1.9.0-x86_64.asc", "digest": f"sha256:{sig_x}"},
                {"name": "tool-1.9.0-aarch64", "digest": f"sha256:{self.sum_a19}"},
                {"name": "tool-1.9.0-aarch64.asc", "digest": f"sha256:{sig_a}"},
            ],
        }]))
        out = su.github_upstream_release(mpkg, multi_meta, 0, mclient, now=self.now)
        expected_support = sha256_bytes(b"remote fixture for https://example.test/tool/v1.9.0/support.txt\n")
        self.assertEqual(out["sha256sums"]["x86_64"], [self.sum_x19, sig_x])
        self.assertEqual(out["sha256sums"]["any"], [expected_support])
        self.assertEqual(run_validate_metadata(mpkg).returncode, 0)

        overlap = json.loads(json.dumps(multi_meta))
        overlap["upstream"]["sources"]["x86_64"] = ["https://example.test/duplicate"]
        with self.assertRaisesRegex(su.SyncError, "same architecture"):
            su._validate_github_config(overlap["upstream"])

    def test_debian_provider_and_e2e_1password(self):
        meta = {
            "source": "local",
            "upstream": {
                "debian": "https://packages.example.test/dists/stable/main/binary-amd64/Packages",
                "package": "example-app",
                "sources": {
                    "x86_64": ["https://downloads.example.test/app-{pkgver}-x64.tar.gz"],
                    "aarch64": ["https://downloads.example.test/app-{pkgver}-arm64.tar.gz"],
                },
            },
        }
        pkg = write_pkg(self.root, "debpkg", 'pkgver=1.0.0\npkgrel=1\nsha256sums_x86_64=("old")\nsha256sums_aarch64=("old")\n', meta)
        index = "Package: unrelated\nMaintainer: Jos\ufffd\nVersion: 99.0.0\n\nPackage: example-app\nVersion: 1.9.0\n\nPackage: example-app\nVersion: 1.10.0\n"
        client = FakeClient(debian=index)
        out = su.debian_upstream_release(pkg, meta, client)
        self.assertEqual(out["pkgver"], "1.10.0")
        self.assertEqual(out["sha256sums"]["x86_64"], [sha256_bytes(b"remote fixture for https://downloads.example.test/app-1.10.0-x64.tar.gz\n")])
        self.assertEqual(out["sha256sums"]["aarch64"], [sha256_bytes(b"remote fixture for https://downloads.example.test/app-1.10.0-arm64.tar.gz\n")])
        self.assertEqual(run_validate_metadata(pkg).returncode, 0)

        (pkg / "PKGBUILD").write_text('pkgver=1.10.0\npkgrel=1\nsha256sums_x86_64=("old")\nsha256sums_aarch64=("old")\n', encoding="utf-8")
        before = client.source_calls
        self.assertEqual(su.debian_upstream_release(pkg, meta, client), {})
        self.assertEqual(client.source_calls, before)

        # End-to-end against checked-in 1password recipe
        e2e_root = self.root / "e2e-1p"
        e2e_root.mkdir()
        subprocess.run(["cp", "-a", str(ROOT / "pkgbuilds/1password"), str(e2e_root / "1password")], check=True)
        (e2e_root / "1password/.omarchy/package.json").write_text(json.dumps({
            "source": "local",
            "upstream": {
                "debian": "https://downloads.1password.com/linux/debian/amd64/dists/stable/main/binary-amd64/Packages",
                "package": "1password",
                "sources": {
                    "x86_64": [
                        "https://downloads.1password.com/linux/tar/stable/x86_64/1password-{pkgver}.x64.tar.gz",
                        "https://downloads.1password.com/linux/tar/stable/x86_64/1password-{pkgver}.x64.tar.gz.sig",
                    ],
                    "aarch64": [
                        "https://downloads.1password.com/linux/tar/stable/aarch64/1password-{pkgver}.arm64.tar.gz",
                        "https://downloads.1password.com/linux/tar/stable/aarch64/1password-{pkgver}.arm64.tar.gz.sig",
                    ],
                },
            },
        }), encoding="utf-8")
        one_pb = e2e_root / "1password/PKGBUILD"
        text = su.watch.replace_scalar(su.watch.replace_scalar(one_pb.read_text(), "pkgver", "8.12.34"), "pkgrel", "2")
        one_pb.write_text(text, encoding="utf-8")
        runner = su.SyncRunner(e2e_root, "all", FakeClient(debian="Package: 1password\nVersion: 8.12.35\n"), None, dict(os.environ))
        with contextlib.redirect_stdout(io.StringIO()):
            runner.sync_package("1password")
        self.assertEqual((runner.updated, runner.failed), (1, 0))
        self.assertEqual(su.read_pkgbuild_scalar(one_pb, "pkgver"), "8.12.35")
        self.assertEqual(su.read_pkgbuild_scalar(one_pb, "pkgrel"), "1")
        x86_src = su.watch.read_recipe(one_pb, "x86_64")["source_x86_64"][0]
        arm_src = su.watch.read_recipe(one_pb, "aarch64")["source_aarch64"][0]
        self.assertEqual(Path(x86_src).name, "1password-8.12.35.x64.tar.gz")
        self.assertEqual(Path(arm_src).name, "1password-8.12.35.arm64.tar.gz")

    def test_git_tags_and_npm_providers(self):
        tag_meta = {
            "source": "local",
            "upstream": {
                "git_tags": "https://example.test/tool.git",
                "tag_pattern": "release/{pkgver}",
                "sources": {"any": ["https://downloads.example.test/tool-{pkgver}.tar.gz", "file:local.patch"]},
            },
        }
        tpkg = write_pkg(self.root, "tagpkg", 'pkgver=1.0.0\npkgrel=4\nsha256sums=("old" "old")\n', tag_meta)
        (tpkg / "local.patch").write_text("local fixture\n", encoding="utf-8")
        refs = "aaaa refs/tags/release/1.9.0\nbbbb refs/tags/release/1.10.0\ncccc refs/tags/not-a-release\n"
        out = su.git_tags_upstream_release(tpkg, tag_meta, FakeClient(refs=refs))
        self.assertEqual(out["pkgver"], "1.10.0")
        self.assertEqual(out["sha256sums"]["any"], [
            sha256_bytes(b"remote fixture for https://downloads.example.test/tool-1.10.0.tar.gz\n"),
            sha256_bytes(b"local fixture\n"),
        ])
        self.assertEqual(run_validate_metadata(tpkg).returncode, 0)

        # Invalid sources fails even when already at latest version
        bad_tag_meta = {"source": "local", "upstream": {"git_tags": "https://example.test/tool.git", "tag_pattern": "release/{pkgver}", "sources": {}}}
        with self.assertRaisesRegex(su.SyncError, "invalid upstream.sources"):
            su.git_tags_upstream_release(tpkg, bad_tag_meta, FakeClient(refs=refs))

        with self.assertRaisesRegex(su.SyncError, "unsafe or missing local file"):
            su.hash_sources(tpkg, {"any": ["file:../escape"]}, "1.10.0", FakeClient())

        npm_meta = {
            "source": "local",
            "upstream": {
                "npm": "@example/tool",
                "dist_tag": "latest",
                "sources": {"any": ["{npm_tarball}", "https://example.test/tool/{pkgver}/notes"]},
            },
        }
        npkg = write_pkg(self.root, "npmpkg", 'pkgver=1.0.0\npkgrel=1\nsha256sums=("old" "old")\n', npm_meta)
        npm_json = json.dumps({
            "dist-tags": {"latest": "2.0.0"},
            "versions": {"2.0.0": {"dist": {"tarball": "https://registry.npmjs.org/@example/tool/-/tool-2.0.0.tgz"}}},
            "time": {"2.0.0": "2024-01-02T03:04:05.000Z"},
        })
        out = su.npm_upstream_release(npkg, npm_meta, FakeClient(npm=npm_json))
        self.assertEqual(out["pkgver"], "2.0.0")
        self.assertEqual(out["published_at"], "2024-01-02T03:04:05.000Z")
        self.assertEqual(out["sha256sums"]["any"], [
            sha256_bytes(b"remote fixture for https://registry.npmjs.org/@example/tool/-/tool-2.0.0.tgz\n"),
            sha256_bytes(b"remote fixture for https://example.test/tool/2.0.0/notes\n"),
        ])
        self.assertEqual(run_validate_metadata(npkg).returncode, 0)

        with self.assertRaisesRegex(su.SyncError, "unusable"):
            su.npm_upstream_release(npkg, npm_meta, FakeClient(npm='["not-an-object"]'))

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
            {"source": "local", "upstream": {"github": "example/tool"}},
            {"source": "local", "upstream": {"github": "example/tool", "checksums": "S", "digests": True, "assets": {"x86_64": "a"}}},
            {"source": "local", "upstream": {"github": "example/tool", "digests": "yes", "assets": {"x86_64": "a"}}},
            {"source": "local", "upstream": {"github": "example/tool", "checksums": False, "digests": True, "assets": {"x86_64": "a"}}},
            {"source": "local", "upstream": {"github": "example/tool", "checksums": "S", "digests": None, "assets": {"x86_64": "a"}}},
            {"source": "local", "upstream": {"github": "example/tool", "digests": False, "assets": {"x86_64": "a"}}},
            {"source": "local", "upstream": {"github": "example/tool", "git_tags": "https://example/tool.git", "checksums": "s", "assets": {"any": "a"}}},
        ]
        for meta in invalid_metas:
            (vpkg / ".omarchy/package.json").write_text(json.dumps(meta), encoding="utf-8")
            res = run_validate_metadata(vpkg)
            self.assertNotEqual(res.returncode, 0, f"expected rejection for {meta}")
            self.assertIn("invalid upstream for val", res.stdout + res.stderr)
        (vpkg / ".omarchy/package.json").write_text(json.dumps({"source": "local", "upstream": {"github": "example/tool", "checksums": "S", "digests": False, "assets": {"x86_64": "a"}}}), encoding="utf-8")
        self.assertEqual(run_validate_metadata(vpkg).returncode, 0)

    def test_commented_array_rewrite_mise_e2e_pkgrel_and_malformed_discovery(self):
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

        e2e = self.root / "e2e-mise"
        e2e.mkdir()
        subprocess.run(["cp", "-a", str(ROOT / "pkgbuilds/mise-bin"), str(e2e / "mise-bin")], check=True)
        (e2e / "mise-bin/.omarchy/package.json").write_text(json.dumps({
            "source": "local",
            "min_release_age": "24h",
            "upstream": {
                "github": "jdx/mise",
                "checksums": "SHASUMS256.txt",
                "assets": {
                    "x86_64": "mise-{tag}-linux-x64.tar.xz",
                    "aarch64": "mise-{tag}-linux-arm64.tar.xz",
                },
            },
        }), encoding="utf-8")
        mise_pb = e2e / "mise-bin/PKGBUILD"
        cur = su.read_pkgbuild_scalar(mise_pb, "pkgver")
        aged, fresh = f"{cur}.90", f"{cur}.91"
        mx, ma = "e" * 64, "f" * 64
        now_utc = dt.datetime.now(dt.timezone.utc)
        mclient = FakeClient(
            releases=json.dumps([
                {"tag_name": f"v{fresh}", "published_at": (now_utc - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), "draft": False, "prerelease": False},
                {"tag_name": f"v{aged}", "published_at": (now_utc - dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"), "draft": False, "prerelease": False},
            ]),
            checksums=f"{mx}  ./mise-v{aged}-linux-x64.tar.xz\n{ma}  ./mise-v{aged}-linux-arm64.tar.xz\n",
        )
        runner = su.SyncRunner(e2e, "all", mclient, None, dict(os.environ))
        with contextlib.redirect_stdout(io.StringIO()):
            runner.sync_package("mise-bin")
        self.assertEqual((runner.updated, runner.failed), (1, 0))
        self.assertEqual(su.read_pkgbuild_scalar(mise_pb, "pkgver"), aged)
        self.assertEqual(su.read_pkgbuild_scalar(mise_pb, "pkgrel"), "1")
        dumped = su.watch.read_recipe(mise_pb, "x86_64")
        self.assertEqual(dumped["sha256sums_x86_64"], [mx])
        self.assertEqual(dumped["sha256sums_aarch64"], [ma])

        write_pkg(e2e, "broken", "pkgver=1.0.0\npkgrel=1\n", {"source": "local", "upstream": False})
        metas, _, _, _ = su.scan_packages(e2e)
        self.assertIn("broken", metas)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            runner.sync_package("broken")
        self.assertEqual(runner.failed, 1)
        self.assertIn("unusable or ambiguous upstream declaration", err.getvalue())

        prev_failed = runner.failed
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            runner.sync_in_lane("../escape")
        self.assertEqual(runner.failed, prev_failed + 1)
        self.assertIn("Invalid package name", err.getvalue())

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

        # Hook receives env vars and advances explicit pkgrel on same pkgver
        env_dump = self.root / "hook-env.txt"
        write_pkg(self.root, "hook-rel", base_pb, {"source": "local", "min_release_age": "1h"}, hook=(
            "#!/bin/bash\n"
            f'printf "%s|%s|%s|%s" "$PACKAGE_NAME" "$MIN_RELEASE_AGE_SECONDS" "$BYPASS_MIN_RELEASE_AGE" "${{CURL_HOME:-}}" > "{env_dump}"\n'
            f'printf \'{{"pkgver":"1.0.0","pkgrel":"2","published_at":"2020-01-01T00:00:00Z","sha256sums":{{"any":["{s_new}"]}}}}\'\n'
        ))
        # Hook with young release held by quarantine backstop
        young = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        write_pkg(self.root, "hook-young", base_pb, {"source": "local", "min_release_age": "24h"}, hook=(
            f'#!/bin/bash\nprintf \'{{"pkgver":"2.0.0","published_at":"{young}","sha256sums":{{"any":["{s_new}"]}}}}\'\n'
        ))
        # Hook missing published_at when min_release_age is set -> refused
        write_pkg(self.root, "hook-nots", base_pb, {"source": "local", "min_release_age": "24h"}, hook=(
            f'#!/bin/bash\nprintf \'{{"pkgver":"2.0.0","sha256sums":{{"any":["{s_new}"]}}}}\'\n'
        ))
        # Hook reporting older version -> refused with warning, untouched
        write_pkg(self.root, "hook-old", base_pb, {"source": "local"}, hook=(
            f'#!/bin/bash\nprintf \'{{"pkgver":"0.9.0","sha256sums":{{"any":["{s_new}"]}}}}\'\n'
        ))
        # Hook reporting invalid JSON and non-zero exit
        write_pkg(self.root, "hook-badjson", base_pb, {"source": "local"}, hook="#!/bin/bash\necho not-json\n")
        write_pkg(self.root, "hook-fail", base_pb, {"source": "local"}, hook="#!/bin/bash\nexit 7\n")
        # sync=false, conflict (provider + hook), and no-upstream
        write_pkg(self.root, "held", base_pb, {"source": "local", "sync": False}, hook="#!/bin/bash\nexit 1\n")
        write_pkg(self.root, "both", base_pb, {"source": "local", "upstream": {"github": "a/b"}}, hook="#!/bin/bash\necho {}\n")
        write_pkg(self.root, "plain", base_pb, {"source": "local"})
        # Watch package where watch.sync raises a TarError -> isolated to that package
        write_pkg(self.root, "watch-err", base_pb, {"source": "local", "upstream": {"watch": {"github": "a/b"}}})

        env = {**os.environ, "CURL_HOME": "/tmp/fake-curl-home", "BYPASS_MIN_RELEASE_AGE": ""}
        runner = su.SyncRunner(self.root, "all", FakeClient(), None, env, specific_mode=True)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            runner.sync_package("hook-rel")
            runner.sync_package("hook-young")
            runner.sync_package("hook-nots")
            runner.sync_package("hook-old")
            runner.sync_package("hook-badjson")
            runner.sync_package("hook-fail")
            runner.sync_package("held")
            runner.sync_package("both")
            runner.sync_package("plain")
            with mock.patch.object(su.watch, "sync", side_effect=tarfile.ReadError("bad tar")):
                runner.sync_package("watch-err")

        self.assertEqual(env_dump.read_text(), "hook-rel|3600||/tmp/fake-curl-home")
        self.assertEqual(su.read_pkgbuild_scalar(self.root / "hook-rel/PKGBUILD", "pkgrel"), "2")
        self.assertEqual(su.read_pkgbuild_scalar(self.root / "hook-young/PKGBUILD", "pkgver"), "1.0.0")
        self.assertEqual(su.read_pkgbuild_scalar(self.root / "hook-old/PKGBUILD", "pkgver"), "1.0.0")
        self.assertEqual((runner.updated, runner.skipped, runner.failed), (1, 3, 6))
        self.assertIn("no usable published_at", err.getvalue())
        self.assertIn("did not report valid JSON", err.getvalue())
        self.assertIn("Upstream hook failed for hook-fail", err.getvalue())
        self.assertIn("both an upstream provider and an upstream.sh hook", err.getvalue())
        self.assertIn("neither an upstream declaration nor .omarchy/upstream.sh", err.getvalue())
        self.assertIn("Upstream watch failed for watch-err", err.getvalue())

    def test_lockstep_rollback_duplicate_args_corrupt_abort_and_intermixed_cli(self):
        # Duplicate args must not overwrite initial snapshot; lockstep restores skewed sibling
        key = "https://example.test/repo.git#main"
        meta = {"source": "local", "upstream": {"watch": {"git_branch": "https://example.test/repo.git", "branch": "main"}}}
        pb_a = write_pkg(self.root, "pair-a", "pkgver=1.0\npkgrel=1\n_commit=aaa\n", meta) / "PKGBUILD"
        pb_b = write_pkg(self.root, "pair-b", "pkgver=1.0\npkgrel=1\n_commit=aaa\n", meta) / "PKGBUILD"
        self.assertEqual(su.expand_siblings(["pair-a", "pair-a"], {"pair-a": key, "pair-b": key}, {key: ["pair-a", "pair-b"]}), ["pair-a", "pair-b"])

        runner = su.SyncRunner(self.root, "all", FakeClient(), None, dict(os.environ), watch_keys={"pair-a": key, "pair-b": key})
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
            runner.sync_in_lane("pair-a")  # duplicate call must keep original snapshot
            runner.sync_in_lane("pair-b")
            runner.enforce_branch_lockstep()
        self.assertEqual(pb_a.read_text(), "pkgver=1.0\npkgrel=1\n_commit=aaa\n")
        self.assertEqual(pb_b.read_text(), "pkgver=1.0\npkgrel=1\n_commit=aaa\n")
        self.assertEqual(runner.updated, 0)
        self.assertGreaterEqual(runner.failed, 2)
        self.assertIn("Lockstep violation", err.getvalue())

        # Corrupt package.json aborts main() before writing any healthy package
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

        # Intermixed --lane arguments work identically to legacy Bash CLI
        intermixed_root = self.root / "intermixed"
        write_pkg(intermixed_root, "rev-a", f"pkgver=1.0.0\npkgrel=1\nsha256sums=('{s_old}')\n", {"source": "local"}, hook="#!/bin/bash\necho {}\n")
        write_pkg(intermixed_root, "auto-b", f"pkgver=1.0.0\npkgrel=1\nsha256sums=('{s_old}')\n", {"source": "local", "auto_merge": True}, hook="#!/bin/bash\nexit 9\n")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"PKGBUILDS_DIR": str(intermixed_root)}), contextlib.redirect_stdout(out):
            rc = su.main(["rev-a", "--lane", "reviewed", "auto-b"])
        self.assertEqual(rc, 0)
        self.assertIn("Skipping auto-b: not in the reviewed lane", out.getvalue())

        # self-test rejects extra args/options
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = su.main(["--lane", "reviewed", "self-test"])
        self.assertEqual(rc, 1)
        self.assertIn("self-test takes no additional", err.getvalue())


class GithubFetchAndNetrcTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sync-upstream-http-")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_stub_curl(self) -> Path:
        bindir = self.root / "bin"
        bindir.mkdir()
        stub = bindir / "curl"
        stub.write_text(
            "#!/bin/bash\n"
            f'printf "%s\\n" "$@" > "{self.root}/args"\n'
            f'cat > "{self.root}/stdin"\n'
            'args=("$@")\n'
            'for ((i=0; i<${#args[@]}; i++)); do\n'
            '  [[ ${args[i]} == -o ]] && printf "%s" "${CURL_BODY:-}" > "${args[i+1]}"\n'
            'done\n'
            'exit "${CURL_STATUS:-0}"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return bindir

    def _assert_retries(self, args: list[str]):
        for flag, val in [("--retry", "3"), ("--retry-max-time", "60"), ("--connect-timeout", "20"), ("--max-time", "30")]:
            idx = args.index(flag)
            self.assertEqual(args[idx + 1], val)

    def test_github_curl_flags_token_and_tempfile_cleanup(self):
        bindir = self._make_stub_curl()
        base_env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}

        client = su.NetworkClient({**base_env, "UPSTREAM_GITHUB_TOKEN": "job-token", "CURL_BODY": '[{"tag_name":"v1"}]'})
        body = client.github_fetch_releases("owner/repo")
        args = (self.root / "args").read_text().splitlines()
        stdin = (self.root / "stdin").read_text()
        self.assertEqual(body, '[{"tag_name":"v1"}]')
        self.assertIn("https://api.github.com/repos/owner/repo/releases?per_page=100", args)
        self.assertIn("--http1.1", args)
        self._assert_retries(args)
        self.assertFalse(any("job-token" in a for a in args))
        self.assertEqual(args[args.index("--config") + 1], "-")
        self.assertEqual(stdin.strip(), 'header = "Authorization: Bearer job-token"')

        anon = su.NetworkClient({**base_env, "UPSTREAM_GITHUB_TOKEN": ""})
        anon.github_fetch_releases("owner/repo")
        args = (self.root / "args").read_text().splitlines()
        self.assertNotIn("--config", args)
        self.assertEqual((self.root / "stdin").read_text(), "")
        self._assert_retries(args)

        client.github_fetch_checksums("owner/repo", "v1.0", "SHA256SUMS")
        args = (self.root / "args").read_text().splitlines()
        self.assertIn("https://github.com/owner/repo/releases/download/v1.0/SHA256SUMS", args)
        self.assertIn("--http1.1", args)
        self.assertIn("--retry-all-errors", args)
        self._assert_retries(args)
        self.assertFalse(any("job-token" in a for a in args))
        self.assertNotIn("job-token", (self.root / "stdin").read_text())

        tmp_dl = self.root / "dl"
        tmp_dl.mkdir()
        failing = su.NetworkClient({**base_env, "TMPDIR": str(tmp_dl), "CURL_BODY": '[{"tag_n', "CURL_STATUS": "28"})
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            failing.github_fetch_releases("owner/repo")
        self.assertEqual(ctx.exception.returncode, 28)
        args = (self.root / "args").read_text().splitlines()
        self.assertTrue(args[args.index("-o") + 1].startswith(str(tmp_dl) + "/"))
        self.assertEqual(list(tmp_dl.iterdir()), [])

        with self.assertRaisesRegex(su.SyncError, "control characters"):
            su.setup_github_api_netrc(self.root, {"UPSTREAM_GITHUB_TOKEN": "bad\ntoken"})

    def test_github_fetch_checksums_retries_618_with_real_curl(self):
        links = [0]

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/link/"):
                    expired = self.path == "/link/1"
                    body = b"jwt:expired" if expired else b"sums"
                    self.send_response(618 if expired else 200, "x")
                else:
                    links[0] += 1
                    body = b""
                    self.send_response(302)
                    self.send_header("Location", f"/link/{links[0]}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            real_curl = shutil.which("curl")
            self.assertIsNotNone(real_curl)
            wrapdir = self.root / "wrap"
            wrapdir.mkdir()
            wrapper = wrapdir / "curl"
            wrapper.write_text(
                "#!/bin/bash\n"
                'args=("$@")\n'
                f'args[-1]="http://127.0.0.1:{port}/${{args[-1]#https://github.com/}}"\n'
                f'exec "{real_curl}" --noproxy "*" "${{args[@]}}"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            client = su.NetworkClient({**os.environ, "PATH": f"{wrapdir}:{os.environ['PATH']}"})
            out = client.github_fetch_checksums("owner/repo", "v1.0", "SHA256SUMS")
            self.assertEqual(out, "sums")
            self.assertEqual(links[0], 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_netrc_scoping_with_real_curl(self):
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
            "pkgbuilds/cua-driver-bin/.omarchy/upstream-test.sh",
            "pkgbuilds/tmog-bin/.omarchy/upstream-test.sh",
            "pkgbuilds/notion-desktop/.omarchy/upstream-test.sh",
        ):
            with self.subTest(rel):
                res = subprocess.run(["bash", str(ROOT / rel)], text=True, capture_output=True)
                self.assertEqual(res.returncode, 0, f"{rel} failed:\n{res.stdout}\n{res.stderr}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
