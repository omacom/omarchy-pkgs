#!/usr/bin/env python3
"""Offline unit and integration tests for bin/module-sign-pkg."""

from __future__ import annotations

import base64
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "bin" / "module-sign-pkg"
CANONICAL_CERT = ROOT / "release" / "modules-ca" / "omarchy-modules.pem"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha512_hex(data: bytes) -> str:
    return hashlib.sha512(data).hexdigest()


def md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def make_test_cert_and_key(td: Path) -> tuple[Path, Path]:
    td.mkdir(parents=True, exist_ok=True)
    key = td / "key.pem"
    cert = td / "cert.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:4096", "-nodes",
            "-keyout", str(key), "-out", str(cert),
            "-sha512", "-days", "365",
            "-subj", "/O=Omacom Foundation/CN=Omarchy Kernel Module Signing Test",
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-addext", "keyUsage=critical,digitalSignature",
            "-addext", "extendedKeyUsage=codeSigning,1.3.6.1.4.1.2312.16.1.2",
        ],
        check=True,
        capture_output=True,
    )
    return key, cert


def sign_pkcs7_openssl(raw_ko: bytes, key: Path, cert: Path, td: Path) -> bytes:
    ko = td / "in.ko"
    out = td / "out.p7s"
    ko.write_bytes(raw_ko)
    subprocess.run(
        [
            "openssl", "cms", "-sign", "-binary",
            "-in", str(ko), "-signer", str(cert), "-inkey", str(key),
            "-md", "sha512", "-noattr", "-nocerts",
            "-outform", "DER", "-out", str(out),
        ],
        check=True,
        capture_output=True,
    )
    return out.read_bytes()


def compress_zstd_with_size(raw: bytes, td: Path, name: str = "m.ko") -> bytes:
    src = td / name
    dst = td / f"{name}.zst"
    src.write_bytes(raw)
    subprocess.run(["zstd", "-19", "-q", "-f", "-o", str(dst), str(src)], check=True)
    return dst.read_bytes()


def build_pkg(
    out_path: Path,
    *,
    pkgname: str,
    pkgbase: str,
    pkgver: str,
    arch: str,
    files: dict[str, bytes],
    extra_entries: list[tuple[str, bytes, int]] | None = None,
    include_md5: bool = True,
) -> Path:
    total_size = sum(len(v) for v in files.values())
    pkginfo = (
        f"pkgname = {pkgname}\n"
        f"pkgbase = {pkgbase}\n"
        f"xdata = pkgtype=split\n"
        f"pkgver = {pkgver}\n"
        f"pkgdesc = test module\n"
        f"url = https://omarchy.org\n"
        f"builddate = 1796790879\n"
        f"packager = Omarchy <pkgs@omarchy.org>\n"
        f"size = {total_size}\n"
        f"arch = {arch}\n"
        f"depend = linux-omarchy={pkgver}\n"
    ).encode("utf-8")

    md5_part = lambda data: f" md5digest={md5_hex(data)}" if include_md5 else ""
    mtree_lines = [
        "#mtree",
        "/set type=file uid=0 gid=0 mode=644",
        f"./.PKGINFO time=1796790879.0 size={len(pkginfo)}{md5_part(pkginfo)} sha256digest={sha256_hex(pkginfo)}",
    ]
    for path, content in sorted(files.items()):
        mtree_lines.append(
            f"./{path} time=1796790879.0 size={len(content)}{md5_part(content)} sha256digest={sha256_hex(content)}"
        )
    mtree_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=mtree_buf, mtime=0) as gz:
        gz.write(("\n".join(mtree_lines) + "\n").encode("utf-8"))
    mtree = mtree_buf.getvalue()

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for name, data in [(".PKGINFO", pkginfo), (".MTREE", mtree)] + sorted(files.items()):
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            ti.mode = 0o644
            ti.uid = 0
            ti.gid = 0
            ti.uname = "root"
            ti.gname = "root"
            ti.mtime = 1796790879
            tf.addfile(ti, io.BytesIO(data))
        for name, data, mode in extra_entries or []:
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            ti.mode = mode
            ti.mtime = 1796790879
            tf.addfile(ti, io.BytesIO(data))

    res = subprocess.run(["zstd", "-c", "-19", "-q", "-o", str(out_path)], input=tar_buf.getvalue(), capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.decode())
    return out_path


def run_tool(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=merged_env)


class ModuleSignPkgTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._td = tempfile.TemporaryDirectory(prefix="test-mod-sign-")
        cls.td = Path(cls._td.name)
        cls.key, cls.cert = make_test_cert_and_key(cls.td)
        cls.other_key, cls.other_cert = make_test_cert_and_key(cls.td / "other" if (cls.td / "other").mkdir() is None else cls.td)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._td.cleanup()

    def test_canonical_cert_is_valid_x509_v3(self) -> None:
        self.assertTrue(CANONICAL_CERT.is_file())
        out = subprocess.run(
            ["openssl", "x509", "-in", str(CANONICAL_CERT), "-noout", "-fingerprint", "-sha256", "-subject"],
            check=True, capture_output=True, text=True,
        ).stdout
        self.assertIn("06:63:2E:0C:E7:BD:4E:58:72:11:19:07:E1:2D:A6:64:21:4B:D0:2B:88:E1:32:06:DD:09:09:30:95:5F:39:41", out)
        self.assertIn("Omarchy Kernel Module Signing 1", out)

    def test_attach_verify_roundtrip_and_sign_file_parity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rt-") as d:
            td = Path(d)
            ko1 = b"\x7fELF fake module 1 payload bytes\n" * 16
            ko2 = b"\x7fELF fake module 2 payload bytes\n" * 12
            mod1 = "usr/lib/modules/7.3.6-18-omarchy/extramodules/mod1.ko.zst"
            mod2 = "usr/lib/modules/7.3.6-18-omarchy/extramodules/mod2.ko.zst"
            lic = "usr/share/licenses/linux-omarchy-v4l2loopback/LICENSE"

            z1 = compress_zstd_with_size(ko1, td, "mod1.ko")
            z2 = compress_zstd_with_size(ko2, td, "mod2.ko")
            raw_pkg = build_pkg(
                td / "linux-omarchy-v4l2loopback-1:7.3.6-18-x86_64.pkg.tar.zst",
                pkgname="linux-omarchy-v4l2loopback",
                pkgbase="linux-omarchy-modules",
                pkgver="1:7.3.6-18",
                arch="x86_64",
                files={mod1: z1, mod2: z2, lic: b"GPL-2.0\n"},
            )

            sig_dir = td / "sigs_root"
            (sig_dir / "sigs").mkdir(parents=True)
            p7s1 = sign_pkcs7_openssl(ko1, self.key, self.cert, td)
            p7s2 = sign_pkcs7_openssl(ko2, self.key, self.cert, td)
            (sig_dir / "sigs" / f"{sha512_hex(ko1)}.p7s").write_bytes(p7s1)
            (sig_dir / "sigs" / f"{sha512_hex(ko2)}.p7s").write_bytes(p7s2)

            out_pkg = td / "signed.pkg.tar.zst"
            res = run_tool("attach", "--sig-dir", str(sig_dir), "--cert", str(self.cert), str(raw_pkg), str(out_pkg))
            self.assertEqual(res.returncode, 0, res.stderr)

            raw_sha = sha256_hex(raw_pkg.read_bytes())
            vres = run_tool("verify", "--cert", str(self.cert), "--raw-sha256", raw_sha, str(raw_pkg), str(out_pkg))
            self.assertEqual(vres.returncode, 0, vres.stderr)

            # Determinism: attaching twice produces byte-identical archives.
            out_pkg2 = td / "signed2.pkg.tar.zst"
            res2 = run_tool("attach", "--sig-dir", str(sig_dir), "--cert", str(self.cert), str(raw_pkg), str(out_pkg2))
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertEqual(out_pkg.read_bytes(), out_pkg2.read_bytes())

            # If Linux scripts/sign-file is installed on this host, verify exact byte-for-byte parity.
            sign_files = sorted(Path("/usr/lib/modules").glob("*/build/scripts/sign-file"))
            if sign_files:
                out_sf = td / "signed_sf.pkg.tar.zst"
                sf_res = run_tool(
                    "attach", "--sig-dir", str(sig_dir), "--cert", str(self.cert),
                    "--sign-file", str(sign_files[-1]), str(raw_pkg), str(out_sf),
                )
                self.assertEqual(sf_res.returncode, 0, sf_res.stderr)
                self.assertEqual(out_pkg.read_bytes(), out_sf.read_bytes())

            # Refusal: wrong cert fails verify.
            bad_cert = run_tool("verify", "--cert", str(self.other_cert), str(raw_pkg), str(out_pkg))
            self.assertNotEqual(bad_cert.returncode, 0)
            self.assertIn("openssl cms verify failed", bad_cert.stderr)

            # Refusal: wrong raw-sha256 fails verify.
            bad_sha = run_tool("verify", "--cert", str(self.cert), "--raw-sha256", "0" * 64, str(raw_pkg), str(out_pkg))
            self.assertNotEqual(bad_sha.returncode, 0)
            self.assertIn("raw package SHA-256", bad_sha.stderr)

            # Refusal: find-targets discovers linux-omarchy-modules and checks --require.
            fres = run_tool("find-targets", "--arch", "x86_64", "--require", "linux-omarchy-modules", str(td))
            self.assertEqual(fres.returncode, 0, fres.stderr)
            self.assertIn("linux-omarchy-modules\tlinux-omarchy-v4l2loopback\t", fres.stdout)

            fmiss = run_tool("find-targets", "--arch", "x86_64", "--require", "linux-omarchy-eevdf-modules", str(td))
            self.assertNotEqual(fmiss.returncode, 0)
            self.assertIn("required module pkgbase", fmiss.stderr)

    def test_verify_refuses_tampered_non_module_and_outside_ko(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tamper-") as d:
            td = Path(d)
            ko = b"\x7fELF module bytes\n" * 16
            mod_path = "usr/lib/modules/7.3.6-18-omarchy/extramodules/v4l2loopback.ko.zst"
            z = compress_zstd_with_size(ko, td, "v4l2.ko")
            raw_pkg = build_pkg(
                td / "raw.pkg.tar.zst",
                pkgname="linux-omarchy-v4l2loopback",
                pkgbase="linux-omarchy-modules",
                pkgver="1:7.3.6-18",
                arch="x86_64",
                files={mod_path: z, "usr/share/doc/note": b"original\n"},
            )
            tampered_pkg = build_pkg(
                td / "tampered.pkg.tar.zst",
                pkgname="linux-omarchy-v4l2loopback",
                pkgbase="linux-omarchy-modules",
                pkgver="1:7.3.6-18",
                arch="x86_64",
                files={mod_path: z, "usr/share/doc/note": b"modified\n"},
            )
            res = run_tool("verify", "--cert", str(self.cert), str(raw_pkg), str(tampered_pkg))
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("contents changed for non-module file", res.stderr)

            # Module outside extramodules refused on attach.
            bad_loc = build_pkg(
                td / "badloc.pkg.tar.zst",
                pkgname="linux-omarchy-v4l2loopback",
                pkgbase="linux-omarchy-modules",
                pkgver="1:7.3.6-18",
                arch="x86_64",
                files={"usr/lib/modules/7.3.6-18-omarchy/updates/evil.ko.zst": z},
            )
            ares = run_tool("attach", "--sig-dir", str(td), "--cert", str(self.cert), str(bad_loc), str(td / "out.pkg.tar.zst"))
            self.assertNotEqual(ares.returncode, 0)
            self.assertIn("outside usr/lib/modules/<release>/extramodules/", ares.stderr)

            # Already signed raw module refused.
            signed_ko = ko + b"~Module signature appended~\n"
            already = build_pkg(
                td / "already.pkg.tar.zst",
                pkgname="linux-omarchy-v4l2loopback",
                pkgbase="linux-omarchy-modules",
                pkgver="1:7.3.6-18",
                arch="x86_64",
                files={mod_path: compress_zstd_with_size(signed_ko, td, "already.ko")},
            )
            p7s = sign_pkcs7_openssl(signed_ko, self.key, self.cert, td)
            (td / f"{sha512_hex(signed_ko)}.p7s").write_bytes(p7s)
            ares2 = run_tool("attach", "--sig-dir", str(td), "--cert", str(self.cert), str(already), str(td / "out2.pkg.tar.zst"))
            self.assertNotEqual(ares2.returncode, 0)
            self.assertIn("already signed", ares2.stderr)

    def test_sign_calls_signer_and_writes_manifest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sign-") as d:
            td = Path(d)
            ko = b"\x7fELF sign test\n" * 8
            p7s = sign_pkcs7_openssl(ko, self.key, self.cert, td)
            ko_sha512 = sha512_hex(ko)
            tree = "a" * 40
            ktree = "b" * 40
            merge_sha = "c" * 40
            head_sha = "d" * 40
            seen_posts: list[dict] = []

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *_: object) -> None:
                    pass

                def do_GET(self) -> None:
                    if self.path.startswith("/oidc"):
                        self._json({"value": "oidc-jwt-1"})
                    elif "/actions/artifacts?" in self.path:
                        self._json({"artifacts": [{
                            "id": 501,
                            "name": f"index-linux-omarchy-modules-x86_64-{tree}.json",
                            "expired": False,
                            "created_at": "2026-12-15T00:00:00Z",
                            "workflow_run": {"id": 9001},
                        }]})
                    elif self.path.endswith("/actions/runs/9001"):
                        self._json({
                            "status": "completed",
                            "conclusion": "success",
                            "path": ".github/workflows/build-pr.yml",
                            "event": "pull_request",
                            "head_sha": head_sha,
                            "head_branch": "split",
                            "head_repository": {"id": 42, "owner": {"login": "emirb"}},
                        })
                    elif "/pulls?" in self.path:
                        self._json([{
                            "base": {"ref": "master"},
                            "merged_at": "2026-12-15T00:00:00Z",
                            "merge_commit_sha": merge_sha,
                            "head": {"sha": head_sha, "repo": {"id": 42}},
                        }])
                    elif "/actions/runs/9001/artifacts?" in self.path:
                        self._json({"artifacts": [{
                            "id": 500,
                            "name": f"index-linux-omarchy-x86_64-{ktree}.json",
                            "expired": False,
                        }]})
                    else:
                        self.send_response(404)
                        self.end_headers()

                def do_POST(self) -> None:
                    n = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(n).decode())
                    seen_posts.append(body)
                    self._json({
                        "policy": "2026-12-15.1",
                        "signatures": [{
                            "package": "linux-omarchy-v4l2loopback-1:7.3.6-18-x86_64.pkg.tar.zst",
                            "path": "usr/lib/modules/7.3.6-18-omarchy/extramodules/v4l2loopback.ko.zst",
                            "sha512": ko_sha512,
                            "release": "7.3.6-18-omarchy",
                            "signature": base64.b64encode(p7s).decode(),
                        }],
                    })

                def _json(self, obj: object) -> None:
                    raw = json.dumps(obj).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            srv = HTTPServer(("127.0.0.1", 0), Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # Point GITHUB_API at our local mock by loading module directly.
                import importlib.machinery
                import importlib.util

                loader = importlib.machinery.SourceFileLoader("modsignpkg", str(TOOL))
                spec = importlib.util.spec_from_loader("modsignpkg", loader)
                assert spec is not None
                mod = importlib.util.module_from_spec(spec)
                loader.exec_module(mod)
                mod.GITHUB_API = f"http://127.0.0.1:{port}"
                out_dir = td / "out"
                old_env = {k: os.environ.get(k) for k in ("GH_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")}
                os.environ["GH_TOKEN"] = "tok"
                os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] = f"http://127.0.0.1:{port}/oidc"
                os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "reqtok"
                try:
                    rc = mod.main([
                        "sign",
                        "--signer-url", f"http://127.0.0.1:{port}/v1/modules",
                        "--repo", "omacom/omarchy-pkgs",
                        "--sha", merge_sha,
                        "--targets-json", json.dumps([{
                            "package": "linux-omarchy-modules",
                            "arch": "x86_64",
                            "tree": tree,
                            "kernel_tree": ktree,
                        }]),
                        "--out", str(out_dir),
                    ])
                finally:
                    for k, v in old_env.items():
                        if v is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = v
                self.assertEqual(rc, 0)
                self.assertEqual(seen_posts, [{"arch": "x86_64", "artifact_ids": [501], "kernel_ids": [500]}])
                self.assertEqual((out_dir / "sigs" / f"{ko_sha512}.p7s").read_bytes(), p7s)
                run_ids = json.loads((out_dir / "run-ids.json").read_text())
                self.assertEqual(run_ids, {"linux-omarchy-modules:x86_64": 9001, "linux-omarchy:x86_64": 9001})
            finally:
                srv.shutdown()
                srv.server_close()


    def test_stage_headers_from_kernel_dir_and_live_db(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mod-hdr-test-") as td:
            root = Path(td)
            kdir = root / "kernel-art"
            kdir.mkdir()
            hdr_name = "linux-omarchy-headers-1:7.3.6-19-x86_64.pkg.tar.zst"
            hdr_pkg = kdir / hdr_name
            build_pkg(
                hdr_pkg,
                pkgname="linux-omarchy-headers",
                pkgbase="linux-omarchy",
                pkgver="1:7.3.6-19",
                arch="x86_64",
                files={"usr/lib/modules/7.3.6-omarchy/build/Makefile": b"VERSION = 7\n", "usr/lib/modules/7.3.6-omarchy/build/vmlinux.h": b"A" * 131072},
            )
            hdr_bytes = hdr_pkg.read_bytes()
            hdr_sha = sha256_hex(hdr_bytes)

            # Case 1: same-run kernel artifact dir
            out1 = root / "out1"
            hjson1 = root / "headers1.json"
            res = run_tool(
                "stage-headers",
                "--package", "linux-omarchy-modules",
                "--arch", "x86_64",
                "--out-dir", str(out1),
                "--headers-json", str(hjson1),
                "--kernel-artifact-dir", str(kdir),
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(Path(res.stdout.strip()), out1 / hdr_name)
            self.assertEqual(json.loads(hjson1.read_text()), {"file": hdr_name, "sha256": hdr_sha})

            # Case 2: live edge repo db + package download over real local HTTP server
            db_tar = root / "omarchy.db.tar"
            desc = (
                f"%FILENAME%\n{hdr_name}\n\n"
                f"%NAME%\nlinux-omarchy-headers\n\n"
                f"%VERSION%\n1:7.3.6-19\n\n"
                f"%SHA256SUM%\n{hdr_sha}\n\n"
            ).encode("utf-8")
            with tarfile.open(db_tar, "w") as tf:
                ti = tarfile.TarInfo("linux-omarchy-headers-1:7.3.6-19/desc")
                ti.size = len(desc)
                tf.addfile(ti, io.BytesIO(desc))
            db_zst = root / "omarchy.db.tar.zst"
            subprocess.run(["zstd", "-19", "-q", "-f", "-o", str(db_zst), str(db_tar)], check=True)
            db_bytes = db_zst.read_bytes()

            class RepoHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: object) -> None:
                    pass

                def do_GET(self) -> None:
                    if self.path.split("?", 1)[0] == "/x86_64/omarchy.db.tar.zst":
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(db_bytes)
                    elif self.path == "/x86_64/linux-omarchy-headers-1%3A7.3.6-19-x86_64.pkg.tar.zst":
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(hdr_bytes)
                    else:
                        self.send_response(404)
                        self.end_headers()

            srv = HTTPServer(("127.0.0.1", 0), RepoHandler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                out2 = root / "out2"
                hjson2 = root / "headers2.json"
                res2 = run_tool(
                    "stage-headers",
                    "--package", "linux-omarchy-modules",
                    "--arch", "x86_64",
                    "--out-dir", str(out2),
                    "--headers-json", str(hjson2),
                    "--repo-url", f"http://127.0.0.1:{srv.server_port}",
                )
                self.assertEqual(res2.returncode, 0, res2.stderr)
                self.assertEqual(json.loads(hjson2.read_text()), {"file": hdr_name, "sha256": hdr_sha})
                self.assertEqual((out2 / hdr_name).read_bytes(), hdr_bytes)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_apply_replaces_atomically_and_fails_closed_on_missing_sig(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mod-apply-test-") as td:
            root = Path(td)
            key, cert = make_test_cert_and_key(root)
            build_dir = root / "build-output" / "edge"
            arch_dir = build_dir / "x86_64"
            arch_dir.mkdir(parents=True)
            ko1 = b"\x7fELF" + b"module-one-bytes" * 64
            ko2 = b"\x7fELF" + b"module-two-bytes" * 64
            ko1_zst = compress_zstd_with_size(ko1, root, "m1.ko")
            ko2_zst = compress_zstd_with_size(ko2, root, "m2.ko")
            pkg1 = arch_dir / "linux-omarchy-v4l2loopback-1:7.3.6-1-x86_64.pkg.tar.zst"
            pkg2 = arch_dir / "linux-omarchy-xpadneo-1:7.3.6-1-x86_64.pkg.tar.zst"
            build_pkg(
                pkg1,
                pkgname="linux-omarchy-v4l2loopback",
                pkgbase="linux-omarchy-modules",
                pkgver="1:7.3.6-1",
                arch="x86_64",
                files={"usr/lib/modules/7.3.6-omarchy/extramodules/v4l2loopback.ko.zst": ko1_zst},
            )
            build_pkg(
                pkg2,
                pkgname="linux-omarchy-xpadneo",
                pkgbase="linux-omarchy-modules",
                pkgver="1:7.3.6-1",
                arch="x86_64",
                files={"usr/lib/modules/7.3.6-omarchy/extramodules/hid-xpadneo.ko.zst": ko2_zst},
            )
            raw1_bytes = pkg1.read_bytes()
            raw2_bytes = pkg2.read_bytes()

            sig_dir = root / "sigs-root"
            (sig_dir / "sigs").mkdir(parents=True)
            (sig_dir / "sigs" / f"{sha512_hex(ko1)}.p7s").write_bytes(sign_pkcs7_openssl(ko1, key, cert, root))

            matrix_json = root / "matrix.json"
            matrix_json.write_text(json.dumps({"include": [{"package": "linux-omarchy-modules", "arch": "x86_64"}]}))
            sources_jsonl = root / "sources.jsonl"
            sources_jsonl.write_text(json.dumps({"package": "linux-omarchy-modules", "arch": "x86_64", "source": "pr-artifact"}) + "\n")

            # Missing signature for pkg2 -> must fail closed AND leave pkg1 untouched!
            r_fail = run_tool(
                "apply",
                "--sig-dir", str(sig_dir),
                "--cert", str(cert),
                "--matrix-json", str(matrix_json),
                "--sources-jsonl", str(sources_jsonl),
                "--build-dir", str(build_dir),
            )
            self.assertNotEqual(r_fail.returncode, 0)
            self.assertEqual(pkg1.read_bytes(), raw1_bytes)
            self.assertEqual(pkg2.read_bytes(), raw2_bytes)

            # Now add signature for pkg2 -> both packages replaced and verify against raw bytes!
            (sig_dir / "sigs" / f"{sha512_hex(ko2)}.p7s").write_bytes(sign_pkcs7_openssl(ko2, key, cert, root))
            r_ok = run_tool(
                "apply",
                "--sig-dir", str(sig_dir),
                "--cert", str(cert),
                "--matrix-json", str(matrix_json),
                "--sources-jsonl", str(sources_jsonl),
                "--build-dir", str(build_dir),
            )
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            self.assertNotEqual(pkg1.read_bytes(), raw1_bytes)
            self.assertNotEqual(pkg2.read_bytes(), raw2_bytes)
            raw1_copy = root / "raw1.pkg.tar.zst"
            raw2_copy = root / "raw2.pkg.tar.zst"
            raw1_copy.write_bytes(raw1_bytes)
            raw2_copy.write_bytes(raw2_bytes)
            self.assertEqual(run_tool("verify", "--cert", str(cert), str(raw1_copy), str(pkg1)).returncode, 0)
            self.assertEqual(run_tool("verify", "--cert", str(cert), str(raw2_copy), str(pkg2)).returncode, 0)


    def test_verify_refuses_rogue_embedded_cert_pkcs7_and_handles_large_archives(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mod-rogue-cert-") as td:
            root = Path(td)
            _, trusted_cert = make_test_cert_and_key(root / "trusted")
            rogue_key, rogue_cert = make_test_cert_and_key(root / "rogue")
            raw_ko = b"\x7fELF" + b"rogue-cert-test" * 512
            # Sign with rogue key & cert WITHOUT -nocerts so rogue_cert is embedded in PKCS#7!
            ko_path = root / "mod.ko"
            sig_path = root / "rogue.p7s"
            ko_path.write_bytes(raw_ko)
            subprocess.run(
                [
                    "openssl", "cms", "-sign", "-binary", "-noattr",
                    "-in", str(ko_path), "-signer", str(rogue_cert), "-inkey", str(rogue_key),
                    "-md", "sha512", "-outform", "DER", "-out", str(sig_path),
                ],
                check=True,
                capture_output=True,
            )
            raw_zst = compress_zstd_with_size(raw_ko, root, "mod.ko")
            pkg = root / "linux-omarchy-v4l2loopback-1:7.3.6-1-x86_64.pkg.tar.zst"
            build_pkg(
                pkg,
                pkgname="linux-omarchy-v4l2loopback",
                pkgbase="linux-omarchy-modules",
                pkgver="1:7.3.6-1",
                arch="x86_64",
                files={
                    "usr/lib/modules/7.3.6-omarchy/extramodules/v4l2loopback.ko.zst": raw_zst,
                    "usr/share/doc/pad.bin": b"Z" * 131072,
                },
            )
            # find-targets must succeed on > 128 KiB archive (no EOF crash on early break)
            r_ft = run_tool("find-targets", "--arch", "x86_64", "--require", "linux-omarchy-modules", str(root))
            self.assertEqual(r_ft.returncode, 0, r_ft.stderr)

            # attach must REFUSE rogue embedded cert even when -noverify is set
            sig_dir = root / "sigs"
            (sig_dir / "sigs").mkdir(parents=True)
            (sig_dir / "sigs" / f"{sha512_hex(raw_ko)}.p7s").write_bytes(sig_path.read_bytes())
            r_att = run_tool("attach", "--sig-dir", str(sig_dir), "--cert", str(trusted_cert), str(pkg), str(root / "out.pkg.tar.zst"))
            self.assertNotEqual(r_att.returncode, 0)
            self.assertIn("cms verify failed", r_att.stderr.lower())


    def test_attach_and_verify_mtree_without_md5digest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mod-no-md5-") as td:
            root = Path(td)
            key, cert = make_test_cert_and_key(root / "ca")
            raw_ko = b"\x7fELF" + b"no-md5-mtree" * 256
            raw_zst = compress_zstd_with_size(raw_ko, root, "v4l2loopback.ko")
            pkg = root / "linux-omarchy-v4l2loopback-1:7.3.6-1-x86_64.pkg.tar.zst"
            build_pkg(
                pkg,
                pkgname="linux-omarchy-v4l2loopback",
                pkgbase="linux-omarchy-modules",
                pkgver="1:7.3.6-1",
                arch="x86_64",
                files={"usr/lib/modules/7.3.6-omarchy/extramodules/v4l2loopback.ko.zst": raw_zst},
                include_md5=False,
            )
            sig_dir = root / "sigs"
            (sig_dir / "sigs").mkdir(parents=True)
            (sig_dir / "sigs" / f"{sha512_hex(raw_ko)}.p7s").write_bytes(sign_pkcs7_openssl(raw_ko, key, cert, root))
            signed_pkg = root / "signed.pkg.tar.zst"
            r_att = run_tool("attach", "--sig-dir", str(sig_dir), "--cert", str(cert), str(pkg), str(signed_pkg))
            self.assertEqual(r_att.returncode, 0, r_att.stderr)
            r_ver = run_tool("verify", "--cert", str(cert), str(pkg), str(signed_pkg))
            self.assertEqual(r_ver.returncode, 0, r_ver.stderr)


    def test_large_module_unpacked_limit_256mib(self):
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("module_sign_pkg_mod", str(TOOL))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        self.assertEqual(mod.MAX_MODULE_UNPACKED, 256 << 20)
        above_old = b"\x28\xb5\x2f\xfd\xa0" + ((64 << 20) + 1).to_bytes(4, "little") + b"\x01\x00\x00"
        self.assertEqual(mod.check_zstd_single_frame_with_size(above_old), (64 << 20) + 1)
        above_new = b"\x28\xb5\x2f\xfd\xa0" + ((256 << 20) + 1).to_bytes(4, "little")
        with self.assertRaisesRegex(mod.VerifyError, "outside"):
            mod.check_zstd_single_frame_with_size(above_new)

if __name__ == "__main__":
    unittest.main()
