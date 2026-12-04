#!/usr/bin/env python3
"""Offline tests for bin/shadow-release and publish.yml shadow jobs."""

from __future__ import annotations

import base64
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def load_mod():
    loader = importlib.machinery.SourceFileLoader("shadow_release", str(ROOT / "bin/shadow-release"))
    spec = importlib.util.spec_from_loader("shadow_release", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


MOD = load_mod()


def make_pkg_tar_zst(dest: Path, name: str, ver: str, arch: str = "x86_64", payload: bytes = b"hello\n") -> Path:
    pkg_path = dest / f"{name}-{ver}-{arch}.pkg.tar.zst"
    pkginfo = (
        f"pkgname = {name}\n"
        f"pkgbase = {name}\n"
        f"pkgver = {ver}\n"
        f"pkgdesc = Test package {name}\n"
        f"url = https://example.invalid/{name}\n"
        f"builddate = 1796000000\n"
        f"packager = Omarchy <pkgs@omarchy.org>\n"
        f"size = {len(payload)}\n"
        f"arch = {arch}\n"
        f"license = MIT\n"
    ).encode("utf-8")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:", format=tarfile.USTAR_FORMAT) as tf:
        for arcname, data in [(".PKGINFO", pkginfo), (f"usr/share/{name}/data", payload)]:
            info = tarfile.TarInfo(arcname)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    zst = subprocess.check_output(["zstd", "-q", "-c"], input=buf.getvalue())
    pkg_path.write_bytes(zst)
    return pkg_path


def make_db_tar_zst(entries: dict[str, tuple[bytes, bytes | None]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:", format=tarfile.USTAR_FORMAT) as tf:
        for entry_dir, (desc, files) in sorted(entries.items()):
            d = tarfile.TarInfo(entry_dir)
            d.type = tarfile.DIRTYPE
            d.mode = 0o755
            tf.addfile(d)
            di = tarfile.TarInfo(f"{entry_dir}/desc")
            di.size = len(desc)
            di.mode = 0o644
            tf.addfile(di, io.BytesIO(desc))
            if files is not None:
                fi = tarfile.TarInfo(f"{entry_dir}/files")
                fi.size = len(files)
                fi.mode = 0o644
                tf.addfile(fi, io.BytesIO(files))
    return subprocess.check_output(["zstd", "-q", "-c"], input=buf.getvalue())


def read_db_entries(zst_path: Path) -> dict[str, dict[str, bytes]]:
    raw = subprocess.check_output(["zstd", "-d", "-q", "-c", str(zst_path)])
    out: dict[str, dict[str, bytes]] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
        for m in tf.getmembers():
            if m.isfile():
                entry, name = m.name.split("/", 1)
                out.setdefault(entry, {})[name] = tf.extractfile(m).read()
    return out


class FakeServer:
    def __init__(self, handler_fn):
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *a):
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length) if length else b""
                status, hdrs, resp_body = handler_fn(
                    self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body
                )
                self.send_response(status)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                if resp_body:
                    self.wfile.write(resp_body)

            do_GET = _handle
            do_POST = _handle
            do_PUT = _handle
            do_DELETE = _handle

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class ShadowReleaseTests(unittest.TestCase):
    def test_strip_pgpsig_and_filter_live_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            desc_owned = (
                "%FILENAME%\nfoo-1.0-1-x86_64.pkg.tar.zst\n\n"
                "%NAME%\nfoo\n\n"
                "%PGPSIG%\nAAAA\n\n"
                "%VERSION%\n1.0-1\n\n"
            ).encode()
            desc_unowned = (
                "%FILENAME%\nomarchy-keyring-1-1-any.pkg.tar.zst\n\n"
                "%NAME%\nomarchy-keyring\n\n"
                "%VERSION%\n1-1\n\n"
            ).encode()
            files_owned = b"%FILES%\nusr/share/foo/data\n"
            files_unowned = b"%FILES%\nusr/share/pacman/keyrings/omarchy.gpg\n"

            live_db = t / "live.db.tar.zst"
            live_files = t / "live.files.tar.zst"
            live_db.write_bytes(make_db_tar_zst({"foo-1.0-1": (desc_owned, None), "omarchy-keyring-1-1": (desc_unowned, None)}))
            live_files.write_bytes(make_db_tar_zst({"foo-1.0-1": (desc_owned, files_owned), "omarchy-keyring-1-1": (desc_unowned, files_unowned)}))

            owners = {"foo": {"dir": "foo", "pkgbase": "foo", "arches": ["x86_64"], "names": ["foo"]}}
            kept = MOD.filter_live_database(live_db, live_files, owners, {"foo"}, "x86_64", t / "db_e", t / "files_e")
            self.assertEqual(kept, 1)
            self.assertNotIn(b"%PGPSIG%", (t / "db_e/foo-1.0-1/desc").read_bytes())
            self.assertFalse((t / "db_e/omarchy-keyring-1-1").exists())
            self.assertEqual((t / "files_e/foo-1.0-1/files").read_bytes(), files_owned)

    def test_find_index_artifact_prefers_native_and_rejects_compiled_x86_for_aarch64(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            git = lambda *a: subprocess.check_output(["git", "-C", str(repo), *a], text=True).strip()
            git("init", "-b", "master")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (repo / "f").write_text("1\n")
            git("add", ".")
            git("commit", "-m", "c1")
            merge_sha = git("rev-parse", "HEAD")

            tree = "a" * 40
            x86_compiled = json.dumps({"version": 1, "dir": "comp", "arch": "x86_64", "tree": tree, "packages": [{"file": "comp-1-1-x86_64.pkg.tar.zst", "sha256": "0" * 64, "size": 10}]}).encode()
            arm_compiled = json.dumps({"version": 1, "dir": "comp", "arch": "aarch64", "tree": tree, "packages": [{"file": "comp-1-1-aarch64.pkg.tar.zst", "sha256": "1" * 64, "size": 10}]}).encode()
            x86_any = json.dumps({"version": 1, "dir": "theme", "arch": "x86_64", "tree": tree, "packages": [{"file": "theme-1-1-any.pkg.tar.zst", "sha256": "2" * 64, "size": 10}]}).encode()

            def handler(method, path, headers, body):
                clean = path.split("?", 1)[0]
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                want = (qs.get("name") or [""])[0]
                # Current run 99 has ONLY x86_64 builds (for both comp and theme)
                if clean == "/api/repos/omacom/omarchy-pkgs/actions/runs/99/artifacts":
                    if want == f"index-comp-x86_64-{tree}.json":
                        return 200, {}, json.dumps({"artifacts": [{"id": 101, "name": want, "expired": False, "workflow_run": {"id": 99}}]}).encode()
                    if want == f"index-theme-x86_64-{tree}.json":
                        return 200, {}, json.dumps({"artifacts": [{"id": 102, "name": want, "expired": False, "workflow_run": {"id": 99}}]}).encode()
                    return 200, {}, b'{"artifacts":[]}'
                # PR run 50 has aarch64 build for comp, nothing for comp2
                if clean == "/api/repos/omacom/omarchy-pkgs/actions/artifacts":
                    if want == f"index-comp-aarch64-{tree}.json":
                        return 200, {}, json.dumps({"artifacts": [{"id": 201, "name": want, "expired": False, "created_at": "2026-12-03T00:00:00Z", "workflow_run": {"id": 50}}]}).encode()
                    if want == f"index-onlyx86-x86_64-{tree}.json":
                        return 200, {}, json.dumps({"artifacts": [{"id": 202, "name": want, "expired": False, "created_at": "2026-12-03T00:00:00Z", "workflow_run": {"id": 50}}]}).encode()
                    return 200, {}, b'{"artifacts":[]}'
                if clean == "/api/repos/omacom/omarchy-pkgs/actions/runs/50":
                    return 200, {}, json.dumps({
                        "path": ".github/workflows/build-pr.yml", "event": "pull_request",
                        "status": "completed", "conclusion": "success",
                        "head_sha": "deadbeef", "head_branch": "bump",
                        "head_repository": {"id": 1043833332, "owner": {"login": "omacom"}},
                    }).encode()
                if clean == "/api/repos/omacom/omarchy-pkgs/pulls":
                    return 200, {}, json.dumps([{
                        "base": {"ref": "master"}, "merged_at": "2026-12-03T00:01:00Z",
                        "merge_commit_sha": merge_sha,
                        "head": {"sha": "deadbeef", "repo": {"id": 1043833332}},
                    }]).encode()
                if clean == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/101/zip":
                    return 302, {"Location": f"{srv.url}/blob/101"}, b""
                if clean == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/102/zip":
                    return 302, {"Location": f"{srv.url}/blob/102"}, b""
                if clean == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/201/zip":
                    return 302, {"Location": f"{srv.url}/blob/201"}, b""
                if clean == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/202/zip":
                    return 302, {"Location": f"{srv.url}/blob/101"}, b""
                if clean == "/blob/101":
                    return 200, {}, x86_compiled
                if clean == "/blob/102":
                    return 200, {}, x86_any
                if clean == "/blob/201":
                    return 200, {}, arm_compiled
                return 404, {}, b"not found"

            srv = FakeServer(handler)
            try:
                # Dual-arch compiled package: aarch64 MUST pick PR build 201, NOT run 99's x86_64 build 101
                art, idx = MOD.find_index_artifact(f"{srv.url}/api", "omacom/omarchy-pkgs", "t", 99, merge_sha, "comp", "aarch64", tree, repo)
                self.assertEqual(art["id"], 201)
                self.assertEqual(idx["arch"], "aarch64")

                # arch=(any) package: aarch64 falls back to run 99's x86_64 build 102
                art, idx = MOD.find_index_artifact(f"{srv.url}/api", "omacom/omarchy-pkgs", "t", 99, merge_sha, "theme", "aarch64", tree, repo)
                self.assertEqual(art["id"], 102)
                self.assertTrue(idx["packages"][0]["file"].endswith("-any.pkg.tar.zst"))

                # Compiled package with ONLY x86_64 index: aarch64 MUST refuse fallback
                with self.assertRaises(RuntimeError):
                    MOD.find_index_artifact(f"{srv.url}/api", "omacom/omarchy-pkgs", "t", 99, merge_sha, "onlyx86", "aarch64", tree, repo)
            finally:
                srv.close()

    def test_prepare_gen1_and_gen2_with_real_repo_add(self):
        if shutil.which("repo-add") is None or shutil.which("bsdtar") is None:
            self.skipTest("repo-add and bsdtar required")

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            repo = t / "repo"
            repo.mkdir()
            git = lambda *a: subprocess.check_output(["git", "-C", str(repo), *a], text=True).strip()
            git("init", "-b", "master")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")

            (repo / "release").mkdir()
            (repo / "pkgbuilds/foo").mkdir(parents=True)
            (repo / "pkgbuilds/bar").mkdir(parents=True)
            (repo / "pkgbuilds/foo/PKGBUILD").write_text("pkgver=1.0\n")
            (repo / "pkgbuilds/bar/PKGBUILD").write_text("pkgver=1.0\n")
            owners = {
                "version": 2,
                "approved": [],
                "dirs": [
                    {"dir": "foo", "pkgbase": "foo", "arches": ["x86_64"], "names": ["foo"], "provides": [], "replaces": []},
                    {"dir": "bar", "pkgbase": "bar", "arches": ["x86_64"], "names": ["bar"], "provides": [], "replaces": []},
                ],
            }
            (repo / "release/owners.json").write_text(json.dumps(owners))
            git("add", ".")
            git("commit", "-m", "init")
            sha1 = git("rev-parse", "HEAD")

            pkg_store = t / "pkgs"
            pkg_store.mkdir()
            foo_pkg = make_pkg_tar_zst(pkg_store, "foo", "1.0-1")
            bar1_pkg = make_pkg_tar_zst(pkg_store, "bar", "1.0-1")
            live_work = t / "live_work"
            live_work.mkdir()
            shutil.copy2(foo_pkg, live_work / foo_pkg.name)
            shutil.copy2(bar1_pkg, live_work / bar1_pkg.name)
            subprocess.run(["repo-add", "-q", "omarchy.db.tar.zst", foo_pkg.name, bar1_pkg.name], cwd=live_work, check=True)
            raw_entries = read_db_entries(live_work / "omarchy.db.tar.zst")
            raw_files = read_db_entries(live_work / "omarchy.files.tar.zst")
            live_db_bytes = make_db_tar_zst({k: (v["desc"] + b"%PGPSIG%\nFAKE\n\n", None) for k, v in raw_entries.items()})
            live_files_bytes = make_db_tar_zst({k: (v["desc"] + b"%PGPSIG%\nFAKE\n\n", v["files"]) for k, v in raw_files.items()})

            (repo / "pkgbuilds/bar/PKGBUILD").write_text("pkgver=2.0\n")
            git("add", ".")
            git("commit", "-m", "bump bar")
            sha2 = git("rev-parse", "HEAD")
            bar_tree2 = git("rev-parse", f"{sha2}:pkgbuilds/bar")
            bar2_pkg = make_pkg_tar_zst(pkg_store, "bar", "2.0-1", payload=b"v2\n")
            bar2_sha, bar2_size = MOD.sha256_file(bar2_pkg)
            idx_name = f"index-bar-x86_64-{bar_tree2}.json"
            idx_bytes = json.dumps({
                "version": 1, "dir": "bar", "arch": "x86_64", "tree": bar_tree2,
                "packages": [{"file": bar2_pkg.name, "sha256": bar2_sha, "size": bar2_size}],
            }).encode()

            state: dict[str, dict[str, bytes]] = {"shadow": {}}
            auth_leaked: list[str] = []

            def handler(method, path, headers, body):
                clean = path.split("?", 1)[0]
                if clean == "/live/edge/x86_64/omarchy.db.tar.zst":
                    return 200, {}, live_db_bytes
                if clean == "/live/edge/x86_64/omarchy.files.tar.zst":
                    return 200, {}, live_files_bytes
                if clean.startswith("/shadow/edge/x86_64/"):
                    fname = clean.split("/")[-1]
                    if fname in state["shadow"]:
                        return 200, {}, state["shadow"][fname]
                    return 404, {}, b'{"error":"no generation"}'
                if clean == "/api/repos/omacom/omarchy-pkgs/actions/runs/99/artifacts":
                    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                    want = (qs.get("name") or [""])[0]
                    if want == idx_name:
                        return 200, {}, json.dumps({"artifacts": [{"id": 501, "name": idx_name, "expired": False, "workflow_run": {"id": 99}}]}).encode()
                    if want == bar2_pkg.name:
                        return 200, {}, json.dumps({"artifacts": [{"id": 502, "name": bar2_pkg.name, "expired": False, "workflow_run": {"id": 99}}]}).encode()
                    return 200, {}, b'{"artifacts":[]}'
                if clean == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/501/zip":
                    return 302, {"Location": f"{srv.url}/blob/501"}, b""
                if clean == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/502/zip":
                    return 302, {"Location": f"{srv.url}/blob/502"}, b""
                if clean == "/blob/501":
                    if "authorization" in headers:
                        auth_leaked.append("501")
                    return 200, {}, idx_bytes
                if clean == "/blob/502":
                    if "authorization" in headers:
                        auth_leaked.append("502")
                    return 200, {}, bar2_pkg.read_bytes()
                return 404, {}, b"not found"

            srv = FakeServer(handler)
            old_tok = os.environ.get("GH_TOKEN")
            os.environ["GH_TOKEN"] = "test-gh-token"
            try:
                out1 = t / "out1"
                gh_out1 = t / "gh_out1"
                self.assertEqual(MOD.main([
                    "prepare", "--channel", "edge", "--arch", "x86_64",
                    "--repo-url", f"{srv.url}/shadow", "--live-url", f"{srv.url}/live",
                    "--github-api", f"{srv.url}/api", "--repo", "omacom/omarchy-pkgs",
                    "--repo-dir", str(repo), "--sha", sha1, "--before-sha", "0" * 40, "--run-id", "98",
                    "--github-output", str(gh_out1), "--out", str(out1),
                ]), 0)
                self.assertIn("need_x86_64=true", gh_out1.read_text())
                self.assertFalse((out1 / "db/previous").exists())
                gen1_db = read_db_entries(out1 / "db/omarchy.db.tar.zst")
                self.assertEqual(set(gen1_db), {"foo-1.0-1", "bar-1.0-1"})
                for entry in gen1_db.values():
                    self.assertNotIn(b"%PGPSIG%", entry["desc"])

                gen1_db_bytes = (out1 / "db/omarchy.db.tar.zst").read_bytes()
                gen1_files_bytes = (out1 / "db/omarchy.files.tar.zst").read_bytes()
                prev_m = json.dumps({
                    "generation": 1, "released_sha": sha1, "channel": "edge", "arch": "x86_64",
                    "objects": [
                        {"name": "omarchy.db.tar.zst", "kind": "database", "sha256": MOD.sha256_bytes(gen1_db_bytes), "size": len(gen1_db_bytes)},
                        {"name": "omarchy.files.tar.zst", "kind": "database", "sha256": MOD.sha256_bytes(gen1_files_bytes), "size": len(gen1_files_bytes)},
                    ],
                }).encode()
                state["shadow"] = {
                    "current.json": json.dumps({"generation": 1, "manifest_sha256": MOD.sha256_bytes(prev_m)}).encode(),
                    "manifest.json": prev_m, "manifest.sig": b"sig1",
                    "omarchy.db.tar.zst": gen1_db_bytes, "omarchy.files.tar.zst": gen1_files_bytes,
                }

                # 0-change skip at sha1
                gh_skip = t / "gh_skip"
                self.assertEqual(MOD.main([
                    "prepare", "--channel", "edge", "--arch", "x86_64",
                    "--repo-url", f"{srv.url}/shadow", "--live-url", f"{srv.url}/live",
                    "--github-api", f"{srv.url}/api", "--repo", "omacom/omarchy-pkgs",
                    "--repo-dir", str(repo), "--sha", sha1, "--run-id", "99",
                    "--github-output", str(gh_skip), "--out", str(t / "out_skip"),
                ]), 0)
                self.assertIn("need_x86_64=false", gh_skip.read_text())

                # Gen 2 at sha2
                out2 = t / "out2"
                gh_out2 = t / "gh_out2"
                self.assertEqual(MOD.main([
                    "prepare", "--channel", "edge", "--arch", "x86_64",
                    "--repo-url", f"{srv.url}/shadow", "--live-url", f"{srv.url}/live",
                    "--github-api", f"{srv.url}/api", "--repo", "omacom/omarchy-pkgs",
                    "--repo-dir", str(repo), "--sha", sha2, "--run-id", "99",
                    "--github-output", str(gh_out2), "--out", str(out2),
                ]), 0)
                self.assertEqual(auth_leaked, [])
                self.assertEqual(json.loads((out2 / "sources.json").read_text()), {bar2_pkg.name: 502})
                self.assertEqual(set(read_db_entries(out2 / "db/omarchy.db.tar.zst")), {"foo-1.0-1", "bar-2.0-1"})
            finally:
                srv.close()
                if old_tok is None:
                    os.environ.pop("GH_TOKEN", None)
                else:
                    os.environ["GH_TOKEN"] = old_tok

    def test_sign_deliver_artifact_abort_and_409_distinction(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            live_pkg = b"A" * 100 + b"B" * 50
            art_pkg = b"C" * 80
            sig_bytes = b"sig-bytes"
            db_bytes = b"db-bytes"

            manifest_obj = {
                "channel": "edge", "arch": "x86_64", "generation": 1,
                "objects": [
                    {"name": "live-1.0-1-x86_64.pkg.tar.zst", "kind": "package", "sha256": MOD.sha256_bytes(live_pkg), "size": len(live_pkg)},
                    {"name": "built-1.0-1-x86_64.pkg.tar.zst", "kind": "package", "sha256": MOD.sha256_bytes(art_pkg), "size": len(art_pkg)},
                    {"name": "live-1.0-1-x86_64.pkg.tar.zst.sig", "kind": "signature", "sha256": MOD.sha256_bytes(sig_bytes), "size": len(sig_bytes)},
                    {"name": "omarchy.db.tar.zst", "kind": "database", "sha256": MOD.sha256_bytes(db_bytes), "size": len(db_bytes)},
                ],
            }
            manifest_bytes = json.dumps(manifest_obj).encode()
            msig_bytes = b"p384-der-sig"

            mode = {"publish": "ok", "corrupt_art": False}
            parts_seen: dict[str, dict[int, bytes]] = {}
            aborted: list[str] = []
            auth_leaked: list[str] = []
            lock = threading.Lock()
            tokens_issued = 0

            def handler(method, path, headers, body):
                nonlocal tokens_issued
                clean = path.split("?", 1)[0]
                if clean == "/oidc":
                    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                    with lock:
                        tokens_issued += 1
                        n = tokens_issued
                    return 200, {}, json.dumps({"value": f"tok-{(qs.get('audience') or [''])[0]}-{n}"}).encode()
                if clean == "/v1/release" and method == "POST":
                    req = json.loads(body)
                    if req["database"]["artifact_id"] == 409:
                        return 409, {}, b"superseded"
                    return 200, {}, json.dumps({
                        "manifest": base64.b64encode(manifest_bytes).decode(),
                        "signature": base64.b64encode(msig_bytes).decode(),
                        "signatures": {"live-1.0-1-x86_64.pkg.tar.zst.sig": base64.b64encode(sig_bytes).decode()},
                        "receipt_id": "rcpt-1", "generation": 1, "policy": "2026-12-04.1",
                    }).encode()
                if clean == "/live/edge/x86_64/live-1.0-1-x86_64.pkg.tar.zst":
                    return 200, {}, live_pkg
                if clean == "/api/repos/omacom/omarchy-pkgs/actions/artifacts/901/zip":
                    return 302, {"Location": f"{srv.url}/blob/901"}, b""
                if clean == "/blob/901":
                    if "authorization" in headers:
                        auth_leaked.append("901")
                    return 200, {}, (b"X" * len(art_pkg)) if mode["corrupt_art"] else art_pkg
                if clean.startswith("/intake/v1/objects/"):
                    rest = clean[len("/intake/v1/objects/"):].split("/")
                    digest, size = rest[0], int(rest[1])
                    if len(rest) == 2 and method == "POST":
                        if digest == MOD.sha256_bytes(sig_bytes):
                            return 200, {}, b'{"status":"exists"}'
                        part_size = 100
                        parts = (size + part_size - 1) // part_size
                        return 201, {}, json.dumps({"status": "upload", "upload": f"u-{digest[:8]}", "upload_id": f"uid-{digest[:8]}", "part_size": part_size, "parts": parts}).encode()
                    if len(rest) == 4 and method == "PUT":
                        with lock:
                            parts_seen.setdefault(digest, {})[int(rest[3])] = body
                        return 200, {}, json.dumps({"etag": f"etag-{rest[3]}"}).encode()
                    if len(rest) == 3 and method == "POST":
                        return 201, {}, b'{"status":"created"}'
                    if len(rest) == 3 and method == "DELETE":
                        with lock:
                            aborted.append(headers.get("upload-id", ""))
                        return 204, {}, b""
                if clean == "/publish/v1/publish" and method == "POST":
                    if mode["publish"] == "stale":
                        return 409, {}, b'{"error":"stale: current generation is 2"}'
                    if mode["publish"] == "conflict":
                        return 409, {}, b'{"error":"pool/x86_64/x exists with another digest or size"}'
                    return 200, {}, b'{"generation":1,"status":"published"}'
                return 404, {}, b"not found"

            srv = FakeServer(handler)
            old_env = {k: os.environ.get(k) for k in ("ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "GH_TOKEN")}
            os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] = f"{srv.url}/oidc"
            os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "oidc-req-tok"
            os.environ["GH_TOKEN"] = "gh-tok"
            try:
                prep_dir = t / "prep"
                prep_dir.mkdir()
                (prep_dir / "request.json").write_text(json.dumps({
                    "channel": "edge", "arch": "x86_64", "operation": "publish",
                    "packages": [], "unpublish": [], "withdraw": [], "database": {"artifact_id": 0},
                }))
                (prep_dir / "sources.json").write_text(json.dumps({"built-1.0-1-x86_64.pkg.tar.zst": 901}))

                # 409 superseded sign
                gh_409 = t / "gh_409"
                self.assertEqual(MOD.main([
                    "sign", "--signer-url", f"{srv.url}/v1/release",
                    "--request", str(prep_dir / "request.json"),
                    "--database-artifact-id", "409", "--github-output", str(gh_409), "--out", str(t / "rel_409"),
                ]), 0)
                self.assertIn("signed_x86_64=false", gh_409.read_text())

                # 200 sign
                rel_dir = t / "rel"
                self.assertEqual(MOD.main([
                    "sign", "--signer-url", f"{srv.url}/v1/release",
                    "--request", str(prep_dir / "request.json"),
                    "--database-artifact-id", "777", "--github-output", str(t / "gh_ok"), "--out", str(rel_dir),
                ]), 0)

                db_dir = t / "db"
                db_dir.mkdir()
                (db_dir / "omarchy.db.tar.zst").write_bytes(db_bytes)

                # Corrupt artifact triggers digest mismatch AND DELETE abort
                mode["corrupt_art"] = True
                with self.assertRaises(RuntimeError):
                    MOD.main([
                        "deliver", "--intake-url", f"{srv.url}/intake", "--publish-url", f"{srv.url}/publish",
                        "--live-url", f"{srv.url}/live", "--github-api", f"{srv.url}/api",
                        "--repo", "omacom/omarchy-pkgs", "--release-dir", str(rel_dir), "--db-dir", str(db_dir),
                    ])
                self.assertIn(f"uid-{MOD.sha256_bytes(art_pkg)[:8]}", aborted)
                mode["corrupt_art"] = False

                # Happy path (live multipart + artifact single-part + exists skip)
                self.assertEqual(MOD.main([
                    "deliver", "--intake-url", f"{srv.url}/intake", "--publish-url", f"{srv.url}/publish",
                    "--live-url", f"{srv.url}/live", "--github-api", f"{srv.url}/api",
                    "--repo", "omacom/omarchy-pkgs", "--release-dir", str(rel_dir), "--db-dir", str(db_dir),
                ]), 0)
                self.assertEqual(auth_leaked, [])
                self.assertEqual(parts_seen[MOD.sha256_bytes(live_pkg)][1] + parts_seen[MOD.sha256_bytes(live_pkg)][2], live_pkg)
                self.assertEqual(parts_seen[MOD.sha256_bytes(art_pkg)][1], art_pkg)

                # 409 stale succeeds with notice; 409 object conflict fails
                mode["publish"] = "stale"
                self.assertEqual(MOD.main([
                    "deliver", "--intake-url", f"{srv.url}/intake", "--publish-url", f"{srv.url}/publish",
                    "--live-url", f"{srv.url}/live", "--github-api", f"{srv.url}/api",
                    "--repo", "omacom/omarchy-pkgs", "--release-dir", str(rel_dir), "--db-dir", str(db_dir),
                ]), 0)
                mode["publish"] = "conflict"
                with self.assertRaises(RuntimeError):
                    MOD.main([
                        "deliver", "--intake-url", f"{srv.url}/intake", "--publish-url", f"{srv.url}/publish",
                        "--live-url", f"{srv.url}/live", "--github-api", f"{srv.url}/api",
                        "--repo", "omacom/omarchy-pkgs", "--release-dir", str(rel_dir), "--db-dir", str(db_dir),
                    ])
            finally:
                srv.close()
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_publish_workflow_shadow_jobs_are_isolated(self):
        wf = yaml.safe_load((ROOT / ".github/workflows/publish.yml").read_text())
        jobs = wf["jobs"]
        for name in ("database", "release", "courier"):
            self.assertIn(name, jobs)
            self.assertTrue(jobs[name]["continue-on-error"])
            self.assertNotIn(name, jobs["result"]["needs"])

        # database runs repo-add with NO environment, NO id-token, and digest-pinned image
        db_job = jobs["database"]
        self.assertNotIn("environment", db_job)
        self.assertNotIn("id-token", db_job["permissions"])
        prep_step = next(s for s in db_job["steps"] if s.get("id") == "prep")
        self.assertIn("@sha256:", prep_step["env"]["ARCH_IMAGE"])

        # release has NO repo-add/docker, pins tailscale with use-cache: false + version + sha256sum
        rel_job = jobs["release"]
        self.assertIn("uploaded", db_job["outputs"])
        self.assertIn("needs.database.outputs.uploaded == 'true'", rel_job["if"])
        self.assertEqual(rel_job["environment"], "release")
        self.assertEqual(rel_job["permissions"]["id-token"], "write")
        rel_dump = yaml.safe_dump(rel_job)
        self.assertNotIn("repo-add", rel_dump)
        self.assertNotIn("docker", rel_dump)
        ts_step = next(s for s in rel_job["steps"] if str(s.get("uses", "")).startswith("tailscale/github-action@"))
        self.assertIs(ts_step["with"]["use-cache"], False)
        self.assertTrue(ts_step["with"]["version"])
        self.assertEqual(len(ts_step["with"]["sha256sum"]), 64)

        # courier uses deliver and gates on upload completion
        cour_job = jobs["courier"]
        self.assertEqual(cour_job["environment"], "deliver")
        self.assertEqual(cour_job["permissions"]["id-token"], "write")
        self.assertIn("needs.release.outputs.uploaded == 'true'", cour_job["if"])

        # Zero secrets in any shadow job
        dumped = yaml.safe_dump({k: jobs[k] for k in ("database", "release", "courier")})
        self.assertNotIn("secrets.", dumped)


if __name__ == "__main__":
    unittest.main()
