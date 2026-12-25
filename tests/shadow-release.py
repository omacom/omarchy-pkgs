#!/usr/bin/env python3
"""Tests for bin/shadow-release and the shadow jobs in publish.yml."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import ssl
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin/shadow-release"

_loader = importlib.machinery.SourceFileLoader("shadow_release", str(SCRIPT))
_spec = importlib.util.spec_from_loader("shadow_release", _loader)
MOD = importlib.util.module_from_spec(_spec)
_loader.exec_module(MOD)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_pkg(dest: Path, name: str, ver: str, arch: str = "x86_64") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for fname, content in [
            (".PKGINFO", f"pkgname = {name}\npkgbase = {name}\npkgver = {ver}\npkgdesc = test\nurl = https://omarchy.org\nbuilddate = 1700000000\npackager = Omarchy <pkgs@omarchy.org>\nsize = 12\narch = {arch}\n".encode()),
            (f"usr/share/{name}/hello", f"{name} {ver}\n".encode()),
        ]:
            info = tarfile.TarInfo(fname)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    zst = subprocess.check_output(["zstd", "-q", "-c"], input=buf.getvalue())
    dest.write_bytes(zst)
    return zst


def make_db(entries: dict[str, tuple[str, str]]) -> tuple[bytes, bytes]:
    db_buf, fl_buf = io.BytesIO(), io.BytesIO()
    with tarfile.open(fileobj=db_buf, mode="w") as dtf, tarfile.open(fileobj=fl_buf, mode="w") as ftf:
        for edir, (desc, files) in entries.items():
            for tf, path, body in [(dtf, f"{edir}/desc", desc), (ftf, f"{edir}/desc", desc), (ftf, f"{edir}/files", files)]:
                b = body.encode()
                ti = tarfile.TarInfo(path)
                ti.size = len(b)
                tf.addfile(ti, io.BytesIO(b))
    return (
        subprocess.check_output(["zstd", "-q", "-c"], input=db_buf.getvalue()),
        subprocess.check_output(["zstd", "-q", "-c"], input=fl_buf.getvalue()),
    )


def start_server(dispatch):
    class Handler(http.server.BaseHTTPRequestHandler):
        def _handle(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n) if n else b""
            code, hdrs, out = dispatch(self.command, self.path, self.headers, body)
            self.send_response(code)
            for k, v in hdrs.items():
                self.send_header(k, v)
            if not any(k.lower() == "content-length" for k in hdrs):
                self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_GET = do_POST = do_PUT = do_DELETE = _handle

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def init_git(repo: Path) -> str:
    def g(*a):
        return subprocess.check_output(["git", "-C", str(repo), *a], text=True).strip()

    g("init", "-b", "master")
    g("config", "user.name", "Test")
    g("config", "user.email", "test@omarchy.org")
    (repo / "release").mkdir()
    (repo / "release/owners.json").write_text(json.dumps({
        "version": 2,
        "dirs": [
            {"dir": "foo", "pkgbase": "foo", "arches": ["x86_64"], "names": ["foo"]},
            {"dir": "bar", "pkgbase": "bar", "arches": ["x86_64", "aarch64"], "names": ["bar"]},
        ],
    }))
    for d in ("foo", "bar"):
        (repo / "pkgbuilds" / d).mkdir(parents=True)
        (repo / "pkgbuilds" / d / "PKGBUILD").write_text(f"pkgname={d}\npkgver=1.0\npkgrel=1\n")
    g("add", ".")
    g("commit", "-m", "init")
    return g("rev-parse", "HEAD")


class ShadowReleaseTests(unittest.TestCase):
    def test_prepare_gen1_unchanged_and_gen2(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            sha1 = init_git(repo)

            live_db, live_files = make_db({
                "foo-1.0-1": ("%FILENAME%\nfoo-1.0-1-x86_64.pkg.tar.zst\n\n%NAME%\nfoo\n\n%VERSION%\n1.0-1\n\n%PGPSIG%\nSIG==\n\n", "%FILES%\nusr/share/foo/hello\n\n"),
                "bar-1.0-1": ("%FILENAME%\nbar-1.0-1-x86_64.pkg.tar.zst\n\n%NAME%\nbar\n\n%VERSION%\n1.0-1\n\n%PGPSIG%\nSIG==\n\n", "%FILES%\nusr/share/bar/hello\n\n"),
                "unowned-1.0-1": ("%FILENAME%\nunowned-1.0-1-x86_64.pkg.tar.zst\n\n%NAME%\nunowned\n\n%VERSION%\n1.0-1\n\n", "%FILES%\nusr/bin/u\n\n"),
            })

            # Commit with non-build edit only (foo/test.sh) -> skipped with need_x86_64=false
            (repo / "pkgbuilds/foo/test.sh").write_text("#!/bin/bash\nexit 0\n")
            subprocess.check_call(["git", "-C", str(repo), "add", "."], stdout=subprocess.DEVNULL)
            subprocess.check_call(["git", "-C", str(repo), "commit", "-m", "add foo test"], stdout=subprocess.DEVNULL)
            sha_meta = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

            # Commit bumping bar while foo also has a PKGBUILD comment edit (static version still 1.0-1)
            (repo / "pkgbuilds/foo/PKGBUILD").write_text("pkgname=foo\npkgver=1.0\npkgrel=1\n# comment\n")
            (repo / "pkgbuilds/bar/PKGBUILD").write_text("pkgname=bar\npkgver=2.0\npkgrel=1\n")
            subprocess.check_call(["git", "-C", str(repo), "commit", "-am", "bump bar"], stdout=subprocess.DEVNULL)
            sha2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            bar_tree = subprocess.check_output(["git", "-C", str(repo), "rev-parse", f"{sha2}:pkgbuilds/bar"], text=True).strip()

            bar2_bytes = make_pkg(root / "bar-2.0-1-x86_64.pkg.tar.zst", "bar", "2.0-1")
            bar2_idx = json.dumps({
                "package": "bar", "arch": "x86_64", "tree": bar_tree,
                "packages": [{"file": "bar-2.0-1-x86_64.pkg.tar.zst", "sha256": sha256_bytes(bar2_bytes), "size": len(bar2_bytes)}],
            }).encode()

            state: dict[str, bytes | None] = {"ptr": None, "manifest": None, "sig": None, "db": None, "files": None}

            def dispatch(method, path, headers, body):
                p = urllib.parse.urlsplit(path).path
                if p == "/shadow/edge/x86_64/current.json":
                    return (200, {}, state["ptr"]) if state["ptr"] else (404, {}, b"404")
                if p == "/shadow/edge/x86_64/manifest.json":
                    return 200, {}, state["manifest"]
                if p == "/shadow/edge/x86_64/manifest.sig":
                    return 200, {}, state["sig"]
                if p == f"/shadow/edge/x86_64/{MOD.DB_NAME}":
                    return 200, {}, state["db"]
                if p == f"/shadow/edge/x86_64/{MOD.FILES_NAME}":
                    return 200, {}, state["files"]
                if p == f"/live/edge/x86_64/{MOD.DB_NAME}":
                    return 200, {}, live_db
                if p == f"/live/edge/x86_64/{MOD.FILES_NAME}":
                    return 200, {}, live_files
                if p == "/api/repos/omacom/omarchy-pkgs/actions/runs/99/artifacts":
                    all_arts = [
                        {"id": 501, "name": f"index-bar-x86_64-{bar_tree}.json", "expired": False, "workflow_run": {"id": 99}},
                        {"id": 502, "name": "bar-2.0-1-x86_64.pkg.tar.zst", "expired": False},
                    ]
                    name = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get("name", [""])[0]
                    matched = [a for a in all_arts if not name or a["name"] == name]
                    return 200, {}, json.dumps({"total_count": len(matched), "artifacts": matched}).encode()
                if p in ("/api/repos/omacom/omarchy-pkgs/actions/artifacts", "/api/repos/omacom/omarchy-pkgs/actions/runs/88/artifacts"):
                    return 200, {}, b'{"artifacts":[]}'
                if p == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/501/zip":
                    return 302, {"Location": f"{base}/blob/501"}, b""
                if p == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/502/zip":
                    return 302, {"Location": f"{base}/blob/502"}, b""
                if p == "/blob/501":
                    return 200, {}, bar2_idx
                if p == "/blob/502":
                    return 200, {}, bar2_bytes
                return 404, {}, b"not found"

            srv, base = start_server(dispatch)
            orig_cwd, orig_api, orig_env = os.getcwd(), MOD.GITHUB_API, {k: os.environ.get(k) for k in ("GH_TOKEN", "GITHUB_OUTPUT")}
            try:
                os.chdir(repo)
                MOD.GITHUB_API = f"{base}/api"
                gh_out = root / "gh_out"
                os.environ.update({"GH_TOKEN": "tok", "GITHUB_OUTPUT": str(gh_out)})

                # Gen 1: filters unowned + strips %PGPSIG%
                out1 = root / "gen1"
                self.assertEqual(MOD.main(["prepare", "--arch", "x86_64", "--repo-url", f"{base}/shadow", "--live-url", f"{base}/live", "--repo", "omacom/omarchy-pkgs", "--sha", sha1, "--run-id", "99", "--out", str(out1)]), 0)
                db1 = (out1 / "db" / MOD.DB_NAME).read_bytes()
                fl1 = (out1 / "db" / MOD.FILES_NAME).read_bytes()
                raw_db1 = subprocess.check_output(["zstd", "-d", "-q", "-c"], input=db1)
                with tarfile.open(fileobj=io.BytesIO(raw_db1), mode="r:") as tf:
                    names = sorted(tf.getnames())
                    self.assertIn("foo-1.0-1/desc", names)
                    self.assertNotIn("unowned-1.0-1/desc", names)
                    self.assertNotIn(b"%PGPSIG%", tf.extractfile("foo-1.0-1/desc").read())

                # Seed Gen 1 into shadow repo
                m1 = json.dumps({
                    "generation": 1, "released_sha": sha1,
                    "objects": [
                        {"name": MOD.DB_NAME, "kind": "database", "sha256": sha256_bytes(db1), "size": len(db1)},
                        {"name": MOD.FILES_NAME, "kind": "database", "sha256": sha256_bytes(fl1), "size": len(fl1)},
                    ],
                }).encode()
                state.update({"ptr": json.dumps({"manifest_sha256": sha256_bytes(m1)}).encode(), "manifest": m1, "sig": b"SIG1", "db": db1, "files": fl1})

                # Non-build-only change (foo/test.sh) skips without error
                gh_out.write_text("")
                self.assertEqual(MOD.main(["prepare", "--arch", "x86_64", "--repo-url", f"{base}/shadow", "--live-url", f"{base}/live", "--repo", "omacom/omarchy-pkgs", "--sha", sha_meta, "--run-id", "99", "--out", str(root / "meta")]), 0)
                self.assertIn("need_x86_64=false", gh_out.read_text())

                # Missing discovery: bar lacks a valid artifact on run 88 (reported),
                # foo is unchanged (skipped), aarch64 is 404 (skipped); run 99 has bar (empty).
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(MOD.main(["missing", "--repo-url", f"{base}/shadow", "--repo", "omacom/omarchy-pkgs", "--sha", sha2, "--run-id", "88"]), 0)
                self.assertEqual(buf.getvalue(), "bar\tx86_64\n")
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(MOD.main(["missing", "--repo-url", f"{base}/shadow", "--repo", "omacom/omarchy-pkgs", "--sha", sha2, "--run-id", "99"]), 0)
                self.assertEqual(buf.getvalue(), "")

                # Gen 2: updates bar via real repo-add and marks foo unchanged
                out2 = root / "gen2"
                self.assertEqual(MOD.main(["prepare", "--arch", "x86_64", "--repo-url", f"{base}/shadow", "--live-url", f"{base}/live", "--repo", "omacom/omarchy-pkgs", "--sha", sha2, "--run-id", "99", "--out", str(out2)]), 0)
                req2 = json.loads((out2 / "request.json").read_text())
                self.assertEqual(req2["packages"], [{"artifact_id": 501}])
                self.assertEqual(req2["unchanged"], ["foo"])
                self.assertIn("previous", req2)
                self.assertTrue((out2 / "db/previous" / MOD.DB_NAME).is_file())
                self.assertEqual(json.loads((out2 / "sources.json").read_text()), {"bar-2.0-1-x86_64.pkg.tar.zst": 502})
                raw_db2 = subprocess.check_output(["zstd", "-d", "-q", "-c", str(out2 / "db" / MOD.DB_NAME)])
                with tarfile.open(fileobj=io.BytesIO(raw_db2), mode="r:") as tf:
                    self.assertIn("bar-2.0-1/desc", tf.getnames())
            finally:
                srv.shutdown()
                srv.server_close()
                os.chdir(orig_cwd)
                MOD.GITHUB_API = orig_api
                for k, v in orig_env.items():
                    os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_filter_live_db_skips_stale_debug_orphans(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            live_db, live_files = root / "live.db.tar.zst", root / "live.files.tar.zst"
            def entry(name, base, ver):
                return (f"%FILENAME%\n{name}-{ver}-x86_64.pkg.tar.zst\n\n%NAME%\n{name}\n\n%BASE%\n{base}\n\n%VERSION%\n{ver}\n\n", "%FILES%\nusr/bin/x\n\n")
            db_bytes, fl_bytes = make_db({
                "foo-2.0-1": entry("foo", "foo", "2.0-1"),
                "foo-debug-1.0-1": entry("foo-debug", "foo", "1.0-1"),
                "bar-1.0-1": entry("bar", "bar", "1.0-1"),
                "bar-debug-1.0-1": entry("bar-debug", "bar", "1.0-1"),
                "baz-debug-1.0-1": entry("baz-debug", "baz", "1.0-1"),
                "qux-debug-1.0-1": entry("qux-debug", "qux", "1.0-1"),
            })
            live_db.write_bytes(db_bytes)
            live_files.write_bytes(fl_bytes)
            owners = {
                "foo": {"dir": "foo", "pkgbase": "foo", "arches": ["x86_64"], "names": ["foo"]},
                "bar": {"dir": "bar", "pkgbase": "bar", "arches": ["x86_64"], "names": ["bar"]},
                "baz": {"dir": "baz", "pkgbase": "baz", "arches": ["x86_64"], "names": ["baz"]},
                "qux": {"dir": "qux", "pkgbase": "qux", "arches": ["x86_64"], "names": ["qux-debug"]},
            }
            db_dir, files_dir = root / "db", root / "files"
            kept = MOD.filter_live_db(live_db, live_files, owners, set(owners), "x86_64", db_dir, files_dir)
            self.assertEqual(kept, 4)
            for present in ("foo-2.0-1", "bar-1.0-1", "bar-debug-1.0-1", "qux-debug-1.0-1"):
                self.assertTrue((db_dir / present / "desc").is_file(), present)
            for absent in ("foo-debug-1.0-1", "baz-debug-1.0-1"):
                self.assertFalse((db_dir / absent).exists(), absent)

            bad_db, bad_fl = root / "bad.db.tar.zst", root / "bad.files.tar.zst"
            b_db, b_fl = make_db({"foo-1.0-1": ("%NAME%\nfoo\n\n", "%FILES%\n\n")})
            bad_db.write_bytes(b_db)
            bad_fl.write_bytes(b_fl)
            with self.assertRaisesRegex(ValueError, "no %VERSION%"):
                MOD.filter_live_db(bad_db, bad_fl, owners, {"foo"}, "x86_64", root / "db2", root / "fl2")

    def test_find_index_reused_pr_earlier_publish_and_any_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            sha = init_git(repo)
            tree = subprocess.check_output(["git", "-C", str(repo), "rev-parse", f"{sha}:pkgbuilds/bar"], text=True).strip()
            c1, c2 = "a" * 40, "b" * 40
            scenario = {"mode": "compiled_x86", "tamper_root": False, "tamper_pkg_tree": False}

            def dispatch(method, path, headers, body):
                p = urllib.parse.urlsplit(path).path
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                if p.endswith("/runs/10/artifacts"):
                    all_arts = (
                        [{"id": 702, "name": f"index-bar-x86_64-{tree}.json", "expired": False, "workflow_run": {"id": 10}}]
                        if scenario["mode"] in ("compiled_x86", "any_x86")
                        else []
                    )
                    name = q.get("name", [""])[0]
                    matched = [a for a in all_arts if not name or a["name"] == name]
                    return 200, {}, json.dumps({"total_count": len(matched), "artifacts": matched}).encode()
                if p.endswith("/actions/artifacts"):
                    name = q.get("name", [""])[0]
                    if scenario["mode"] == "reused_pr" and name in (
                        f"index-bar-aarch64-{tree}.json",
                        f"index-fwupd-efi-omarchy-signed-x86_64-{tree}.json",
                        f"index-linux-omarchy-eevdf-x86_64-{tree}.json",
                        f"index-linux-omarchy-muqss-x86_64-{tree}.json",
                    ):
                        return 200, {}, json.dumps({"artifacts": [{"id": 703, "name": name, "expired": False, "created_at": "2026-12-01T00:00:00Z", "workflow_run": {"id": 20}}]}).encode()
                    if scenario["mode"] == "earlier_publish" and name == f"index-bar-aarch64-{tree}.json":
                        return 200, {}, json.dumps({"artifacts": [
                            {"id": 703, "name": name, "expired": False, "created_at": "2026-12-01T00:00:00Z", "workflow_run": {"id": 20}},
                            {"id": 704, "name": name, "expired": False, "created_at": "2026-12-01T00:05:00Z", "workflow_run": {"id": 30}},
                        ]}).encode()
                    return 200, {}, b'{"artifacts":[]}'
                if p.endswith("/actions/runs/20"):
                    return 200, {}, json.dumps({"path": MOD.BUILD_PR_WORKFLOW, "event": "pull_request", "status": "completed", "conclusion": "failure", "head_sha": c1, "head_branch": "pr", "repository": {"id": 1}, "head_repository": {"id": 1, "owner": {"login": "omacom"}}}).encode()
                if p.endswith("/actions/runs/30"):
                    return 200, {}, json.dumps({"path": MOD.PUBLISH_WORKFLOW, "event": "push", "status": "completed", "conclusion": "success", "head_sha": sha, "head_branch": "master", "repository": {"id": 1}, "head_repository": {"id": 1, "owner": {"login": "omacom"}}}).encode()
                if p.endswith("/pulls"):
                    return 200, {}, json.dumps([{"base": {"ref": "master"}, "merged_at": "2026-12-01T00:00:00Z", "merge_commit_sha": sha, "head": {"sha": c2, "repo": {"id": 1}}}]).encode()
                if f"/compare/{c1}...{c2}" in p:
                    return 200, {}, json.dumps({"status": "ahead"}).encode()
                if p.endswith(f"/git/trees/{c1}"):
                    gh_sha = "evil" if scenario["tamper_root"] else "clean"
                    return 200, {}, json.dumps({"truncated": False, "tree": [{"path": ".github", "mode": "040000", "type": "tree", "sha": gh_sha}, {"path": "pkgbuilds", "mode": "040000", "type": "tree", "sha": "p1"}]}).encode()
                if p.endswith(f"/git/trees/{c2}"):
                    return 200, {}, json.dumps({"truncated": False, "tree": [{"path": ".github", "mode": "040000", "type": "tree", "sha": "clean"}, {"path": "pkgbuilds", "mode": "040000", "type": "tree", "sha": "p2"}]}).encode()
                if p.endswith(f"/git/trees/{c2}%3Apkgbuilds"):
                    bar_sha = "f" * 40 if scenario["tamper_pkg_tree"] else tree
                    return 200, {}, json.dumps({"truncated": False, "tree": [{"path": "bar", "mode": "040000", "type": "tree", "sha": bar_sha}, {"path": "fwupd-efi-omarchy-signed", "mode": "040000", "type": "tree", "sha": tree}, {"path": "linux-omarchy-eevdf", "mode": "040000", "type": "tree", "sha": tree}, {"path": "linux-omarchy-muqss", "mode": "040000", "type": "tree", "sha": tree}]}).encode()
                if "/artifacts/70" in p and p.endswith("/zip"):
                    aid = p.split("/")[-2]
                    return 302, {"Location": f"{base}/blob/{aid}"}, b""
                if p in ("/blob/703", "/blob/704"):
                    return 200, {}, json.dumps({"packages": [{"file": "bar-1.0-1-aarch64.pkg.tar.zst"}]}).encode()
                if p == "/blob/702":
                    fname = "bar-1.0-1-any.pkg.tar.zst" if scenario["mode"] == "any_x86" else "bar-1.0-1-x86_64.pkg.tar.zst"
                    return 200, {}, json.dumps({"packages": [{"file": fname}]}).encode()
                return 404, {}, b"404"

            srv, base = start_server(dispatch)
            orig_cwd, orig_api = os.getcwd(), MOD.GITHUB_API
            try:
                os.chdir(repo)
                MOD.GITHUB_API = f"{base}/api"
                with self.assertRaisesRegex(RuntimeError, rf"no valid build index artifact for bar \(aarch64, tree {tree}\)"):
                    MOD.find_index_artifact("omacom/omarchy-pkgs", "tok", 10, sha, "bar", "aarch64", tree)
                scenario["mode"] = "any_x86"
                art, _ = MOD.find_index_artifact("omacom/omarchy-pkgs", "tok", 10, sha, "bar", "aarch64", tree)
                self.assertEqual(art["id"], 702)
                scenario["mode"] = "reused_pr"
                art, _ = MOD.find_index_artifact("omacom/omarchy-pkgs", "tok", 10, sha, "bar", "aarch64", tree)
                self.assertEqual(art["id"], 703)
                scenario["tamper_root"] = True
                with self.assertRaisesRegex(RuntimeError, rf"no valid build index artifact for bar \(aarch64, tree {tree}\)"):
                    MOD.find_index_artifact("omacom/omarchy-pkgs", "tok", 10, sha, "bar", "aarch64", tree)
                scenario["tamper_root"] = False
                scenario["tamper_pkg_tree"] = True
                with self.assertRaisesRegex(RuntimeError, rf"no valid build index artifact for bar \(aarch64, tree {tree}\)"):
                    MOD.find_index_artifact("omacom/omarchy-pkgs", "tok", 10, sha, "bar", "aarch64", tree)
                scenario["tamper_pkg_tree"] = False
                scenario["mode"] = "earlier_publish"
                art, _ = MOD.find_index_artifact("omacom/omarchy-pkgs", "tok", 10, sha, "bar", "aarch64", tree)
                self.assertEqual(art["id"], 704)

                # EFI targets never fall back to unsigned build-pr.yml artifacts.
                scenario["mode"] = "reused_pr"
                for efi_pkg in ("fwupd-efi-omarchy-signed", "linux-omarchy-eevdf", "linux-omarchy-muqss"):
                    with self.assertRaisesRegex(RuntimeError, rf"no valid build index artifact for {efi_pkg} \(x86_64, tree {tree}\)"):
                        MOD.find_index_artifact("omacom/omarchy-pkgs", "tok", 10, sha, efi_pkg, "x86_64", tree)
                # Static PKGBUILD parser rejects indirect shell mutations and split overrides.
                self.assertEqual(MOD.static_pkgbuild_version("pkgname=foo\npkgver=1.0\npkgrel=1\npackage() {\n  true\n}\n"), "1.0-1")
                for bad in (
                    "pkgname=foo\npkgver=1.0\npkgrel=1\nprintf -v pkgrel '%s' 2\n",
                    "pkgname=foo\npkgver=1.0\npkgrel=1\n_x=${pkgrel:=2}\n",
                    "pkgname=foo\npkgver=1.0\npkgrel=1\n_x=${pkgname:pkgrel++:1}\n",
                    "pkgname=foo\npkgver=1.0\npkgrel=1\n_x=([pkgrel=2]=1)\n",
                    "pkgname=foo\npkgver=1.0\npkgrel=1\npackage_foo() {\n  pkgrel=2\n}\n",
                ):
                    self.assertIsNone(MOD.static_pkgbuild_version(bad))
            finally:
                srv.shutdown()
                srv.server_close()
                os.chdir(orig_cwd)
                MOD.GITHUB_API = orig_api

    def test_sign_deliver_abort_and_409_handling(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prep_dir, rel_dir, db_dir = root / "prep", root / "rel", root / "db"
            prep_dir.mkdir()
            db_dir.mkdir()
            db_bytes, pkg_live, pkg_art, sig_bytes, epoch_sig_bytes = b"DB", b"LIVEPKG", b"ARTPKG", b"SIG", b"EPOCHSIG"
            (db_dir / MOD.DB_NAME).write_bytes(db_bytes)
            (prep_dir / "request.json").write_text(json.dumps({"channel": "edge", "arch": "x86_64", "operation": "publish", "database": {"artifact_id": 0}}))
            (prep_dir / "sources.json").write_text(json.dumps({"art-1-1-x86_64.pkg.tar.zst": 808}))

            manifest_bytes = json.dumps({
                "channel": "edge", "arch": "x86_64", "generation": 1,
                "objects": [
                    {"name": MOD.DB_NAME, "kind": "database", "sha256": sha256_bytes(db_bytes), "size": len(db_bytes)},
                    {"name": "live-1-1-x86_64.pkg.tar.zst", "kind": "package", "sha256": sha256_bytes(pkg_live), "size": len(pkg_live)},
                    {"name": "art-1-1-x86_64.pkg.tar.zst", "kind": "package", "sha256": sha256_bytes(pkg_art), "size": len(pkg_art)},
                    {"name": "live-1-1-x86_64.pkg.tar.zst.sig", "kind": "signature", "sha256": sha256_bytes(sig_bytes), "size": len(sig_bytes)},
                    {"name": "asdcontrol-1:0.6.0-3-x86_64.pkg.tar.zst.sig", "kind": "signature", "sha256": sha256_bytes(epoch_sig_bytes), "size": len(epoch_sig_bytes)},
                ],
            }).encode()

            mode = {"sign": "409", "publish": "ok", "corrupt_art": True}
            events = {"aborts": 0, "uploaded": set()}

            def dispatch(method, path, headers, body):
                p = urllib.parse.urlsplit(path).path
                if p == "/oidc":
                    aud = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get("audience", [""])[0]
                    return 200, {}, json.dumps({"value": f"jwt:{aud}"}).encode()
                if p == "/signer/v1/release":
                    if mode["sign"] == "409":
                        return 409, {}, b'{"error":"superseded"}'
                    return 200, {}, json.dumps({
                        "manifest": base64.b64encode(manifest_bytes).decode(),
                        "signature": base64.b64encode(b"MSIG").decode(),
                        "signatures": {
                            "live-1-1-x86_64.pkg.tar.zst.sig": base64.b64encode(sig_bytes).decode(),
                            "asdcontrol-1:0.6.0-3-x86_64.pkg.tar.zst.sig": base64.b64encode(epoch_sig_bytes).decode(),
                        },
                        "generation": 1, "receipt_id": "r1", "policy": "2026-12-04.2",
                    }).encode()
                if p == "/live/edge/x86_64/live-1-1-x86_64.pkg.tar.zst":
                    return 200, {}, pkg_live
                if p == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/808/zip":
                    return 302, {"Location": f"{base}/blob/808"}, b""
                if p == "/blob/808":
                    return 200, {}, b"CORRUPT" if mode["corrupt_art"] else pkg_art
                if p.startswith("/intake/v1/objects/"):
                    parts = p.removeprefix("/intake/v1/objects/").split("/")
                    if method == "POST" and len(parts) == 2:
                        if parts[0] == sha256_bytes(db_bytes):
                            return 200, {}, b'{"status":"exists"}'
                        return 201, {}, json.dumps({"upload": "u1", "upload_id": "id1", "part_size": 4, "parts": (int(parts[1]) + 3) // 4}).encode()
                    if method == "PUT" and len(parts) == 4:
                        return 200, {}, json.dumps({"etag": f"e{parts[3]}"}).encode()
                    if method == "POST" and len(parts) == 3:
                        events["uploaded"].add(parts[0])
                        return 200, {}, b'{"status":"uploaded"}'
                    if method == "DELETE" and len(parts) == 3:
                        events["aborts"] += 1
                        return 204, {}, b""
                if p == "/publish/v1/publish":
                    if mode["publish"] == "ok":
                        return 200, {}, b'{"status":"published","generation":1}'
                    if mode["publish"] == "stale":
                        return 409, {}, b'{"error":"stale: current generation is 2"}'
                    return 409, {}, b'{"error":"object conflict"}'
                return 404, {}, b"404"

            srv, base = start_server(dispatch)
            orig_api = MOD.GITHUB_API
            orig_env = {k: os.environ.get(k) for k in ("GH_TOKEN", "GITHUB_OUTPUT", "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")}
            try:
                MOD.GITHUB_API = f"{base}/api"
                gh_out = root / "gh_out"
                os.environ.update({
                    "GH_TOKEN": "tok", "GITHUB_OUTPUT": str(gh_out),
                    "ACTIONS_ID_TOKEN_REQUEST_URL": f"{base}/oidc", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "rtok",
                })
                sign_out = io.StringIO()
                with contextlib.redirect_stdout(sign_out):
                    self.assertEqual(MOD.main(["sign", "--signer-url", f"{base}/signer/v1/release", "--request", str(prep_dir / "request.json"), "--database-artifact-id", "12", "--out", str(rel_dir)]), 0)
                self.assertIn("::notice::shadow sign edge/x86_64 superseded", sign_out.getvalue())
                self.assertIn("signed_x86_64=false", gh_out.read_text())

                mode["sign"] = "200"
                gh_out.write_text("")
                self.assertEqual(MOD.main(["sign", "--signer-url", f"{base}/signer/v1/release", "--request", str(prep_dir / "request.json"), "--database-artifact-id", "12", "--out", str(rel_dir)]), 0)
                self.assertIn("signed_x86_64=true", gh_out.read_text())
                # actions/upload-artifact rejects colons; rel_dir must hold only fixed ASCII filenames.
                rel_files = sorted(str(f.relative_to(rel_dir)) for f in rel_dir.rglob("*") if f.is_file())
                self.assertEqual(rel_files, ["envelope.json", "manifest.json", "manifest.sig", "signatures.json", "sources.json"])

                deliver_args = ["deliver", "--intake-url", f"{base}/intake", "--publish-url", f"{base}/publish", "--live-url", f"{base}/live", "--repo", "omacom/omarchy-pkgs", "--release-dir", str(rel_dir), "--db-dir", str(db_dir)]
                with self.assertRaisesRegex(RuntimeError, r"art-1-1-x86_64\.pkg\.tar\.zst: source stream exceeded 6 bytes"):
                    MOD.main(deliver_args)
                self.assertGreaterEqual(events["aborts"], 1)

                mode["corrupt_art"] = False
                self.assertEqual(MOD.main(deliver_args), 0)
                self.assertEqual(events["uploaded"], {sha256_bytes(pkg_live), sha256_bytes(pkg_art), sha256_bytes(sig_bytes), sha256_bytes(epoch_sig_bytes)})

                mode["publish"] = "stale"
                stale_out = io.StringIO()
                with contextlib.redirect_stdout(stale_out):
                    self.assertEqual(MOD.main(deliver_args), 0)
                self.assertIn("::notice::shadow publish edge/x86_64 stale", stale_out.getvalue())
                mode["publish"] = "conflict"
                with self.assertRaisesRegex(RuntimeError, r'publish HTTP 409: \{"error":"object conflict"\}'):
                    MOD.main(deliver_args)
            finally:
                srv.shutdown()
                srv.server_close()
                MOD.GITHUB_API = orig_api
                for k, v in orig_env.items():
                    os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def test_publish_workflow_shadow_isolation_and_efi_upload(self):
        wf = yaml.safe_load((ROOT / ".github/workflows/publish.yml").read_text())
        jobs = wf["jobs"]
        for name in ("shadow-rebuild", "database", "release", "courier"):
            self.assertTrue(jobs[name]["continue-on-error"])
            self.assertNotIn(name, jobs["result"]["needs"])
            self.assertNotIn(name, jobs["publish"]["needs"])

        # Publish uploads EFI-repacked and module-signed packages using trusted $/ action refs
        pub_steps = jobs["publish"]["steps"]
        repack_uploads = [s for s in pub_steps if s.get("uses") == "$/.github/actions/upload-packages"]
        self.assertEqual({(s["with"]["dir"], s["with"]["arch"]) for s in repack_uploads}, {
            ("linux-omarchy", "x86_64"),
            ("linux-omarchy-eevdf", "x86_64"),
            ("linux-omarchy-muqss", "x86_64"),
            ("linux-omarchy-efi-signed", "aarch64"),
            ("systemd-boot-omarchy-signed", "x86_64"),
            ("systemd-boot-omarchy-signed", "aarch64"),
            ("fwupd-efi-omarchy-signed", "x86_64"),
            ("fwupd-efi-omarchy-signed", "aarch64"),
            ("linux-omarchy-modules", "x86_64"),
            ("linux-omarchy-aarch64-modules", "aarch64"),
            ("linux-omarchy-eevdf-modules", "x86_64"),
            ("linux-omarchy-muqss-modules", "x86_64"),
        })
        self.assertFalse(any(str(s.get("uses", "")).startswith("./") for j in jobs.values() for s in j.get("steps", [])))

        sreb = jobs["shadow-rebuild"]
        self.assertIn("shadow-rebuild", jobs["database"]["needs"])
        self.assertTrue(any(s.get("uses") == "$/.github/actions/upload-packages" for s in sreb["steps"]))
        self.assertNotIn("packages.tar", yaml.safe_dump(sreb))
        sreb_build = next(s for s in sreb["steps"] if s.get("id") == "build")
        self.assertEqual(sreb_build["env"].get("OMARCHY_FORCE_BUILD"), "true")
        self.assertNotIn("OMARCHY_PUBLISHED_REPO_URL", sreb_build["env"])
        self.assertNotIn("SHADOW_REBUILD_JSON", sreb_build["env"])
        self.assertIn('if [[ "$PACKAGE" == "omarchy" ]]; then', sreb_build["run"])
        list_step = next(s for s in jobs["changes"]["steps"] if s.get("id") == "list")
        self.assertIn("bin/shadow-release missing", list_step["run"])

        db_job, rel_job, cour_job = jobs["database"], jobs["release"], jobs["courier"]
        self.assertNotIn("environment", db_job)
        self.assertNotIn("id-token", db_job["permissions"])
        self.assertIn("uploaded", db_job["outputs"])
        self.assertIn("@sha256:", db_job["env"]["ARCH_IMAGE"])
        for arch in ("x86_64", "aarch64"):
            prep_step = next(s for s in db_job["steps"] if s.get("id") == f"prep_{arch}")
            self.assertTrue(prep_step["continue-on-error"])
            db_step = next(s for s in db_job["steps"] if s.get("id") == f"db_{arch}")
            self.assertIn(f"steps.prep_{arch}.outcome == 'success'", db_step["if"])
            self.assertNotIn("cancelled()", db_step["if"])
            self.assertIn(f"steps.db_{arch}.outcome == 'success'", db_job["outputs"][f"need_{arch}"])
        upload_step = next(s for s in db_job["steps"] if s.get("id") == "upload_prep")
        self.assertNotIn("cancelled()", upload_step["if"])
        self.assertIn("steps.db_x86_64.outcome == 'success'", upload_step["if"])
        self.assertIn("steps.db_aarch64.outcome == 'success'", upload_step["if"])
        check_step = db_job["steps"][-1]
        self.assertIn('"$X86_OUTCOME" == "success"', check_step["run"])
        self.assertIn('"$ARM_OUTCOME" == "success"', check_step["run"])

        self.assertIn("needs.database.outputs.uploaded == 'true'", rel_job["if"])
        self.assertEqual(rel_job["environment"], "release")
        self.assertEqual(rel_job["permissions"]["id-token"], "write")
        self.assertNotIn("repo-add", yaml.safe_dump(rel_job))
        self.assertNotIn("docker", yaml.safe_dump(rel_job))
        ts = next(s for s in rel_job["steps"] if str(s.get("uses", "")).startswith("tailscale/github-action@"))
        self.assertIs(ts["with"]["use-cache"], False)
        self.assertTrue(ts["with"]["version"])
        self.assertEqual(len(ts["with"]["sha256sum"]), 64)

        self.assertEqual(cour_job["environment"], "deliver")
        self.assertEqual(cour_job["permissions"]["id-token"], "write")
        self.assertIn("needs.release.outputs.uploaded == 'true'", cour_job["if"])
        self.assertNotIn("secrets.", yaml.safe_dump({"d": db_job, "r": rel_job, "c": cour_job}))


    def test_download_file_retries_transient_errors_and_fails_closed(self):
        payload = b"PKGBYTES" * 1024
        payload_sha = sha256_bytes(payload)
        counts: dict[str, int] = {}

        def dispatch(method, path, headers, body):
            p = urllib.parse.urlsplit(path).path
            counts[p] = counts.get(p, 0) + 1
            n = counts[p]
            if p == "/egress-503":
                if n <= 2:
                    return 503, {}, b"Egress is over the account limit."
                return 200, {}, payload
            if p == "/rate-limit-429":
                if n == 1:
                    return 429, {"Retry-After": "7"}, b"slow down"
                if n == 2:
                    return 429, {"Retry-After": "9" * 400}, b"still busy"
                return 200, {}, payload
            if p == "/redirect-5th":
                return 302, {"Location": f"{base}/redirect-target"}, b""
            if p == "/redirect-target":
                return (503, {}, b"busy") if n <= 4 else (200, {}, payload)
            if p == "/truncated":
                if n == 1:
                    return 200, {"Content-Length": str(len(payload)), "Connection": "close"}, payload[:16]
                return 200, {}, payload
            if p == "/always-503":
                return 503, {}, b"Egress is over the account limit."
            if p == "/missing-404":
                return 404, {}, b"not found"
            if p == "/forbidden-403":
                return 403, {}, b"forbidden"
            return 404, {}, b"404"

        srv, base = start_server(dispatch)
        try:
            with tempfile.TemporaryDirectory() as td, mock.patch.object(MOD.time, "sleep") as sleep_mock:
                root = Path(td)

                # 503 -> 503 -> 200 succeeds with intact bytes and no leftover .tmp
                dest = root / "pkg.tar.zst"
                MOD.download_file(f"{base}/egress-503", dest, sha=payload_sha, size=len(payload))
                self.assertEqual(dest.read_bytes(), payload)
                self.assertFalse(dest.with_suffix(dest.suffix + ".tmp").exists())
                self.assertEqual(counts["/egress-503"], 3)
                self.assertEqual(sleep_mock.call_count, 2)
                for call in sleep_mock.call_args_list:
                    self.assertGreater(call.args[0], 0.0)
                    self.assertLessEqual(call.args[0], MOD.HTTP_RETRY_MAX_DELAY)

                # 429 honors integer Retry-After and caps oversized values
                sleep_mock.reset_mock()
                dest_429 = root / "pkg-429.tar.zst"
                MOD.download_file(f"{base}/rate-limit-429", dest_429, sha=payload_sha, size=len(payload))
                self.assertEqual(dest_429.read_bytes(), payload)
                self.assertEqual(counts["/rate-limit-429"], 3)
                self.assertEqual([c.args[0] for c in sleep_mock.call_args_list], [7.0, MOD.HTTP_RETRY_MAX_DELAY])

                # Truncated mid-stream body cleans up partial .tmp and retries cleanly
                sleep_mock.reset_mock()
                dest_trunc = root / "pkg-trunc.tar.zst"
                MOD.download_file(f"{base}/truncated", dest_trunc, sha=payload_sha, size=len(payload))
                self.assertEqual(dest_trunc.read_bytes(), payload)
                self.assertFalse(dest_trunc.with_suffix(dest_trunc.suffix + ".tmp").exists())
                self.assertEqual(counts["/truncated"], 2)
                self.assertEqual(sleep_mock.call_count, 1)

                # Redirected URL succeeds on attempt 5 without tripping HTTPRedirectHandler max_repeats
                sleep_mock.reset_mock()
                dest_redir = root / "pkg-redir.tar.zst"
                MOD.download_file(f"{base}/redirect-5th", dest_redir, sha=payload_sha, size=len(payload))
                self.assertEqual(dest_redir.read_bytes(), payload)
                self.assertEqual(counts["/redirect-target"], 5)
                self.assertEqual(sleep_mock.call_count, 4)

                # Persistent 503 exhausts retries, closes HTTPError, and leaves no files
                sleep_mock.reset_mock()
                dest_503 = root / "pkg-503.tar.zst"
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    MOD.download_file(f"{base}/always-503", dest_503, sha=payload_sha, size=len(payload))
                self.assertEqual(ctx.exception.code, 503)
                self.assertEqual(counts["/always-503"], MOD.HTTP_MAX_ATTEMPTS)
                self.assertEqual(sleep_mock.call_count, MOD.HTTP_MAX_ATTEMPTS - 1)
                self.assertFalse(dest_503.exists())
                self.assertFalse(dest_503.with_suffix(dest_503.suffix + ".tmp").exists())

                # Non-retryable 404 and 403 fail immediately on attempt 1 without sleeping
                for path, code in (("/missing-404", 404), ("/forbidden-403", 403)):
                    sleep_mock.reset_mock()
                    dest_err = root / f"pkg-{code}.tar.zst"
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        MOD.download_file(f"{base}{path}", dest_err)
                    self.assertEqual(ctx.exception.code, code)
                    self.assertEqual(counts[path], 1)
                    self.assertEqual(sleep_mock.call_count, 0)
                    self.assertFalse(dest_err.exists())
                    self.assertFalse(dest_err.with_suffix(dest_err.suffix + ".tmp").exists())

                # TLS certificate verification failure is non-retryable and fails on attempt 1
                sleep_mock.reset_mock()
                tls_calls = 0

                def bad_cert(*args, **kwargs):
                    nonlocal tls_calls
                    tls_calls += 1
                    raise urllib.error.URLError(ssl.SSLCertVerificationError(1, "bad cert"))

                with mock.patch.object(MOD.urllib.request, "urlopen", side_effect=bad_cert):
                    with self.assertRaises(urllib.error.URLError):
                        MOD.download_file(f"{base}/tls-fail", root / "pkg-tls.tar.zst")
                self.assertEqual(tls_calls, 1)
                self.assertEqual(sleep_mock.call_count, 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_req_and_deliver_retry_transient_get_only(self):
        counts: dict[str, int] = {}
        pkg_art = b"ARTPKG"

        def dispatch(method, path, headers, body):
            p = urllib.parse.urlsplit(path).path
            key = f"{method}:{p}"
            counts[key] = counts.get(key, 0) + 1
            n = counts[key]
            if p == "/get-503":
                return (503, {}, b"Egress is over the account limit.") if n <= 2 else (200, {}, b"ok-body")
            if p == "/get-always-503":
                return 503, {}, b"still overloaded"
            if p == "/get-404":
                return 404, {}, b"gone"
            if p == "/post-503":
                return 503, {}, b"no retry on post"
            if p == "/oidc":
                aud = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get("audience", [""])[0]
                return 200, {}, json.dumps({"value": f"jwt:{aud}"}).encode()
            if p == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/909/zip":
                return 302, {"Location": f"{base}/blob/909-v{n}"}, b""
            if p in ("/blob/909-v1", "/blob/909-v2"):
                return (503, {}, b"Egress is over the account limit.") if n == 1 else (403, {}, b"expired SAS")
            if p == "/blob/909-v3":
                return 200, {}, pkg_art
            if p.startswith("/intake/v1/objects/"):
                parts = p.removeprefix("/intake/v1/objects/").split("/")
                if method == "POST" and len(parts) == 2:
                    return 201, {}, json.dumps({"upload": "u1", "upload_id": "id1", "part_size": 16, "parts": 1}).encode()
                if method == "PUT" and len(parts) == 4:
                    return 200, {}, json.dumps({"etag": "e1"}).encode()
                if method == "POST" and len(parts) == 3:
                    return 200, {}, b'{"status":"uploaded"}'
            if p == "/publish/v1/publish":
                return 200, {}, b'{"status":"published","generation":1}'
            return 404, {}, b"404"

        srv, base = start_server(dispatch)
        orig_api = MOD.GITHUB_API
        orig_env = {k: os.environ.get(k) for k in ("GH_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")}
        try:
            with tempfile.TemporaryDirectory() as td, mock.patch.object(MOD.time, "sleep") as sleep_mock:
                status, _, body = MOD.http_req(f"{base}/get-503")
                self.assertEqual((status, body), (200, b"ok-body"))
                self.assertEqual(counts["GET:/get-503"], 3)
                self.assertEqual(sleep_mock.call_count, 2)

                sleep_mock.reset_mock()
                status, _, body = MOD.http_req(f"{base}/get-always-503")
                self.assertEqual((status, body), (503, b"still overloaded"))
                self.assertEqual(counts["GET:/get-always-503"], MOD.HTTP_MAX_ATTEMPTS)
                self.assertEqual(sleep_mock.call_count, MOD.HTTP_MAX_ATTEMPTS - 1)

                sleep_mock.reset_mock()
                status, _, _ = MOD.http_req(f"{base}/get-404")
                self.assertEqual(status, 404)
                self.assertEqual(counts["GET:/get-404"], 1)
                self.assertEqual(sleep_mock.call_count, 0)

                sleep_mock.reset_mock()
                status, _, body = MOD.http_req(f"{base}/post-503", method="POST", data=b"{}")
                self.assertEqual((status, body), (503, b"no retry on post"))
                self.assertEqual(counts["POST:/post-503"], 1)
                self.assertEqual(sleep_mock.call_count, 0)

                # cmd_deliver open_source retries transient 503 on artifact stream open
                sleep_mock.reset_mock()
                root = Path(td)
                rel_dir, db_dir = root / "rel", root / "db"
                rel_dir.mkdir()
                db_dir.mkdir()
                (rel_dir / "manifest.json").write_text(json.dumps({
                    "channel": "edge", "arch": "x86_64", "generation": 1,
                    "objects": [{"name": "art-1-1-x86_64.pkg.tar.zst", "kind": "package", "sha256": sha256_bytes(pkg_art), "size": len(pkg_art)}],
                }))
                (rel_dir / "sources.json").write_text(json.dumps({"art-1-1-x86_64.pkg.tar.zst": 909}))
                (rel_dir / "signatures.json").write_text("{}")
                (rel_dir / "envelope.json").write_text("{}")
                MOD.GITHUB_API = f"{base}/api"
                os.environ.update({
                    "GH_TOKEN": "tok",
                    "ACTIONS_ID_TOKEN_REQUEST_URL": f"{base}/oidc",
                    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "rtok",
                })
                rc = MOD.main(["deliver", "--intake-url", f"{base}/intake", "--publish-url", f"{base}/publish", "--live-url", f"{base}/live", "--repo", "omacom/omarchy-pkgs", "--release-dir", str(rel_dir), "--db-dir", str(db_dir)])
                self.assertEqual(rc, 0)
                self.assertEqual(counts["GET:/api/repos/omacom/omarchy-pkgs/actions/artifacts/909/zip"], 3)
                self.assertEqual(counts["GET:/blob/909-v3"], 1)
                self.assertEqual(sleep_mock.call_count, 2)
        finally:
            srv.shutdown()
            srv.server_close()
            MOD.GITHUB_API = orig_api
            for k, v in orig_env.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


    def test_artifact_redirect_shares_single_retry_budget(self):
        counts: dict[str, int] = {}

        def dispatch(method, path, headers, body):
            p = urllib.parse.urlsplit(path).path
            counts[p] = counts.get(p, 0) + 1
            n = counts[p]
            if p == "/oidc":
                return 200, {}, b'{"value":"jwt:tok"}'
            if p.startswith("/intake/v1/objects/"):
                return 201, {}, b'{"upload":"u1","upload_id":"id1","part_size":16,"parts":1}'
            if p == "/api/repos/omacom/omarchy-pkgs/actions/runs/10/artifacts":
                return 200, {}, json.dumps({"artifacts": [{"id": 910, "name": "index-bar-x86_64-t1.json", "expired": False, "workflow_run": {"id": 10}}]}).encode()
            if p == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/911/zip":
                return (503, {}, b"api busy") if n <= 2 else (302, {"Location": f"{base}/blob/911"}, b"")
            if p == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/912/zip":
                return 503, {}, b"api still busy"
            if p == "/blob/911":
                return 200, {}, b"OKBYTES"
            return 404, {}, b"404"

        srv, base = start_server(dispatch)
        orig_api = MOD.GITHUB_API
        orig_env = {k: os.environ.get(k) for k in ("GH_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")}
        try:
            with tempfile.TemporaryDirectory() as td, mock.patch.object(MOD.time, "sleep") as sleep_mock:
                MOD.GITHUB_API = f"{base}/api"
                os.environ.update({
                    "GH_TOKEN": "tok",
                    "ACTIONS_ID_TOKEN_REQUEST_URL": f"{base}/oidc",
                    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "rtok",
                })

                # Transport timeout during redirect lookup in find_index_artifact uses 5 attempts total (never 25)
                redir_calls = 0

                def timeout_open(req, timeout=None):
                    nonlocal redir_calls
                    redir_calls += 1
                    raise urllib.error.URLError(TimeoutError("timed out"))

                retry_err = io.StringIO()
                with mock.patch.object(MOD._NO_REDIRECT, "open", side_effect=timeout_open), contextlib.redirect_stderr(retry_err):
                    with self.assertRaises(urllib.error.URLError):
                        MOD.find_index_artifact("omacom/omarchy-pkgs", "tok", 10, "a" * 40, "bar", "x86_64", "t1")
                self.assertIn("retrying URLError:", retry_err.getvalue())
                self.assertEqual(redir_calls, MOD.HTTP_MAX_ATTEMPTS)
                self.assertEqual(sleep_mock.call_count, MOD.HTTP_MAX_ATTEMPTS - 1)

                # Transport timeout during redirect lookup in cmd_deliver uses 5 attempts total (never 25)
                redir_calls = 0
                sleep_mock.reset_mock()
                root = Path(td)
                rel_dir, db_dir = root / "rel", root / "db"
                rel_dir.mkdir()
                db_dir.mkdir()
                (rel_dir / "manifest.json").write_text(json.dumps({
                    "channel": "edge", "arch": "x86_64", "generation": 1,
                    "objects": [{"name": "art-1-1-x86_64.pkg.tar.zst", "kind": "package", "sha256": sha256_bytes(b"OKBYTES"), "size": 7}],
                }))
                (rel_dir / "sources.json").write_text(json.dumps({"art-1-1-x86_64.pkg.tar.zst": 910}))
                (rel_dir / "signatures.json").write_text("{}")
                (rel_dir / "envelope.json").write_text("{}")
                retry_err = io.StringIO()
                with mock.patch.object(MOD._NO_REDIRECT, "open", side_effect=timeout_open), contextlib.redirect_stderr(retry_err):
                    with self.assertRaises(urllib.error.URLError):
                        MOD.main(["deliver", "--intake-url", f"{base}/intake", "--publish-url", f"{base}/publish", "--live-url", f"{base}/live", "--repo", "omacom/omarchy-pkgs", "--release-dir", str(rel_dir), "--db-dir", str(db_dir)])
                self.assertIn("retrying URLError:", retry_err.getvalue())
                self.assertEqual(redir_calls, MOD.HTTP_MAX_ATTEMPTS)
                self.assertEqual(sleep_mock.call_count, MOD.HTTP_MAX_ATTEMPTS - 1)

                # HTTP 503 on redirect lookup retries inside shared budget and recovers on 302 -> 200
                sleep_mock.reset_mock()
                dest = root / "pkg-911.tar.zst"
                MOD.download_file(lambda: MOD.gh_artifact_url("omacom/omarchy-pkgs", 911, "tok", retry=False), dest, sha=sha256_bytes(b"OKBYTES"), size=7)
                self.assertEqual(dest.read_bytes(), b"OKBYTES")
                self.assertEqual(counts["/api/repos/omacom/omarchy-pkgs/actions/artifacts/911/zip"], 3)
                self.assertEqual(sleep_mock.call_count, 2)

                # Persistent HTTP 503 on redirect lookup uses exactly HTTP_MAX_ATTEMPTS (5), not 1 or 25
                sleep_mock.reset_mock()
                dest_fail = root / "pkg-912.tar.zst"
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    MOD.download_file(lambda: MOD.gh_artifact_url("omacom/omarchy-pkgs", 912, "tok", retry=False), dest_fail)
                self.assertEqual(ctx.exception.code, 503)
                self.assertEqual(counts["/api/repos/omacom/omarchy-pkgs/actions/artifacts/912/zip"], MOD.HTTP_MAX_ATTEMPTS)
                self.assertEqual(sleep_mock.call_count, MOD.HTTP_MAX_ATTEMPTS - 1)
                self.assertFalse(dest_fail.exists())

                # Standalone gh_artifact_url (default retry=True) still retries 5 times and raises RuntimeError
                counts["/api/repos/omacom/omarchy-pkgs/actions/artifacts/912/zip"] = 0
                sleep_mock.reset_mock()
                with self.assertRaisesRegex(RuntimeError, r"artifact 912 redirect: HTTP 503: api still busy"):
                    MOD.gh_artifact_url("omacom/omarchy-pkgs", 912, "tok")
                self.assertEqual(counts["/api/repos/omacom/omarchy-pkgs/actions/artifacts/912/zip"], MOD.HTTP_MAX_ATTEMPTS)
                self.assertEqual(sleep_mock.call_count, MOD.HTTP_MAX_ATTEMPTS - 1)
        finally:
            srv.shutdown()
            srv.server_close()
            MOD.GITHUB_API = orig_api
            for k, v in orig_env.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


    def test_keys_refresh_and_static_pkgbuild_corpus(self):
        # Vendored PGP key refreshes under keys/ must count as non-build changes even
        # when PKGBUILD uses top-level eval/for loops (like linux-omarchy).
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            g = lambda *a: subprocess.check_output(["git", "-C", str(repo), *a], text=True).strip()
            g("init", "-b", "master")
            g("config", "user.email", "t@example.com")
            g("config", "user.name", "t")
            (repo / "release").mkdir()
            owners = {"dirs": [{"dir": "kern", "pkgbase": "kern", "names": ["kern"], "provides": [], "replaces": [], "arches": ["x86_64"]}]}
            (repo / "release/owners.json").write_text(json.dumps(owners))
            dyn_pkgbuild = (
                "pkgbase=kern\n"
                "pkgname=(kern)\n"
                "pkgver=7.3.6\n"
                "pkgrel=17\n"
                "epoch=1\n"
                "for _p in \"${pkgname[@]}\"; do\n"
                "  eval \"package_$_p() { true; }\"\n"
                "done\n"
            )
            (repo / "pkgbuilds/kern/keys/pgp").mkdir(parents=True)
            (repo / "pkgbuilds/kern/PKGBUILD").write_text(dyn_pkgbuild)
            (repo / "pkgbuilds/kern/keys/pgp/AAA.asc").write_text("KEY-V1\n")
            g("add", ".")
            g("commit", "-m", "init")
            sha1 = g("rev-parse", "HEAD")

            (repo / "pkgbuilds/kern/keys/pgp/AAA.asc").write_text("KEY-V2\n")
            g("commit", "-am", "refresh pgp key")
            sha_key = g("rev-parse", "HEAD")

            (repo / "pkgbuilds/kern/PKGBUILD").write_text(dyn_pkgbuild + "# edit\n")
            g("commit", "-am", "edit dynamic pkgbuild too")
            sha_both = g("rev-parse", "HEAD")

            orig_cwd = os.getcwd()
            try:
                os.chdir(repo)
                o1, _ = MOD.released_trees(sha1, "x86_64")
                ok_key, _ = MOD.released_trees(sha_key, "x86_64")
                ok_both, _ = MOD.released_trees(sha_both, "x86_64")
                prev_vers = {"kern": "1:7.3.6-17"}
                self.assertTrue(MOD.is_verified_unchanged(sha1, sha_key, "kern", o1, ok_key, prev_vers))
                self.assertFalse(MOD.is_verified_unchanged(sha1, sha_both, "kern", o1, ok_both, prev_vers))
            finally:
                os.chdir(orig_cwd)

        # Static PKGBUILD parser accepts += arrays, $pkgver in local vars/comments, and
        # character-class pattern substitutions while still rejecting version mutations.
        for ok_src, want in (
            ("pkgname=a\npkgver=1.0\npkgrel=1\nsource=(foo)\nsource+=(bar)\n", "1.0-1"),
            ("pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  # read from ${pkgver}\n  local f=\"a-${pkgver}.deb\"\n}\n", "1.0-1"),
            ("pkgname=a\npkgver=26.3.1\npkgrel=1\n_pkgver=${pkgver/[a-z]/-&}\n", "26.3.1-1"),
        ):
            self.assertEqual(MOD.static_pkgbuild_version(ok_src), want)
        for bad_src in (
            "pkgname=a\npkgver=1.0\npkgver+=.1\npkgrel=1\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  local pkgrel=2\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  local a=1 pkgrel\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  local a=(1 2) pkgrel\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  printf -v pkgrel %s 2\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  declare -g pkgver\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  declare +r pkgrel\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  declare -n ref=pkgver\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  unset pkgrel\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  unset -- pkgrel\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  unset \"a\" pkgrel\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  read -r pkgver\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  read -d '' pkgver\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  read -n 1 pkgver\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\nprepare() {\n  read -r -d ';' pkgver <<< '2.0;'\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\nprepare() {\n  read -r -d '|' pkgver <<< '2.0|'\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  echo \" # \"; pkgrel=2\n}\n",
            "pkgname=a\npkgver=1.0\npkgrel=1\npackage() {\n  local a=\"foo # bar\" pkgrel=2\n}\n",
        ):
            self.assertIsNone(MOD.static_pkgbuild_version(bad_src), f"must reject: {bad_src!r}")

        # Corpus guard over real pkgbuilds/*/PKGBUILD in this repository.
        repo_root = Path(__file__).resolve().parent.parent
        parsed = {}
        for pb in sorted((repo_root / "pkgbuilds").glob("*/PKGBUILD")):
            parsed[pb.parent.name] = MOD.static_pkgbuild_version(pb.read_text(encoding="utf-8"))
        for must_pass in ("pods", "mesa", "cursor-bin", "xpadneo-dkms", "acer-aspire-16-ai-firmware", "obsidian", "ollama"):
            if must_pass in parsed:
                self.assertIsNotNone(parsed[must_pass], f"static PKGBUILD unexpectedly rejected: {must_pass}")
        for pb in sorted((repo_root / "pkgbuilds").glob("*/PKGBUILD")):
            txt = pb.read_text(encoding="utf-8")
            if re.search(r"(?m)^(?:function\s+)?pkgver\s*\(", txt):
                self.assertIsNone(parsed[pb.parent.name], f"VCS recipe with pkgver() must be rejected: {pb.parent.name}")


    def test_upload_packages_action_covers_largest_split_recipe(self):
        action = yaml.safe_load((ROOT / ".github/actions/upload-packages/action.yml").read_text())
        steps = action["runs"]["steps"]
        prep = next(s for s in steps if s.get("id") == "prep")
        slot_steps = [s for s in steps if str(s.get("if", "")).startswith("steps.prep.outputs.f")]
        owners = json.loads((ROOT / "release/owners.json").read_text())["dirs"]
        max_owned = max(len(d["names"]) + 1 for d in owners)
        self.assertGreaterEqual(len(slot_steps), max_owned)
        self.assertEqual(len(slot_steps), 256)
        index_step = steps[-1]
        self.assertTrue(str(index_step["uses"]).startswith("actions/upload-artifact@"))
        for idx, step in enumerate(slot_steps, 1):
            self.assertEqual(step["if"], f"steps.prep.outputs.f{idx} != ''")
            self.assertEqual(step["uses"], index_step["uses"])
            self.assertEqual(step["with"]["path"], f"${{{{ steps.prep.outputs.f{idx} }}}}")
            self.assertIs(step["with"]["archive"], False)
        self.assertEqual(MOD.static_pkgbuild_version("pkgname=foo\npkgver=1.0~rc1\npkgrel=1\n"), "1.0~rc1-1")
        self.assertIsNone(MOD.static_pkgbuild_version("pkgname=foo\npkgver=~root\npkgrel=1\n"))

        # Run prep script at exact 256 cap (including a tilde pkgver), then fail closed at 257.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_dir, rtmp, gh_out = root / "pkgs", root / "rtmp", root / "out"
            src_dir.mkdir()
            rtmp.mkdir()
            gh_out.write_text("")
            for i in range(255):
                (src_dir / f"firefox-i18n-lang{i:03d}-161.0.1-2-any.pkg.tar.zst").write_bytes(b"PKG")
            tilde_name = "firefox-i18n-beta-161.0~rc1-1-any.pkg.tar.zst"
            (src_dir / tilde_name).write_bytes(b"PKG")
            env = {
                **os.environ,
                "DIR": "firefox-i18n",
                "ARCH": "x86_64",
                "TREE": "a" * 40,
                "SRC": str(src_dir),
                "RUNNER_TEMP": str(rtmp),
                "GITHUB_OUTPUT": str(gh_out),
            }
            proc = subprocess.run(["bash", "-c", prep["run"]], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out_lines = dict(line.split("=", 1) for line in gh_out.read_text().splitlines() if "=" in line)
            self.assertIn("f256", out_lines)
            self.assertNotIn("f257", out_lines)
            idx_data = json.loads(Path(out_lines["index"]).read_text())
            self.assertEqual(len(idx_data["packages"]), 256)
            self.assertIn(tilde_name, [e["file"] for e in idx_data["packages"]])

            (src_dir / "firefox-i18n-overflow-161.0.1-2-any.pkg.tar.zst").write_bytes(b"PKG")
            gh_out.write_text("")
            bad = subprocess.run(["bash", "-c", prep["run"]], env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("more than 256 package files", bad.stdout + bad.stderr)


    def test_prepare_and_missing_cache_github_api_and_paginate_run_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            sha1 = init_git(repo)

            # Bump both foo (x86_64) and bar (x86_64 + aarch64, arch=any with 105 split files).
            (repo / "pkgbuilds/foo/PKGBUILD").write_text("pkgname=foo\npkgver=2.0\npkgrel=1\n")
            (repo / "pkgbuilds/bar/PKGBUILD").write_text("pkgname=bar\npkgver=2.0\npkgrel=1\n")
            subprocess.check_call(["git", "-C", str(repo), "commit", "-am", "bump foo and bar"], stdout=subprocess.DEVNULL)
            sha2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            foo_tree = subprocess.check_output(["git", "-C", str(repo), "rev-parse", f"{sha2}:pkgbuilds/foo"], text=True).strip()
            bar_tree = subprocess.check_output(["git", "-C", str(repo), "rev-parse", f"{sha2}:pkgbuilds/bar"], text=True).strip()

            foo_bytes = make_pkg(root / "foo-2.0-1-x86_64.pkg.tar.zst", "foo", "2.0-1")
            split_blobs: dict[int, bytes] = {}
            bar_entries = []
            run20_arts = [
                {"id": 9001, "name": f"index-foo-x86_64-{foo_tree}.json", "expired": False, "created_at": "2026-12-01T00:00:00Z", "workflow_run": {"id": 20}},
                {"id": 9002, "name": f"index-bar-x86_64-{bar_tree}.json", "expired": False, "created_at": "2026-12-01T00:00:00Z", "workflow_run": {"id": 20}},
                {"id": 9003, "name": "foo-2.0-1-x86_64.pkg.tar.zst", "expired": False},
            ]
            split_blobs[9003] = foo_bytes
            for i in range(105):
                fname = f"bar-part{i:03d}-2.0-1-any.pkg.tar.zst"
                raw = make_pkg(root / fname, f"bar-part{i:03d}", "2.0-1")
                aid = 10000 + i
                split_blobs[aid] = raw
                run20_arts.append({"id": aid, "name": fname, "expired": False})
                bar_entries.append({"file": fname, "sha256": sha256_bytes(raw), "size": len(raw)})

            foo_idx = json.dumps({"package": "foo", "arch": "x86_64", "tree": foo_tree, "packages": [{"file": "foo-2.0-1-x86_64.pkg.tar.zst", "sha256": sha256_bytes(foo_bytes), "size": len(foo_bytes)}]}).encode()
            bar_idx = json.dumps({"package": "bar", "arch": "x86_64", "tree": bar_tree, "packages": bar_entries}).encode()
            split_blobs[9001] = foo_idx
            split_blobs[9002] = bar_idx

            db1, fl1 = make_db({
                "foo-1.0-1": ("%FILENAME%\nfoo-1.0-1-x86_64.pkg.tar.zst\n\n%NAME%\nfoo\n\n%VERSION%\n1.0-1\n\n", "%FILES%\nusr/share/foo\n\n"),
                "bar-1.0-1": ("%FILENAME%\nbar-1.0-1-any.pkg.tar.zst\n\n%NAME%\nbar\n\n%VERSION%\n1.0-1\n\n", "%FILES%\nusr/share/bar\n\n"),
            })
            m1 = json.dumps({
                "generation": 1, "released_sha": sha1,
                "objects": [
                    {"name": MOD.DB_NAME, "kind": "database", "sha256": sha256_bytes(db1), "size": len(db1)},
                    {"name": MOD.FILES_NAME, "kind": "database", "sha256": sha256_bytes(fl1), "size": len(fl1)},
                ],
            }).encode()
            ptr1 = json.dumps({"manifest_sha256": sha256_bytes(m1)}).encode()

            counts_lock = threading.Lock()
            counts: dict[str, int] = {}

            def bump(key: str) -> None:
                with counts_lock:
                    counts[key] = counts.get(key, 0) + 1

            def dispatch(method, path, headers, body):
                sp = urllib.parse.urlsplit(path)
                p = sp.path
                q = urllib.parse.parse_qs(sp.query)
                if p.endswith("/current.json"):
                    return 200, {}, ptr1
                if p.endswith("/manifest.json"):
                    return 200, {}, m1
                if p.endswith("/manifest.sig"):
                    return 200, {}, b"SIG1"
                if p.endswith(f"/{MOD.DB_NAME}"):
                    return 200, {}, db1
                if p.endswith(f"/{MOD.FILES_NAME}"):
                    return 200, {}, fl1
                if p == "/api/repos/omacom/omarchy-pkgs/actions/runs/99/artifacts":
                    bump("run99_arts")
                    return 200, {}, json.dumps({"total_count": 0, "artifacts": []}).encode()
                if p == "/api/repos/omacom/omarchy-pkgs/actions/runs/20/artifacts":
                    bump("run20_arts")
                    name = q.get("name", [""])[0]
                    if name:
                        matched = [a for a in run20_arts if a["name"] == name]
                        return 200, {}, json.dumps({"total_count": len(matched), "artifacts": matched}).encode()
                    per_page = int(q.get("per_page", ["100"])[0])
                    page = int(q.get("page", ["1"])[0])
                    start = (page - 1) * per_page
                    return 200, {}, json.dumps({"total_count": len(run20_arts), "artifacts": run20_arts[start:start + per_page]}).encode()
                if p == "/api/repos/omacom/omarchy-pkgs/actions/artifacts":
                    name = q.get("name", [""])[0]
                    bump(f"repo_art:{name}")
                    matched = [a for a in run20_arts[:2] if a["name"] == name]
                    return 200, {}, json.dumps({"total_count": len(matched), "artifacts": matched}).encode()
                if p == "/api/repos/omacom/omarchy-pkgs/actions/runs/20":
                    bump("run20_meta")
                    return 200, {}, json.dumps({
                        "status": "completed", "path": MOD.BUILD_PR_WORKFLOW, "event": "pull_request",
                        "head_sha": sha2, "head_branch": "pr-bump",
                        "repository": {"id": 1}, "head_repository": {"id": 1, "owner": {"login": "omacom"}},
                    }).encode()
                if p == "/api/repos/omacom/omarchy-pkgs/pulls":
                    bump("pulls")
                    return 200, {}, json.dumps([{
                        "base": {"ref": "master"}, "merged_at": "2026-12-01T00:00:00Z",
                        "merge_commit_sha": sha2, "head": {"sha": sha2, "repo": {"id": 1}},
                    }]).encode()
                if p.startswith("/api/repos/omacom/omarchy-pkgs/actions/artifacts/") and p.endswith("/zip"):
                    aid = int(p.split("/")[-2])
                    bump(f"zip:{aid}")
                    return 302, {"Location": f"{base}/blob/{aid}"}, b""
                if p.startswith("/blob/"):
                    aid = int(p.split("/")[-1])
                    if aid >= 10000:
                        with counts_lock:
                            counts["inflight"] = counts.get("inflight", 0) + 1
                            counts["max_inflight"] = max(counts.get("max_inflight", 0), counts["inflight"])
                        time.sleep(0.01)
                        with counts_lock:
                            counts["inflight"] -= 1
                    return 200, {}, split_blobs[aid]
                return 404, {}, b"404"

            srv, base = start_server(dispatch)
            orig_cwd, orig_api = os.getcwd(), MOD.GITHUB_API
            orig_env = {k: os.environ.get(k) for k in ("GH_TOKEN", "GITHUB_OUTPUT")}
            try:
                os.chdir(repo)
                MOD.GITHUB_API = f"{base}/api"
                gh_out = root / "gh_out"
                os.environ.update({"GH_TOKEN": "tok", "GITHUB_OUTPUT": str(gh_out)})

                # 1. cmd_missing shares cache across x86_64 and aarch64 and skips primary index downloads.
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(MOD.main(["missing", "--repo-url", f"{base}/shadow", "--repo", "omacom/omarchy-pkgs", "--sha", sha2, "--run-id", "99"]), 0)
                self.assertEqual(buf.getvalue(), "")
                self.assertEqual(counts.get("run99_arts"), 1)
                self.assertEqual(counts.get("run20_meta"), 1)
                self.assertEqual(counts.get("pulls"), 1)
                self.assertEqual(counts.get(f"repo_art:index-bar-x86_64-{bar_tree}.json"), 1)
                self.assertEqual(counts.get("zip:9001", 0), 0)
                self.assertEqual(counts.get("zip:9002", 0), 1)

                # 2. cmd_prepare paginates /runs/20/artifacts (2 pages for 108 artifacts, not 106 queries)
                # and downloads all 105 split packages + foo concurrently in deterministic order.
                counts.clear()
                out = root / "prep_x86"
                self.assertEqual(MOD.main(["prepare", "--arch", "x86_64", "--repo-url", f"{base}/shadow", "--live-url", f"{base}/live", "--repo", "omacom/omarchy-pkgs", "--sha", sha2, "--run-id", "99", "--out", str(out)]), 0)
                self.assertEqual(counts.get("run99_arts"), 1)
                self.assertEqual(counts.get("run20_meta"), 1)
                self.assertEqual(counts.get("pulls"), 1)
                self.assertEqual(counts.get("run20_arts"), 2)
                sources = json.loads((out / "sources.json").read_text())
                expected_order = [e["file"] for e in bar_entries] + ["foo-2.0-1-x86_64.pkg.tar.zst"]
                self.assertEqual(list(sources.keys()), expected_order)
                self.assertEqual(len(sources), 106)
                self.assertGreaterEqual(counts.get("max_inflight", 0), 2)
            finally:
                srv.shutdown()
                srv.server_close()
                os.chdir(orig_cwd)
                MOD.GITHUB_API = orig_api
                for k, v in orig_env.items():
                    os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


if __name__ == "__main__":
    unittest.main(buffer=True)
