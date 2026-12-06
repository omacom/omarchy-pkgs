#!/usr/bin/env python3
"""Unit tests for bin/efi-sign-pkg (detached EFI signature attach + verify)."""

from __future__ import annotations

import gzip
import base64
import hashlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import threading
import urllib.parse
import os
import re
import shutil
import stat
import struct
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "bin" / "efi-sign-pkg"
ROOT_CA_PEM = ROOT / "release" / "efi-ca" / "root.pem"
PINNED_ROOT_CA_SHA256 = "b9b3aef73dd1b80336f2ecd768a96d7697decbc1e22e23c6f9311c069c997307"


def build_minimal_pe64(payload: bytes = b"\x90" * 512, *, machine: int = 0x8664) -> bytes:
    """Build a minimal valid unsigned PE32+ (AMD64 or ARM64) binary accepted by sbsign/sbattach."""
    # DOS header (64 bytes): MZ + e_lfanew = 0x40
    dos = bytearray(0x40)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x40)

    # PE signature + COFF header (24 bytes): machine (0x8664 or 0xAA64), 1 section, OptionalHeader=240 bytes
    coff = struct.pack("<4sHHIIIHH", b"PE\x00\x00", machine, 1, 0, 0, 0, 240, 0x0022)

    # OptionalHeader (PE32+, 112 fixed bytes + 16*8=128 bytes data directories = 240 bytes)
    # FileAlignment=0x200, SectionAlignment=0x1000, SizeOfHeaders=0x200
    raw_size = ((len(payload) + 0x1FF) // 0x200) * 0x200
    size_of_image = 0x1000 + ((raw_size + 0xFFF) // 0x1000) * 0x1000
    opt = bytearray(240)
    struct.pack_into("<H", opt, 0, 0x020B)  # PE32+
    struct.pack_into("<I", opt, 4, raw_size)  # SizeOfCode
    struct.pack_into("<I", opt, 16, 0x1000)  # AddressOfEntryPoint
    struct.pack_into("<I", opt, 20, 0x1000)  # BaseOfCode
    struct.pack_into("<Q", opt, 24, 0x140000000)  # ImageBase
    struct.pack_into("<I", opt, 32, 0x1000)  # SectionAlignment
    struct.pack_into("<I", opt, 36, 0x200)  # FileAlignment
    struct.pack_into("<I", opt, 56, size_of_image)  # SizeOfImage
    struct.pack_into("<I", opt, 60, 0x200)  # SizeOfHeaders
    struct.pack_into("<H", opt, 68, 10)  # Subsystem = EFI_APPLICATION
    struct.pack_into("<I", opt, 108, 16)  # NumberOfRvaAndSizes

    # One .text section header (40 bytes)
    sec = struct.pack(
        "<8sIIIIIIHHI",
        b".text\x00\x00\x00",
        len(payload),
        0x1000,
        raw_size,
        0x200,
        0,
        0,
        0,
        0,
        0x60000020,
    )

    headers = bytes(dos) + coff + bytes(opt) + sec
    headers = headers.ljust(0x200, b"\x00")
    body = payload.ljust(raw_size, b"\x00")
    return headers + body


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_test_pki(tmp: Path) -> tuple[Path, Path, Path, Path]:
    """Create a 2-level Root CA -> Boot signing cert chain + an unrelated stranger CA."""
    root_key = tmp / "root.key"
    root_crt = tmp / "root.pem"
    boot_key = tmp / "boot.key"
    boot_csr = tmp / "boot.csr"
    boot_crt = tmp / "boot.pem"
    ext_ca = tmp / "ca.ext"
    ext_leaf = tmp / "leaf.ext"
    stranger_key = tmp / "stranger.key"
    stranger_crt = tmp / "stranger.pem"

    ext_ca.write_text("basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n")
    ext_leaf.write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=codeSigning\n")

    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(root_key), "-out", str(root_crt), "-days", "30",
         "-subj", "/O=Test/CN=Test Root CA", "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign,cRLSign"],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["openssl", "req", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(boot_key), "-out", str(boot_csr),
         "-subj", "/O=Test/CN=Test Boot Signing 1"],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["openssl", "x509", "-req", "-in", str(boot_csr), "-CA", str(root_crt),
         "-CAkey", str(root_key), "-CAcreateserial", "-out", str(boot_crt),
         "-days", "30", "-extfile", str(ext_leaf)],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(stranger_key), "-out", str(stranger_crt), "-days", "30",
         "-subj", "/O=Stranger/CN=Stranger CA"],
        check=True, capture_output=True,
    )
    return root_crt, boot_key, boot_crt, stranger_key


def sign_detached(pe_bytes: bytes, key: Path, cert: Path, tmp: Path, tag: str = "s") -> bytes:
    pe_path = tmp / f"{tag}.pe"
    sig_path = tmp / f"{tag}.sig"
    pe_path.write_bytes(pe_bytes)
    subprocess.run(
        ["sbsign", "--key", str(key), "--cert", str(cert), "--detached",
         "--output", str(sig_path), str(pe_path)],
        check=True, capture_output=True,
    )
    return sig_path.read_bytes()


def write_pkg(
    dest: Path,
    vmlinuz: bytes,
    *,
    extra_files: dict[str, bytes] | None = None,
    mtime: int = 1796126340,
    pkgver: str = "1:7.3.6-6",
    kver: str = "7.3.6-6-omarchy",
    pkgname: str = "linux-omarchy",
    arch: str = "x86_64",
    target_path: str | None = None,
    include_sibling: bool = True,
    include_md5: bool = False,
    pkginfo_override: bytes | None = None,
    mtree_override: bytes | None = None,
    duplicate_vmlinuz: bool = False,
) -> None:
    """Create a realistic makepkg-format .pkg.tar.zst fixture."""
    efi_path = target_path if target_path is not None else f"usr/lib/modules/{kver}/vmlinuz"
    files: list[tuple[str, bytes, int]] = []
    if include_sibling:
        files.append((f"usr/lib/modules/{kver}/modules.builtin", b"kernel/fs/btrfs/btrfs.ko\n", 0o644))
    files.append((efi_path, vmlinuz, 0o644))
    if extra_files:
        for path, data in sorted(extra_files.items()):
            files.append((path, data, 0o644))

    dirs: list[str] = []
    seen_dirs: set[str] = set()
    for path, _, _ in files:
        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            d = "/".join(parts[:i])
            if d not in seen_dirs:
                seen_dirs.add(d)
                dirs.append(d)

    installed_size = sum(len(data) for _, data, _ in files)
    pkginfo = pkginfo_override if pkginfo_override is not None else (
        f"# Generated by makepkg 7.1.0\n"
        f"pkgname = {pkgname}\n"
        f"pkgbase = {pkgname}\n"
        f"pkgver = {pkgver}\n"
        f"builddate = {mtime}\n"
        f"packager = Omarchy <pkgs@omarchy.org>\n"
        f"size = {installed_size}\n"
        f"arch = {arch}\n"
    ).encode("utf-8")
    buildinfo = f"format = 2\npkgname = {pkgname}\n".encode("utf-8")

    def mtree_entry(rel: str, data: bytes) -> str:
        line = f"./{rel} time={mtime}.0 size={len(data)} sha256digest={sha256_hex(data)}"
        if include_md5:
            line += f" md5digest={hashlib.md5(data).hexdigest()}"
        return line

    mtree_lines = [
        "#mtree",
        "/set type=file uid=0 gid=0 mode=644",
        mtree_entry(".BUILDINFO", buildinfo),
        mtree_entry(".PKGINFO", pkginfo),
    ]
    for d in dirs:
        mtree_lines.append(f"./{d} time={mtime}.0 mode=755 type=dir")
    for path, data, _ in files:
        mtree_lines.append(mtree_entry(path, data))
    mtree = (
        mtree_override
        if mtree_override is not None
        else gzip.compress(("\n".join(mtree_lines) + "\n").encode("utf-8"), mtime=0)
    )

    proc = subprocess.Popen(
        ["zstd", "-c", "-z", "-q", "-T1", "-o", str(dest)],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    with tarfile.open(fileobj=proc.stdin, mode="w|", format=tarfile.PAX_FORMAT) as tf:
        def add_file(name: str, data: bytes, mode: int = 0o644) -> None:
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            ti.mtime = mtime
            ti.mode = mode
            ti.uid = 0
            ti.gid = 0
            ti.uname = "root"
            ti.gname = "root"
            tf.addfile(ti, io.BytesIO(data))

        def add_dir(name: str) -> None:
            ti = tarfile.TarInfo(name=name)
            ti.type = tarfile.DIRTYPE
            ti.mtime = mtime
            ti.mode = 0o755
            ti.uid = 0
            ti.gid = 0
            ti.uname = "root"
            ti.gname = "root"
            tf.addfile(ti)

        add_file(".BUILDINFO", buildinfo)
        add_file(".MTREE", mtree)
        add_file(".PKGINFO", pkginfo)
        for d in dirs:
            add_dir(d)
        for path, data, mode in files:
            add_file(path, data, mode)
        if duplicate_vmlinuz:
            add_file(efi_path, vmlinuz)
    proc.stdin.close()
    if proc.wait() != 0:
        raise RuntimeError("zstd failed")


def write_systemd_boot_pkg(
    dest: Path,
    efi_bytes: bytes,
    *,
    arch: str = "x86_64",
    target_path: str | None = None,
    include_md5: bool = False,
) -> None:
    efi_suffix = "aa64" if arch == "aarch64" else "x64"
    write_pkg(
        dest,
        efi_bytes,
        pkgname="systemd-boot-omarchy-signed",
        pkgver="262.2-1",
        arch=arch,
        target_path=target_path or f"usr/lib/systemd/boot/efi/systemd-boot{efi_suffix}.efi.signed",
        include_sibling=False,
        include_md5=include_md5,
    )


def mutate_pkg_member(src: Path, dst: Path, mutate) -> None:
    """Copy a .pkg.tar.zst applying mutate(tarinfo, data_or_none) -> (tarinfo, data_or_none) | list."""
    rproc = subprocess.Popen(["zstd", "-dc", str(src)], stdout=subprocess.PIPE)
    wproc = subprocess.Popen(["zstd", "-c", "-z", "-q", "-T1", "-o", str(dst)], stdin=subprocess.PIPE)
    assert rproc.stdout is not None and wproc.stdin is not None
    with tarfile.open(fileobj=rproc.stdout, mode="r|*") as rtf, \
         tarfile.open(fileobj=wproc.stdin, mode="w|", format=tarfile.PAX_FORMAT) as wtf:
        for m in rtf:
            data = rtf.extractfile(m).read() if m.isreg() else None
            out = mutate(m, data)
            items = out if isinstance(out, list) else [out]
            for ti, payload in items:
                if ti.isreg():
                    assert payload is not None
                    ti.size = len(payload)
                    wtf.addfile(ti, io.BytesIO(payload))
                else:
                    wtf.addfile(ti)
    rproc.stdout.read()
    rproc.stdout.close()
    wproc.stdin.close()
    assert rproc.wait() == 0 and wproc.wait() == 0


class EfiSignPkgTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pki_tmp = Path(tempfile.mkdtemp(prefix="efi-sign-pkg-pki-"))
        cls.root_crt, cls.boot_key, cls.boot_crt, cls.stranger_key = make_test_pki(cls.pki_tmp)
        cls.stranger_crt = cls.pki_tmp / "stranger.pem"

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.pki_tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="efi-sign-pkg-test-"))
        self.sig_dir = self.tmp / "sigs"
        self.sig_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_tool(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["python3", str(TOOL), *args],
            text=True,
            capture_output=True,
        )

    def test_committed_root_ca_matches_pinned_fingerprint(self) -> None:
        self.assertTrue(ROOT_CA_PEM.is_file(), f"missing {ROOT_CA_PEM}")
        der = subprocess.check_output(["openssl", "x509", "-in", str(ROOT_CA_PEM), "-outform", "DER"])
        self.assertEqual(sha256_hex(der), PINNED_ROOT_CA_SHA256)

    def test_attach_and_verify_roundtrip_and_determinism(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp)
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)

        raw = self.tmp / "raw.pkg.tar.zst"
        out1 = self.tmp / "out1.pkg.tar.zst"
        out2 = self.tmp / "out2.pkg.tar.zst"
        write_pkg(raw, pe)

        r1 = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(out1))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(out2))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(sha256_hex(out1.read_bytes()), sha256_hex(out2.read_bytes()))
        self.assertEqual(stat.S_IMODE(out1.stat().st_mode), 0o644)

        rv = self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(out1))
        self.assertEqual(rv.returncode, 0, rv.stderr)

    def test_unaligned_pe_padding(self) -> None:
        # Make PE length not a multiple of 8 bytes (append 3 bytes to raw image)
        pe = build_minimal_pe64() + b"\x01\x02\x03"
        self.assertNotEqual(len(pe) % 8, 0)
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp, tag="unaligned")
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)

        raw = self.tmp / "raw_u.pkg.tar.zst"
        out = self.tmp / "out_u.pkg.tar.zst"
        write_pkg(raw, pe)

        ra = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(out))
        self.assertEqual(ra.returncode, 0, ra.stderr)
        rv = self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(out))
        self.assertEqual(rv.returncode, 0, rv.stderr)

    def test_refuses_missing_signature(self) -> None:
        pe = build_minimal_pe64()
        raw = self.tmp / "raw.pkg.tar.zst"
        out = self.tmp / "out.pkg.tar.zst"
        write_pkg(raw, pe)
        r = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(out))
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(out.exists())

    def test_refuses_already_signed_input(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp)
        signed_pe = self.tmp / "pre_signed.pe"
        signed_pe.write_bytes(pe)
        sig_file = self.tmp / "pre.sig"
        sig_file.write_bytes(sig)
        subprocess.run(["sbattach", "--attach", str(sig_file), str(signed_pe)], check=True, capture_output=True)
        signed_bytes = signed_pe.read_bytes()
        (self.sig_dir / f"{sha256_hex(signed_bytes)}.sig").write_bytes(sig)

        raw = self.tmp / "raw_signed.pkg.tar.zst"
        out = self.tmp / "out_signed.pkg.tar.zst"
        write_pkg(raw, signed_bytes)
        r = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(out))
        self.assertNotEqual(r.returncode, 0)

    def test_verify_refuses_stranger_ca(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.stranger_key, self.stranger_crt, self.tmp, tag="stranger")
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)
        raw = self.tmp / "raw.pkg.tar.zst"
        out = self.tmp / "out.pkg.tar.zst"
        write_pkg(raw, pe)

        # Even if attached with stranger cert, verify against our root_crt must fail
        ra = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.stranger_crt), str(raw), str(out))
        self.assertEqual(ra.returncode, 0, ra.stderr)
        rv = self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(out))
        self.assertNotEqual(rv.returncode, 0)

    def test_verify_refuses_tampered_pe_code_even_when_validly_signed(self) -> None:
        pe1 = build_minimal_pe64(b"\x90" * 512)
        pe2 = build_minimal_pe64(b"\xCC" + b"\x90" * 511)
        sig2 = sign_detached(pe2, self.boot_key, self.boot_crt, self.tmp, tag="pe2")
        (self.sig_dir / f"{sha256_hex(pe2)}.sig").write_bytes(sig2)

        raw1 = self.tmp / "raw1.pkg.tar.zst"
        raw2 = self.tmp / "raw2.pkg.tar.zst"
        signed2 = self.tmp / "signed2.pkg.tar.zst"
        write_pkg(raw1, pe1)
        write_pkg(raw2, pe2)
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw2), str(signed2)).returncode,
            0,
        )
        rv = self.run_tool("verify", "--cert", str(self.root_crt), str(raw1), str(signed2))
        self.assertNotEqual(rv.returncode, 0)

    def test_verify_refuses_tampered_signature_byte(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp)
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)
        raw = self.tmp / "raw.pkg.tar.zst"
        signed = self.tmp / "signed.pkg.tar.zst"
        tampered = self.tmp / "tampered.pkg.tar.zst"
        write_pkg(raw, pe)
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(signed)).returncode,
            0,
        )

        def flip_sig(m, data):
            if m.name.endswith("/vmlinuz"):
                b = bytearray(data)
                b[-20] ^= 0x01
                return m, bytes(b)
            return m, data

        mutate_pkg_member(signed, tampered, flip_sig)
        rv = self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(tampered))
        self.assertNotEqual(rv.returncode, 0)

    def test_verify_refuses_trailing_bytes_after_cert_table(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp)
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)
        raw = self.tmp / "raw.pkg.tar.zst"
        signed = self.tmp / "signed.pkg.tar.zst"
        tampered = self.tmp / "trailing.pkg.tar.zst"
        write_pkg(raw, pe)
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(signed)).returncode,
            0,
        )

        def append_junk(m, data):
            if m.name.endswith("/vmlinuz"):
                return m, data + b"\x00" * 16
            return m, data

        mutate_pkg_member(signed, tampered, append_junk)
        rv = self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(tampered))
        self.assertNotEqual(rv.returncode, 0)

    def test_verify_refuses_tampered_sibling_file_and_metadata(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp)
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)
        raw = self.tmp / "raw.pkg.tar.zst"
        signed = self.tmp / "signed.pkg.tar.zst"
        write_pkg(raw, pe)
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(signed)).returncode,
            0,
        )

        bad_sib = self.tmp / "bad_sib.pkg.tar.zst"
        mutate_pkg_member(
            signed, bad_sib,
            lambda m, d: (m, d + b"x") if m.name.endswith("/modules.builtin") else (m, d),
        )
        self.assertNotEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(bad_sib)).returncode, 0
        )

        bad_mode = self.tmp / "bad_mode.pkg.tar.zst"
        def chmod_vmlinuz(m, d):
            if m.name.endswith("/vmlinuz"):
                m.mode = 0o777
            return m, d
        mutate_pkg_member(signed, bad_mode, chmod_vmlinuz)
        self.assertNotEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(bad_mode)).returncode, 0
        )

        bad_extra = self.tmp / "bad_extra.pkg.tar.zst"
        def add_extra(m, d):
            if m.name.endswith("/vmlinuz"):
                ti = tarfile.TarInfo(name="usr/lib/modules/7.3.6-6-omarchy/evil.ko")
                ti.mtime = m.mtime
                ti.mode = 0o644
                return [(m, d), (ti, b"evil")]
            return m, d
        mutate_pkg_member(signed, bad_extra, add_extra)
        self.assertNotEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(bad_extra)).returncode, 0
        )

    def test_verify_refuses_tampered_pkginfo_and_mtree(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp)
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)
        raw = self.tmp / "raw.pkg.tar.zst"
        signed = self.tmp / "signed.pkg.tar.zst"
        write_pkg(raw, pe)
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(signed)).returncode,
            0,
        )

        bad_pkginfo = self.tmp / "bad_pkginfo.pkg.tar.zst"
        mutate_pkg_member(
            signed, bad_pkginfo,
            lambda m, d: (m, d + b"depend = evil\n") if m.name == ".PKGINFO" else (m, d),
        )
        self.assertNotEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(bad_pkginfo)).returncode, 0
        )

        bad_mtree = self.tmp / "bad_mtree.pkg.tar.zst"
        mutate_pkg_member(
            signed, bad_mtree,
            lambda m, d: (m, gzip.compress(b"#mtree\n", mtime=0)) if m.name == ".MTREE" else (m, d),
        )
        self.assertNotEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(bad_mtree)).returncode, 0
        )

    def test_refuses_duplicate_tar_member(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp)
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)
        raw = self.tmp / "dup.pkg.tar.zst"
        out = self.tmp / "dup_out.pkg.tar.zst"
        write_pkg(raw, pe, duplicate_vmlinuz=True)
        r = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(out))
        self.assertNotEqual(r.returncode, 0)


    def test_verify_refuses_dual_cert_and_dwlen_slack(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp, tag="dual")
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)
        raw = self.tmp / "raw_d.pkg.tar.zst"
        signed = self.tmp / "signed_d.pkg.tar.zst"
        write_pkg(raw, pe)
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(signed)).returncode,
            0,
        )

        # Dual WIN_CERTIFICATE entry appended inside DataDirectory[4]
        dual = self.tmp / "dual.pkg.tar.zst"
        def add_second_cert(m, d):
            if m.name.endswith("/vmlinuz"):
                b = bytearray(d)
                e_lfanew = struct.unpack_from("<I", b, 0x3C)[0]
                dd_off = e_lfanew + 24 + 144
                c_off, c_sz = struct.unpack_from("<II", b, dd_off)
                extra = struct.pack("<IHH", 16, 0x0200, 0x0002) + b"\x00" * 8
                struct.pack_into("<II", b, dd_off, c_off, c_sz + len(extra))
                b.extend(extra)
                return m, bytes(b)
            return m, d
        mutate_pkg_member(signed, dual, add_second_cert)
        self.assertNotEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(dual)).returncode, 0
        )

        # Inflate dwLength by 1 byte into trailing alignment pad (DER TLV mismatch)
        slack = self.tmp / "slack.pkg.tar.zst"
        def inflate_dwlen(m, d):
            if m.name.endswith("/vmlinuz"):
                b = bytearray(d)
                e_lfanew = struct.unpack_from("<I", b, 0x3C)[0]
                dd_off = e_lfanew + 24 + 144
                c_off, c_sz = struct.unpack_from("<II", b, dd_off)
                dw_len = struct.unpack_from("<I", b, c_off)[0]
                new_dw = dw_len + 1 if dw_len < c_sz else dw_len - 1
                struct.pack_into("<I", b, c_off, new_dw)
                return m, bytes(b)
            return m, d
        mutate_pkg_member(signed, slack, inflate_dwlen)
        self.assertNotEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(slack)).returncode, 0
        )

    def test_find_targets_filters_to_x86_linux_omarchy_only(self) -> None:
        pe = build_minimal_pe64()
        d = self.tmp / "pkgs"
        d.mkdir()
        write_pkg(d / "linux-omarchy-1:7.3.6-6-x86_64.pkg.tar.zst", pe)
        write_pkg(
            d / "linux-omarchy-headers-1:7.3.6-6-x86_64.pkg.tar.zst",
            pe,
            pkginfo_override=b"pkgname = linux-omarchy-headers\npkgbase = linux-omarchy\nsize = 100\narch = x86_64\n",
        )
        write_pkg(
            d / "linux-omarchy-7.3.6-21-aarch64.pkg.tar.zst",
            pe,
            pkginfo_override=b"pkgname = linux-omarchy\npkgbase = linux-omarchy\nsize = 100\narch = aarch64\n",
        )
        r = self.run_tool("find-targets", str(d))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip().splitlines(), [str(d / "linux-omarchy-1:7.3.6-6-x86_64.pkg.tar.zst")])

    def test_md5digest_in_mtree_updated_and_verified(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp, tag="md5")
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)
        raw = self.tmp / "raw_md5.pkg.tar.zst"
        out = self.tmp / "out_md5.pkg.tar.zst"
        write_pkg(raw, pe)
        # Inject valid md5digest attributes into raw .MTREE
        raw_md5 = self.tmp / "raw_md5_with.pkg.tar.zst"
        import hashlib as _hl
        pkg_bytes = {}
        rproc = subprocess.Popen(["zstd", "-dc", str(raw)], stdout=subprocess.PIPE)
        with tarfile.open(fileobj=rproc.stdout, mode="r|*") as rtf:
            for m in rtf:
                if m.isreg():
                    pkg_bytes[m.name] = rtf.extractfile(m).read()
        rproc.stdout.read(); rproc.stdout.close(); rproc.wait()
        def add_md5(m, d):
            if m.name == ".MTREE":
                lines = []
                for line in gzip.decompress(d).decode().splitlines():
                    for rel in (".PKGINFO", "usr/lib/modules/7.3.6-6-omarchy/vmlinuz"):
                        if line.startswith(f"./{rel} "):
                            line += f" md5digest={_hl.md5(pkg_bytes[rel]).hexdigest()}"
                    lines.append(line)
                return m, gzip.compress(("\n".join(lines) + "\n").encode(), mtime=0)
            return m, d
        mutate_pkg_member(raw, raw_md5, add_md5)
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_md5), str(out)).returncode,
            0,
        )
        self.assertEqual(self.run_tool("verify", "--cert", str(self.root_crt), str(raw_md5), str(out)).returncode, 0)
        # Corrupt md5digest in signed .MTREE -> verify MUST reject
        bad = self.tmp / "bad_md5.pkg.tar.zst"
        mutate_pkg_member(
            out, bad,
            lambda m, d: (m, gzip.compress(gzip.decompress(d).replace(b"md5digest=", b"md5digest=00000000000000000000000000000000 ", 1), mtime=0))
            if m.name == ".MTREE" else (m, d),
        )
        self.assertNotEqual(self.run_tool("verify", "--cert", str(self.root_crt), str(raw_md5), str(bad)).returncode, 0)

    def test_refuses_non_amd64_pe_and_nonminimal_der_and_trailing_tar_garbage(self) -> None:
        # Non-AMD64 PE32+ (e.g. AA64 = 0xAA64) with matching sig filename still fails on machine check
        pe_aa64 = bytearray(build_minimal_pe64())
        struct.pack_into("<H", pe_aa64, 0x40 + 4, 0xAA64)
        (self.sig_dir / f"{sha256_hex(bytes(pe_aa64))}.sig").write_bytes(b"\x30\x00")
        raw_aa = self.tmp / "aa64.pkg.tar.zst"
        out_aa = self.tmp / "aa64_out.pkg.tar.zst"
        write_pkg(raw_aa, bytes(pe_aa64))
        r_aa = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_aa), str(out_aa))
        self.assertNotEqual(r_aa.returncode, 0)
        self.assertIn("AMD64", r_aa.stderr)

        # Non-minimal long-form DER length (< 128 encoded with 0x81 0x10) must be rejected
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp, tag="tail")
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)
        raw = self.tmp / "raw_t.pkg.tar.zst"
        signed = self.tmp / "signed_t.pkg.tar.zst"
        write_pkg(raw, pe)
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(signed)).returncode,
            0,
        )
        nonmin_der = bytes([0x30, 0x81, 0x10]) + b"\x00" * 16
        nonmin_pkg = self.tmp / "nonmin_der.pkg.tar.zst"
        def inject_nonmin_der(m, d):
            if m.name.endswith("/vmlinuz"):
                dw_len = 8 + len(nonmin_der)
                cert_sz = ((dw_len + 7) // 8) * 8
                pad_raw = ((len(pe) + 7) // 8) * 8 - len(pe)
                cert_off = len(pe) + pad_raw
                mut = bytearray(pe)
                e_lfanew = struct.unpack_from("<I", mut, 0x3C)[0]
                struct.pack_into("<II", mut, e_lfanew + 24 + 144, cert_off, cert_sz)
                mut.extend(b"\x00" * pad_raw)
                mut.extend(struct.pack("<IHH", dw_len, 0x0200, 0x0002))
                mut.extend(nonmin_der)
                mut.extend(b"\x00" * (cert_sz - dw_len))
                return m, bytes(mut)
            return m, d
        mutate_pkg_member(signed, nonmin_pkg, inject_nonmin_der)
        r_der = self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(nonmin_pkg))
        self.assertNotEqual(r_der.returncode, 0)
        self.assertIn("non-minimal", r_der.stderr)

        # Trailing non-zero byte right after the first 512-byte EOF zero block (inside 10KB read-ahead)
        raw_tar = bytearray(subprocess.check_output(["zstd", "-dc", str(signed)]))
        eof_pos = len(raw_tar)
        while eof_pos >= 512 and raw_tar[eof_pos - 512 : eof_pos] == b"\x00" * 512:
            eof_pos -= 512
        self.assertGreaterEqual(len(raw_tar) - eof_pos, 1024)
        raw_tar[eof_pos + 512] = 0xFF
        evil_pkg = self.tmp / "evil_tail.pkg.tar.zst"
        subprocess.run(["zstd", "-c", "-z", "-q", "-T1", "-o", str(evil_pkg)], input=bytes(raw_tar), check=True)
        r_tail = self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(evil_pkg))
        self.assertNotEqual(r_tail.returncode, 0)
        self.assertIn("trailing non-zero", r_tail.stderr)

        # Truncated tar ending right after last member (no 1024-byte EOF trailer) must fail
        trunc_pkg = self.tmp / "trunc_eof.pkg.tar.zst"
        subprocess.run(["zstd", "-c", "-z", "-q", "-T1", "-o", str(trunc_pkg)], input=bytes(raw_tar[:eof_pos]), check=True)
        r_trunc = self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(trunc_pkg))
        self.assertNotEqual(r_trunc.returncode, 0)
        self.assertIn("incomplete tar EOF", r_trunc.stderr)

        # Missing directory and corrupt/malformed .PKGINFO fail find-targets non-zero
        self.assertNotEqual(self.run_tool("find-targets", str(self.tmp / "does-not-exist")).returncode, 0)
        bad_dir = self.tmp / "corrupt_dir"
        bad_dir.mkdir()
        (bad_dir / "broken.pkg.tar.zst").write_bytes(b"not-a-zst-archive")
        self.assertNotEqual(self.run_tool("find-targets", str(bad_dir)).returncode, 0)

        dup_dir = self.tmp / "dup_pkginfo_dir"
        dup_dir.mkdir()
        write_pkg(
            dup_dir / "dup.pkg.tar.zst",
            pe,
            pkginfo_override=b"pkgname = linux-omarchy\npkgname = other\narch = x86_64\nsize = 100\n",
        )
        self.assertNotEqual(self.run_tool("find-targets", str(dup_dir)).returncode, 0)

    def test_refuses_duplicate_or_malformed_pkginfo_and_mtree_keys(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp, tag="malmeta")
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)

        # Malformed second size line in .PKGINFO must fail
        raw_bad_sz = self.tmp / "bad_sz.pkg.tar.zst"
        out_bad_sz = self.tmp / "bad_sz_out.pkg.tar.zst"
        write_pkg(
            raw_bad_sz,
            pe,
            pkginfo_override=b"pkgname = linux-omarchy\narch = x86_64\nsize = 100\nsize = bogus\n",
        )
        self.assertNotEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_bad_sz), str(out_bad_sz)).returncode,
            0,
        )

        # Malformed md5digest= token in .MTREE must fail (not silently ignored)
        raw_ok = self.tmp / "raw_bad_md5.pkg.tar.zst"
        raw_bad_md5 = self.tmp / "bad_md5_tok.pkg.tar.zst"
        out_bad_md5 = self.tmp / "bad_md5_tok_out.pkg.tar.zst"
        write_pkg(raw_ok, pe)
        def inject_bad_md5(m, d):
            if m.name == ".MTREE":
                lines = []
                for line in gzip.decompress(d).decode().splitlines():
                    if line.startswith("./.PKGINFO "):
                        line += " md5digest=not-valid-hex"
                    lines.append(line)
                return m, gzip.compress(("\n".join(lines) + "\n").encode(), mtime=0)
            return m, d
        mutate_pkg_member(raw_ok, raw_bad_md5, inject_bad_md5)
        self.assertNotEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_bad_md5), str(out_bad_md5)).returncode,
            0,
        )

    def test_pax_size_override_cleared_on_replaced_member(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp, tag="paxsz")
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)
        raw = self.tmp / "raw_pax.pkg.tar.zst"
        raw_with_pax = self.tmp / "raw_pax_sz.pkg.tar.zst"
        out = self.tmp / "out_pax.pkg.tar.zst"
        write_pkg(raw, pe)
        def set_pax_size(m, d):
            if m.name.endswith("/vmlinuz"):
                m.pax_headers = dict(m.pax_headers)
                m.pax_headers["size"] = str(len(d))
            return m, d
        mutate_pkg_member(raw, raw_with_pax, set_pax_size)
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_with_pax), str(out)).returncode,
            0,
        )
        self.assertEqual(self.run_tool("verify", "--cert", str(self.root_crt), str(raw_with_pax), str(out)).returncode, 0)

    def test_refuses_duplicate_pkginfo_member_and_bare_mtree_md5_token(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp, tag="r3")
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)

        # Two .PKGINFO members in one archive must fail find-targets
        dup_dir = self.tmp / "dup_member_dir"
        dup_dir.mkdir()
        raw_base = self.tmp / "raw_r3.pkg.tar.zst"
        write_pkg(
            raw_base,
            pe,
            pkginfo_override=b"pkgname = not-kernel\narch = x86_64\nsize = 100\n",
        )
        dup_pkg = dup_dir / "dup-member.pkg.tar.zst"
        rproc = subprocess.Popen(["zstd", "-dc", str(raw_base)], stdout=subprocess.PIPE)
        wproc = subprocess.Popen(["zstd", "-c", "-z", "-q", "-T1", "-o", str(dup_pkg)], stdin=subprocess.PIPE)
        with tarfile.open(fileobj=rproc.stdout, mode="r|") as rtf, tarfile.open(fileobj=wproc.stdin, mode="w|", format=tarfile.PAX_FORMAT) as wtf:
            for m in rtf:
                data = rtf.extractfile(m).read() if m.isreg() else b""
                wtf.addfile(m, io.BytesIO(data)) if m.isreg() else wtf.addfile(m)
                if m.name == ".PKGINFO":
                    m2 = tarfile.TarInfo(name=".PKGINFO")
                    extra_pi = b"pkgname = linux-omarchy\narch = x86_64\nsize = 100\n"
                    m2.size = len(extra_pi)
                    wtf.addfile(m2, io.BytesIO(extra_pi))
        rproc.stdout.read(); rproc.stdout.close(); rproc.wait()
        wproc.stdin.close(); wproc.wait()
        r_dup = self.run_tool("find-targets", str(dup_dir))
        self.assertNotEqual(r_dup.returncode, 0)
        self.assertIn("duplicate .PKGINFO", r_dup.stderr)

        # Bare md5digest token (no '=') after tab must fail attach
        raw_ok = self.tmp / "raw_bare_md5.pkg.tar.zst"
        raw_bare = self.tmp / "bare_md5.pkg.tar.zst"
        out_bare = self.tmp / "bare_md5_out.pkg.tar.zst"
        write_pkg(raw_ok, pe)
        def inject_bare_md5(m, d):
            if m.name == ".MTREE":
                lines = []
                for line in gzip.decompress(d).decode().splitlines():
                    if line.startswith("./.PKGINFO "):
                        line += "\tmd5digest"
                    lines.append(line)
                return m, gzip.compress(("\n".join(lines) + "\n").encode(), mtime=0)
            return m, d
        mutate_pkg_member(raw_ok, raw_bare, inject_bare_md5)
        r_bare = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_bare), str(out_bare))
        self.assertNotEqual(r_bare.returncode, 0)
        self.assertIn("malformed .MTREE attribute", r_bare.stderr)


    def test_systemd_boot_attach_and_verify_roundtrip_determinism_and_md5(self) -> None:
        pe = build_minimal_pe64(b"\x90" * 1024)
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp, tag="sdboot")
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)

        raw = self.tmp / "systemd-boot-omarchy-signed-262.2-1-x86_64.pkg.tar.zst"
        out1 = self.tmp / "sdboot_out1.pkg.tar.zst"
        out2 = self.tmp / "sdboot_out2.pkg.tar.zst"
        write_systemd_boot_pkg(raw, pe, include_md5=True)

        r1 = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(out1))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw), str(out2))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(sha256_hex(out1.read_bytes()), sha256_hex(out2.read_bytes()))
        self.assertEqual(stat.S_IMODE(out1.stat().st_mode), 0o644)

        rv = self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(out1))
        self.assertEqual(rv.returncode, 0, rv.stderr)

        # Tampering with a signature byte inside systemd-bootx64.efi.signed must fail sbverify cryptographically
        bad = self.tmp / "sdboot_bad.pkg.tar.zst"
        def flip_byte(m, d):
            if m.name == "usr/lib/systemd/boot/efi/systemd-bootx64.efi.signed":
                b = bytearray(d)
                b[-16] ^= 0x01
                return m, bytes(b)
            return m, d
        mutate_pkg_member(out1, bad, flip_byte)
        rb = self.run_tool("verify", "--cert", str(self.root_crt), str(raw), str(bad))
        self.assertNotEqual(rb.returncode, 0)
        self.assertIn("sbverify failed", rb.stderr)

    def test_refuses_mismatched_target_path_or_multiple_targets(self) -> None:
        pe = build_minimal_pe64()
        sig = sign_detached(pe, self.boot_key, self.boot_crt, self.tmp, tag="mismatch")
        (self.sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)

        # Both vmlinuz and systemd-bootx64.efi.signed in one package -> refused
        raw_both = self.tmp / "both.pkg.tar.zst"
        out_both = self.tmp / "both_out.pkg.tar.zst"
        write_pkg(
            raw_both,
            pe,
            extra_files={"usr/lib/systemd/boot/efi/systemd-bootx64.efi.signed": pe},
        )
        r_both = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_both), str(out_both))
        self.assertNotEqual(r_both.returncode, 0)
        self.assertIn("multiple EFI targets", r_both.stderr)

        # linux-omarchy containing systemd-bootx64.efi.signed instead of vmlinuz -> refused
        raw_wrong_k = self.tmp / "wrong_k.pkg.tar.zst"
        out_wrong_k = self.tmp / "wrong_k_out.pkg.tar.zst"
        write_pkg(
            raw_wrong_k,
            pe,
            pkgname="linux-omarchy",
            target_path="usr/lib/systemd/boot/efi/systemd-bootx64.efi.signed",
            include_sibling=False,
        )
        r_wk = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_wrong_k), str(out_wrong_k))
        self.assertNotEqual(r_wk.returncode, 0)
        self.assertIn("unexpected EFI target", r_wk.stderr)

        # systemd-boot-omarchy-signed containing vmlinuz instead of systemd-bootx64.efi.signed -> refused
        raw_wrong_b = self.tmp / "wrong_b.pkg.tar.zst"
        out_wrong_b = self.tmp / "wrong_b_out.pkg.tar.zst"
        write_pkg(
            raw_wrong_b,
            pe,
            pkgname="systemd-boot-omarchy-signed",
            pkgver="262.2-1",
            target_path="usr/lib/modules/7.3.6-6-omarchy/vmlinuz",
            include_sibling=False,
        )
        r_wb = self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_wrong_b), str(out_wrong_b))
        self.assertNotEqual(r_wb.returncode, 0)
        self.assertIn("unexpected EFI target", r_wb.stderr)

        # verify must also reject a mismatched package/path pair
        r_wv = self.run_tool("verify", "--cert", str(self.root_crt), str(raw_wrong_b), str(raw_wrong_b))
        self.assertNotEqual(r_wv.returncode, 0)
        self.assertIn("unexpected EFI target", r_wv.stderr)

    def test_find_targets_discovers_systemd_boot_and_checks_required(self) -> None:
        pe = build_minimal_pe64()
        d = self.tmp / "pkgs_both"
        d.mkdir()
        k_pkg = d / "linux-omarchy-1:7.3.6-6-x86_64.pkg.tar.zst"
        b_pkg = d / "systemd-boot-omarchy-signed-262.2-1-x86_64.pkg.tar.zst"
        write_pkg(k_pkg, pe)
        write_systemd_boot_pkg(b_pkg, pe)
        write_systemd_boot_pkg(
            d / "systemd-boot-omarchy-signed-262.2-1-aarch64.pkg.tar.zst",
            pe,
            arch="aarch64",
        )
        write_pkg(
            d / "other-1-1-x86_64.pkg.tar.zst",
            pe,
            pkginfo_override=b"pkgname = other\npkgbase = other\nsize = 100\narch = x86_64\n",
        )

        r_all = self.run_tool("find-targets", str(d))
        self.assertEqual(r_all.returncode, 0, r_all.stderr)
        self.assertEqual(r_all.stdout.strip().splitlines(), [str(k_pkg), str(b_pkg)])

        r_tsv = self.run_tool(
            "find-targets",
            "--with-pkgname",
            "--require", "linux-omarchy",
            "--require", "systemd-boot-omarchy-signed",
            str(d),
        )
        self.assertEqual(r_tsv.returncode, 0, r_tsv.stderr)
        self.assertEqual(
            r_tsv.stdout.strip().splitlines(),
            [f"linux-omarchy\t{k_pkg}", f"systemd-boot-omarchy-signed\t{b_pkg}"],
        )

        r_bad = self.run_tool("find-targets", "--require", "not-supported", str(d))
        self.assertNotEqual(r_bad.returncode, 0)
        self.assertIn("unsupported EFI-signed package", r_bad.stderr)

        # Missing required package fails closed
        d_only_b = self.tmp / "pkgs_only_b"
        d_only_b.mkdir()
        write_systemd_boot_pkg(d_only_b / b_pkg.name, pe)
        r_miss = self.run_tool(
            "find-targets",
            "--require", "linux-omarchy",
            "--require", "systemd-boot-omarchy-signed",
            str(d_only_b),
        )
        self.assertNotEqual(r_miss.returncode, 0)
        self.assertIn("missing required EFI-signed package(s): linux-omarchy", r_miss.stderr)

    def test_publish_workflow_efi_sign_step_handles_single_and_combined_runs(self) -> None:
        wf = yaml.safe_load((ROOT / ".github" / "workflows" / "publish.yml").read_text())
        steps = wf["jobs"]["publish"]["steps"]
        step = next(s for s in steps if s.get("name") == "Install verified EFI packages")
        self.assertEqual(
            step["if"].strip(),
            "contains(fromJSON(needs.changes.outputs.matrix).include.*.package, 'linux-omarchy') "
            "|| contains(fromJSON(needs.changes.outputs.matrix).include.*.package, 'linux-omarchy-efi-signed') "
            "|| contains(fromJSON(needs.changes.outputs.matrix).include.*.package, 'systemd-boot-omarchy-signed')",
        )
        script = step["run"]

        pe_k = build_minimal_pe64(b"\x90" * 512)
        pe_b = build_minimal_pe64(b"\x90" * 768)
        sig_k = sign_detached(pe_k, self.boot_key, self.boot_crt, self.tmp, tag="wf_k")
        sig_b = sign_detached(pe_b, self.boot_key, self.boot_crt, self.tmp, tag="wf_b")
        k_name = "linux-omarchy-1:7.3.6-6-x86_64.pkg.tar.zst"
        b_name = "systemd-boot-omarchy-signed-262.2-1-x86_64.pkg.tar.zst"

        def run_step(
            case_name: str,
            matrix_include: list[dict[str, str]],
            sources: list[dict[str, str]] | str,
            *,
            write_kernel: bool = False,
            write_boot: bool = False,
            sig_kernel: bool = False,
            sig_boot: bool = False,
            event_name: str = "push",
            tamper_digest: bool = False,
        ) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
            wd = self.tmp / f"wf_{case_name}"
            (wd / "bin").mkdir(parents=True)
            (wd / "release" / "efi-ca").mkdir(parents=True)
            (wd / "build-output" / "edge" / "x86_64").mkdir(parents=True)
            (wd / "stubbin").mkdir(parents=True)
            sig_dir = wd / "sigs"
            sig_dir.mkdir()
            verified_dir = wd / "efi-verified"
            verified_dir.mkdir()
            attached_root = wd / "attached-stage"
            (attached_root / "x86_64").mkdir(parents=True)

            (wd / "bin" / "efi-sign-pkg").symlink_to(TOOL)
            shutil.copy2(self.root_crt, wd / "release" / "efi-ca" / "root.pem")

            raw_dir = wd / "raw"
            raw_dir.mkdir()
            verified_entries = []
            if write_kernel:
                k_dst = wd / "build-output" / "edge" / "x86_64" / k_name
                write_pkg(k_dst, pe_k)
                shutil.copy2(k_dst, raw_dir / k_name)
                if sig_kernel:
                    (sig_dir / f"{sha256_hex(pe_k)}.sig").write_bytes(sig_k)
                    signed_k = attached_root / "x86_64" / k_name
                    r = self.run_tool("attach", "--sig-dir", str(sig_dir), "--cert", str(self.root_crt), str(k_dst), str(signed_k))
                    self.assertEqual(r.returncode, 0, r.stderr)
                    b = signed_k.read_bytes()
                    verified_entries.append({
                        "package": "linux-omarchy",
                        "arch": "x86_64",
                        "file": k_name,
                        "raw_sha256": sha256_hex(pe_k),
                        "signed_sha256": ("0" * 64) if tamper_digest else sha256_hex(b),
                        "signed_size": len(b),
                    })
            if write_boot:
                b_dst = wd / "build-output" / "edge" / "x86_64" / b_name
                write_systemd_boot_pkg(b_dst, pe_b)
                shutil.copy2(b_dst, raw_dir / b_name)
                if sig_boot:
                    (sig_dir / f"{sha256_hex(pe_b)}.sig").write_bytes(sig_b)
                    signed_b = attached_root / "x86_64" / b_name
                    r = self.run_tool("attach", "--sig-dir", str(sig_dir), "--cert", str(self.root_crt), str(b_dst), str(signed_b))
                    self.assertEqual(r.returncode, 0, r.stderr)
                    b = signed_b.read_bytes()
                    verified_entries.append({
                        "package": "systemd-boot-omarchy-signed",
                        "arch": "x86_64",
                        "file": b_name,
                        "raw_sha256": sha256_hex(pe_b),
                        "signed_sha256": ("0" * 64) if tamper_digest else sha256_hex(b),
                        "signed_size": len(b),
                    })
            if verified_entries:
                with tarfile.open(verified_dir / "efi-attached.tar", "w") as tf:
                    for item in verified_entries:
                        rel = f"{item['arch']}/{item['file']}"
                        tf.add(attached_root / rel, arcname=rel)
                (verified_dir / "efi-verified.json").write_text(json.dumps(verified_entries))

            if isinstance(sources, str):
                (wd / "sources.jsonl").write_text(sources)
            else:
                (wd / "sources.jsonl").write_text("".join(json.dumps(s) + "\n" for s in sources))
            (wd / "matrix.json").write_text(json.dumps({"include": matrix_include}))

            sudo_stub = wd / "stubbin" / "sudo"
            sudo_stub.write_text("#!/bin/sh\necho sudo-called >> stub_sudo.log\nexit 0\n")
            sudo_stub.chmod(0o755)

            env = dict(os.environ)
            env["PATH"] = f"{wd / 'stubbin'}:{env['PATH']}"
            env["GITHUB_SHA"] = "deadbeef"
            env["GITHUB_SERVER_URL"] = "https://github.com"
            env["GITHUB_REPOSITORY"] = "omacom/omarchy-pkgs"
            env["GITHUB_RUN_ID"] = "12345"
            env["GITHUB_EVENT_NAME"] = event_name
            env["OMARCHY_PUBLISH_PREFIX"] = ""
            env["EFI_VERIFIED_DIR"] = str(verified_dir)
            res = subprocess.run(["bash", "-c", script], cwd=wd, env=env, text=True, capture_output=True)
            return res, wd, raw_dir

        m_k = {"package": "linux-omarchy", "arch": "x86_64", "channels": "edge", "publish_arches": "x86_64"}
        m_b = {"package": "systemd-boot-omarchy-signed", "arch": "x86_64", "channels": "edge", "publish_arches": "x86_64"}

        # 1. Only linux-omarchy
        res, wd, raw_dir = run_step(
            "only_k",
            [m_k],
            [{"package": "linux-omarchy", "arch": "x86_64", "source": "pr-artifact"}],
            write_kernel=True,
            sig_kernel=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw_dir / k_name), str(wd / "build-output/edge/x86_64" / k_name)).returncode,
            0,
        )

        # 2. Only systemd-boot-omarchy-signed
        res, wd, raw_dir = run_step(
            "only_b",
            [m_b],
            [{"package": "systemd-boot-omarchy-signed", "arch": "x86_64", "source": "pr-artifact"}],
            write_boot=True,
            sig_boot=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw_dir / b_name), str(wd / "build-output/edge/x86_64" / b_name)).returncode,
            0,
        )

        # 3. Both linux-omarchy and systemd-boot-omarchy-signed
        res, wd, raw_dir = run_step(
            "both",
            [m_k, m_b],
            [
                {"package": "linux-omarchy", "arch": "x86_64", "source": "pr-artifact"},
                {"package": "systemd-boot-omarchy-signed", "arch": "x86_64", "source": "rebuild"},
            ],
            write_kernel=True,
            write_boot=True,
            sig_kernel=True,
            sig_boot=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw_dir / k_name), str(wd / "build-output/edge/x86_64" / k_name)).returncode,
            0,
        )
        self.assertEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw_dir / b_name), str(wd / "build-output/edge/x86_64" / b_name)).returncode,
            0,
        )

        # 4. Mixed: one already-published (no staged archive), one collected -> signs collected only
        res, wd, raw_dir = run_step(
            "mixed_already",
            [m_k, m_b],
            [
                {"package": "linux-omarchy", "arch": "x86_64", "source": "already-published"},
                {"package": "systemd-boot-omarchy-signed", "arch": "x86_64", "source": "pr-artifact"},
            ],
            write_boot=True,
            sig_boot=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw_dir / b_name), str(wd / "build-output/edge/x86_64" / b_name)).returncode,
            0,
        )

        # 5. Missing .sig for systemd-boot-omarchy-signed fails closed with accurate package in publish-record.json
        res, wd, raw_dir = run_step(
            "missing_sig",
            [m_b],
            [{"package": "systemd-boot-omarchy-signed", "arch": "x86_64", "source": "pr-artifact"}],
            write_boot=True,
            sig_boot=False,
        )
        self.assertNotEqual(res.returncode, 0)
        rec = json.loads((wd / "publish-record.json").read_text())
        self.assertTrue(any(s["package"] == "systemd-boot-omarchy-signed" and s["source"] == "efi-sign-failed" for s in rec["sources"]))
        self.assertEqual((raw_dir / b_name).read_bytes(), (wd / "build-output/edge/x86_64" / b_name).read_bytes())

        # 6. Both collected, but linux-omarchy pkg missing -> fails closed
        res, wd, _ = run_step(
            "missing_k_pkg",
            [m_k, m_b],
            [
                {"package": "linux-omarchy", "arch": "x86_64", "source": "pr-artifact"},
                {"package": "systemd-boot-omarchy-signed", "arch": "x86_64", "source": "pr-artifact"},
            ],
            write_kernel=False,
            write_boot=True,
            sig_boot=True,
        )
        self.assertNotEqual(res.returncode, 0)
        rec = json.loads((wd / "publish-record.json").read_text())
        self.assertTrue(any(s["source"] == "efi-sign-failed" for s in rec["sources"]))

        # 7. Planned x86_64 EFI package missing its row in sources.jsonl -> fails closed even with staged archive
        res, wd, _ = run_step(
            "missing_source_row",
            [m_b],
            [],
            write_boot=True,
            sig_boot=False,
        )
        self.assertNotEqual(res.returncode, 0)
        rec = json.loads((wd / "publish-record.json").read_text())
        self.assertTrue(any(s["package"] == "systemd-boot-omarchy-signed" and s["source"] == "efi-sign-failed" for s in rec["sources"]))

        # 8. already-published row WITH a staged unsigned archive on disk and no .sig -> fails closed (never skips signing)
        res, wd, _ = run_step(
            "already_pub_with_staged_file",
            [m_b],
            [{"package": "systemd-boot-omarchy-signed", "arch": "x86_64", "source": "already-published"}],
            write_boot=True,
            sig_boot=False,
        )
        self.assertNotEqual(res.returncode, 0)
        rec = json.loads((wd / "publish-record.json").read_text())
        self.assertTrue(any(s["package"] == "systemd-boot-omarchy-signed" and s["source"] == "efi-sign-failed" for s in rec["sources"]))

        # 9. Corrupt/truncated sources.jsonl -> fails closed AND still writes valid non-empty publish-record.json
        res, wd, _ = run_step(
            "corrupt_sources",
            [m_b],
            "{\"package\":\"systemd-boot-omarchy-signed\"",
            write_boot=True,
            sig_boot=True,
        )
        self.assertNotEqual(res.returncode, 0)
        rec = json.loads((wd / "publish-record.json").read_text())
        self.assertTrue(any(s["source"] == "efi-sign-failed" for s in rec["sources"]))
        self.assertEqual(rec["plan"], [m_b])

        # 9b. Non-object JSON row in sources.jsonl -> fails closed AND writes valid publish-record.json
        res, wd, _ = run_step(
            "non_object_sources",
            [m_b],
            json.dumps({"package": "systemd-boot-omarchy-signed", "arch": "x86_64", "source": "pr-artifact"}) + "\n\"bad\"\n",
            write_boot=True,
            sig_boot=True,
        )
        self.assertNotEqual(res.returncode, 0)
        rec = json.loads((wd / "publish-record.json").read_text())
        self.assertTrue(all(isinstance(s, dict) for s in rec["sources"]))
        self.assertTrue(any(s["source"] == "efi-sign-failed" for s in rec["sources"]))

        # 9c. Corrupt matrix.json -> fails closed AND still writes valid publish-record.json
        res, wd, _ = run_step(
            "corrupt_matrix",
            [m_b],
            [{"package": "systemd-boot-omarchy-signed", "arch": "x86_64", "source": "pr-artifact"}],
            write_boot=True,
            sig_boot=True,
        )
        (wd / "matrix.json").write_text("{not-json")
        (wd / "publish-record.json").unlink(missing_ok=True)
        env = dict(os.environ)
        env["PATH"] = f"{wd / 'stubbin'}:{env['PATH']}"
        env["GITHUB_SHA"] = "deadbeef"
        env["GITHUB_SERVER_URL"] = "https://github.com"
        env["GITHUB_REPOSITORY"] = "omacom/omarchy-pkgs"
        env["GITHUB_RUN_ID"] = "12345"
        env["GITHUB_EVENT_NAME"] = "push"
        env["OMARCHY_PUBLISH_PREFIX"] = ""
        env["EFI_VERIFIED_DIR"] = str(wd / "efi-verified")
        res_m = subprocess.run(["bash", "-c", script], cwd=wd, env=env, text=True, capture_output=True)
        self.assertNotEqual(res_m.returncode, 0)
        rec = json.loads((wd / "publish-record.json").read_text())
        self.assertEqual(rec["plan"], [])
        self.assertTrue(any(s["source"] == "efi-sign-failed" for s in rec["sources"]))

        # 9d. Empty (0-byte) matrix.json -> fails closed AND writes valid publish-record.json
        (wd / "matrix.json").write_text("")
        (wd / "publish-record.json").unlink(missing_ok=True)
        res_empty = subprocess.run(["bash", "-c", script], cwd=wd, env=env, text=True, capture_output=True)
        self.assertNotEqual(res_empty.returncode, 0)
        rec = json.loads((wd / "publish-record.json").read_text())
        self.assertEqual(rec["plan"], [])
        self.assertTrue(any(s["source"] == "efi-sign-failed" for s in rec["sources"]))

        # 10. Already published with only sibling/unrelated staged archives -> skips cleanly without discovery or sudo
        res, wd, _ = run_step(
            "already_pub_clean",
            [m_k],
            [{"package": "linux-omarchy", "arch": "x86_64", "source": "already-published"}],
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertFalse((wd / "stub_sudo.log").exists())
        # Sibling linux-omarchy-eevdf archive must not trigger find-targets decompression
        (wd / "build-output/edge/x86_64/linux-omarchy-eevdf-1:7.3.6-6-x86_64.pkg.tar.zst").write_bytes(b"not-decompressed")
        res_sib = subprocess.run(["bash", "-c", script], cwd=wd, env=env, text=True, capture_output=True)
        self.assertEqual(res_sib.returncode, 0, res_sib.stderr + res_sib.stdout)
        self.assertFalse((wd / "stub_sudo.log").exists())

        # 11. workflow_dispatch with a staged unsigned EFI package fails closed
        res_wd, wd_wd, raw_wd = run_step(
            "workflow_dispatch_refused",
            [m_k],
            [{"package": "linux-omarchy", "arch": "x86_64", "source": "pr-artifact"}],
            write_kernel=True,
            sig_kernel=True,
            event_name="workflow_dispatch",
        )
        self.assertNotEqual(res_wd.returncode, 0)
        self.assertIn("merged PR push", res_wd.stdout + res_wd.stderr)
        self.assertEqual((raw_wd / k_name).read_bytes(), (wd_wd / "build-output/edge/x86_64" / k_name).read_bytes())

        # 12. Digest mismatch between efi-verified.json and efi-attached.tar fails closed
        res_td, wd_td, raw_td = run_step(
            "tampered_digest_refused",
            [m_k],
            [{"package": "linux-omarchy", "arch": "x86_64", "source": "pr-artifact"}],
            write_kernel=True,
            sig_kernel=True,
            tamper_digest=True,
        )
        self.assertNotEqual(res_td.returncode, 0)
        self.assertIn("digest mismatch", res_td.stdout + res_td.stderr)
        self.assertEqual((raw_td / k_name).read_bytes(), (wd_td / "build-output/edge/x86_64" / k_name).read_bytes())

    def test_aarch64_attach_verify_find_targets_and_cross_arch_rejection(self) -> None:
        pe_aa64_boot = build_minimal_pe64(b"\x1f\x20\x03\xd5" * 192, machine=0xAA64)
        pe_aa64_kern = build_minimal_pe64(b"\x1f\x20\x03\xd5" * 128, machine=0xAA64)
        pe_x64 = build_minimal_pe64(b"\x90" * 512, machine=0x8664)
        sig_boot = sign_detached(pe_aa64_boot, self.boot_key, self.boot_crt, self.tmp, tag="aa64_boot")
        sig_kern = sign_detached(pe_aa64_kern, self.boot_key, self.boot_crt, self.tmp, tag="aa64_kern")
        (self.sig_dir / f"{sha256_hex(pe_aa64_boot)}.sig").write_bytes(sig_boot)
        (self.sig_dir / f"{sha256_hex(pe_aa64_kern)}.sig").write_bytes(sig_kern)

        # Round-trip attach + verify + determinism for aarch64 systemd-boot-omarchy-signed
        raw_b = self.tmp / "systemd-boot-omarchy-signed-262.2-1-aarch64.pkg.tar.zst"
        out_b1 = self.tmp / "aa64_boot_out1.pkg.tar.zst"
        out_b2 = self.tmp / "aa64_boot_out2.pkg.tar.zst"
        write_systemd_boot_pkg(raw_b, pe_aa64_boot, arch="aarch64", include_md5=True)
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_b), str(out_b1)).returncode,
            0,
        )
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_b), str(out_b2)).returncode,
            0,
        )
        self.assertEqual(sha256_hex(out_b1.read_bytes()), sha256_hex(out_b2.read_bytes()))
        self.assertEqual(self.run_tool("verify", "--cert", str(self.root_crt), str(raw_b), str(out_b1)).returncode, 0)

        # Round-trip attach + verify for aarch64 linux-omarchy-efi-signed
        raw_k = self.tmp / "linux-omarchy-efi-signed-7.3-1-aarch64.pkg.tar.zst"
        out_k = self.tmp / "aa64_kern_out.pkg.tar.zst"
        write_pkg(
            raw_k,
            pe_aa64_kern,
            pkgname="linux-omarchy-efi-signed",
            pkgver="7.3-1",
            kver="7.3.6-28-omarchy",
            arch="aarch64",
            target_path="usr/lib/modules/7.3.6-28-omarchy/vmlinuz.efi.signed",
            include_sibling=False,
        )
        self.assertEqual(
            self.run_tool("attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_k), str(out_k)).returncode,
            0,
        )
        self.assertEqual(self.run_tool("verify", "--cert", str(self.root_crt), str(raw_k), str(out_k)).returncode, 0)

        # Cross-arch machine mismatch: AMD64 PE inside aarch64 package -> refused
        raw_wrong_machine = self.tmp / "aa64_with_x64_pe.pkg.tar.zst"
        out_wrong_machine = self.tmp / "aa64_with_x64_pe_out.pkg.tar.zst"
        write_systemd_boot_pkg(raw_wrong_machine, pe_x64, arch="aarch64")
        r_wm = self.run_tool(
            "attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt),
            str(raw_wrong_machine), str(out_wrong_machine),
        )
        self.assertNotEqual(r_wm.returncode, 0)
        self.assertIn("ARM64", r_wm.stderr)

        # Cross-arch path mismatch: x64 loader inside aarch64 package -> refused
        raw_wrong_path = self.tmp / "aa64_with_x64_path.pkg.tar.zst"
        out_wrong_path = self.tmp / "aa64_with_x64_path_out.pkg.tar.zst"
        write_systemd_boot_pkg(
            raw_wrong_path,
            pe_aa64_boot,
            arch="aarch64",
            target_path="usr/lib/systemd/boot/efi/systemd-bootx64.efi.signed",
        )
        r_wp = self.run_tool(
            "attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt),
            str(raw_wrong_path), str(out_wrong_path),
        )
        self.assertNotEqual(r_wp.returncode, 0)
        self.assertIn("unexpected EFI target", r_wp.stderr)

        # Wrong kernel path (vmlinuz instead of vmlinuz.efi.signed) in linux-omarchy-efi-signed -> refused
        raw_wrong_kpath = self.tmp / "aa64_efi_signed_wrong_path.pkg.tar.zst"
        out_wrong_kpath = self.tmp / "aa64_efi_signed_wrong_path_out.pkg.tar.zst"
        write_pkg(
            raw_wrong_kpath,
            pe_aa64_kern,
            pkgname="linux-omarchy-efi-signed",
            pkgver="7.3-1",
            kver="7.3.6-28-omarchy",
            arch="aarch64",
            target_path="usr/lib/modules/7.3.6-28-omarchy/vmlinuz",
            include_sibling=False,
        )
        r_wkp = self.run_tool(
            "attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt),
            str(raw_wrong_kpath), str(out_wrong_kpath),
        )
        self.assertNotEqual(r_wkp.returncode, 0)
        self.assertIn("unexpected EFI target", r_wkp.stderr)

        # find-targets --arch aarch64 and --package filter
        d = self.tmp / "pkgs_mixed"
        d.mkdir()
        k_x64 = d / "linux-omarchy-1:7.3.6-6-x86_64.pkg.tar.zst"
        k_aa64_raw = d / "linux-omarchy-7.3.6-28-aarch64.pkg.tar.zst"
        k_aa64_signed = d / "linux-omarchy-efi-signed-7.3-1-aarch64.pkg.tar.zst"
        b_aa64 = d / "systemd-boot-omarchy-signed-262.2-1-aarch64.pkg.tar.zst"
        write_pkg(k_x64, pe_x64, arch="x86_64")
        write_pkg(k_aa64_raw, pe_aa64_kern, arch="aarch64")
        write_pkg(
            k_aa64_signed,
            pe_aa64_kern,
            pkgname="linux-omarchy-efi-signed",
            pkgver="7.3-1",
            kver="7.3.6-28-omarchy",
            arch="aarch64",
            target_path="usr/lib/modules/7.3.6-28-omarchy/vmlinuz.efi.signed",
            include_sibling=False,
        )
        write_systemd_boot_pkg(b_aa64, pe_aa64_boot, arch="aarch64")

        r_aa = self.run_tool("find-targets", "--arch", "aarch64", str(d))
        self.assertEqual(r_aa.returncode, 0, r_aa.stderr)
        self.assertEqual(r_aa.stdout.strip().splitlines(), [str(k_aa64_signed), str(b_aa64)])

        r_pkg = self.run_tool(
            "find-targets",
            "--arch", "aarch64",
            "--package", "systemd-boot-omarchy-signed",
            "--with-pkgname",
            "--require", "systemd-boot-omarchy-signed",
            str(d),
        )
        self.assertEqual(r_pkg.returncode, 0, r_pkg.stderr)
        self.assertEqual(r_pkg.stdout.strip().splitlines(), [f"systemd-boot-omarchy-signed\t{b_aa64}"])

    def test_publish_workflow_efi_sign_step_handles_aarch64_efi_packages(self) -> None:
        wf = yaml.safe_load((ROOT / ".github" / "workflows" / "publish.yml").read_text())
        steps = wf["jobs"]["publish"]["steps"]
        step = next(s for s in steps if s.get("name") == "Install verified EFI packages")
        step_if = step.get("if", "")
        if_pkgs = set(
            re.findall(
                r"contains\(fromJSON\(needs\.changes\.outputs\.matrix\)\.include\.\*\.package,\s*'([^']+)'\)",
                step_if,
            )
        )
        self.assertEqual(
            if_pkgs,
            {"linux-omarchy", "linux-omarchy-efi-signed", "systemd-boot-omarchy-signed"},
            f"Attach and verify EFI signatures step `if:` must match all EFI packages, got {step_if!r}",
        )
        # Ensure wrapper-only publish matrix triggers the outer step `if:` condition
        self.assertTrue(any(p in if_pkgs for p in ("linux-omarchy-efi-signed",)))
        script = step["run"]

        pe_x64 = build_minimal_pe64(b"\x90" * 768, machine=0x8664)
        pe_aa64 = build_minimal_pe64(b"\x1f\x20\x03\xd5" * 192, machine=0xAA64)
        pe_aa64_kern = build_minimal_pe64(b"\x1f\x20\x03\xd5" * 256, machine=0xAA64)
        sig_x64 = sign_detached(pe_x64, self.boot_key, self.boot_crt, self.tmp, tag="wf_aa_x64")
        sig_aa64 = sign_detached(pe_aa64, self.boot_key, self.boot_crt, self.tmp, tag="wf_aa_aa64")
        sig_aa64_kern = sign_detached(pe_aa64_kern, self.boot_key, self.boot_crt, self.tmp, tag="wf_aa_kern")
        b_x64 = "systemd-boot-omarchy-signed-262.2-1-x86_64.pkg.tar.zst"
        b_aa64 = "systemd-boot-omarchy-signed-262.2-1-aarch64.pkg.tar.zst"
        k_aa64_raw = "linux-omarchy-7.3.6-28-aarch64.pkg.tar.zst"
        k_aa64_signed = "linux-omarchy-efi-signed-7.3-1-aarch64.pkg.tar.zst"

        def run_aa_step(
            case_name: str,
            matrix_include: list[dict[str, str]],
            sources: list[dict[str, str]],
            *,
            write_x64: bool = False,
            write_aa64: bool = False,
            write_aa64_raw_kernel: bool = False,
            write_aa64_signed_kernel: bool = False,
            sig_x: bool = False,
            sig_a: bool = False,
            sig_ak: bool = False,
        ) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
            wd = self.tmp / f"wfaa_{case_name}"
            (wd / "bin").mkdir(parents=True)
            (wd / "release" / "efi-ca").mkdir(parents=True)
            (wd / "build-output" / "edge" / "x86_64").mkdir(parents=True)
            (wd / "build-output" / "edge" / "aarch64").mkdir(parents=True)
            (wd / "stubbin").mkdir(parents=True)
            sig_dir = wd / "sigs"
            sig_dir.mkdir()
            verified_dir = wd / "efi-verified"
            verified_dir.mkdir()
            attached_root = wd / "attached-stage"
            (attached_root / "x86_64").mkdir(parents=True)
            (attached_root / "aarch64").mkdir(parents=True)

            (wd / "bin" / "efi-sign-pkg").symlink_to(TOOL)
            shutil.copy2(self.root_crt, wd / "release" / "efi-ca" / "root.pem")

            raw_dir = wd / "raw"
            raw_dir.mkdir()
            verified_entries = []
            def stage(pkg_name: str, arch: str, fname: str, dst: Path, pe: bytes, sig: bytes, ok: bool) -> None:
                shutil.copy2(dst, raw_dir / fname)
                if ok:
                    (sig_dir / f"{sha256_hex(pe)}.sig").write_bytes(sig)
                    out_p = attached_root / arch / fname
                    r = self.run_tool("attach", "--sig-dir", str(sig_dir), "--cert", str(self.root_crt), str(dst), str(out_p))
                    self.assertEqual(r.returncode, 0, r.stderr)
                    b = out_p.read_bytes()
                    verified_entries.append({
                        "package": pkg_name,
                        "arch": arch,
                        "file": fname,
                        "raw_sha256": sha256_hex(pe),
                        "signed_sha256": sha256_hex(b),
                        "signed_size": len(b),
                    })
            if write_x64:
                dst = wd / "build-output" / "edge" / "x86_64" / b_x64
                write_systemd_boot_pkg(dst, pe_x64, arch="x86_64")
                stage("systemd-boot-omarchy-signed", "x86_64", b_x64, dst, pe_x64, sig_x64, sig_x)
            if write_aa64:
                dst = wd / "build-output" / "edge" / "aarch64" / b_aa64
                write_systemd_boot_pkg(dst, pe_aa64, arch="aarch64")
                stage("systemd-boot-omarchy-signed", "aarch64", b_aa64, dst, pe_aa64, sig_aa64, sig_a)
            if write_aa64_raw_kernel:
                dst = wd / "build-output" / "edge" / "aarch64" / k_aa64_raw
                write_pkg(dst, pe_aa64, arch="aarch64")
                shutil.copy2(dst, raw_dir / k_aa64_raw)
            if write_aa64_signed_kernel:
                dst = wd / "build-output" / "edge" / "aarch64" / k_aa64_signed
                write_pkg(
                    dst,
                    pe_aa64_kern,
                    pkgname="linux-omarchy-efi-signed",
                    pkgver="7.3-1",
                    kver="7.3.6-28-omarchy",
                    arch="aarch64",
                    target_path="usr/lib/modules/7.3.6-28-omarchy/vmlinuz.efi.signed",
                    include_sibling=False,
                )
                stage("linux-omarchy-efi-signed", "aarch64", k_aa64_signed, dst, pe_aa64_kern, sig_aa64_kern, sig_ak)
            if verified_entries:
                with tarfile.open(verified_dir / "efi-attached.tar", "w") as tf:
                    for item in verified_entries:
                        rel = f"{item['arch']}/{item['file']}"
                        tf.add(attached_root / rel, arcname=rel)
                (verified_dir / "efi-verified.json").write_text(json.dumps(verified_entries))

            (wd / "sources.jsonl").write_text("".join(json.dumps(s) + "\n" for s in sources))
            (wd / "matrix.json").write_text(json.dumps({"include": matrix_include}))

            sudo_stub = wd / "stubbin" / "sudo"
            sudo_stub.write_text("#!/bin/sh\necho sudo-called >> stub_sudo.log\nexit 0\n")
            sudo_stub.chmod(0o755)

            env = dict(os.environ)
            env["PATH"] = f"{wd / 'stubbin'}:{env['PATH']}"
            env["GITHUB_SHA"] = "deadbeef"
            env["GITHUB_SERVER_URL"] = "https://github.com"
            env["GITHUB_REPOSITORY"] = "omacom/omarchy-pkgs"
            env["GITHUB_RUN_ID"] = "12345"
            env["GITHUB_EVENT_NAME"] = "push"
            env["OMARCHY_PUBLISH_PREFIX"] = ""
            env["EFI_VERIFIED_DIR"] = str(verified_dir)
            res = subprocess.run(["bash", "-c", script], cwd=wd, env=env, text=True, capture_output=True)
            return res, wd, raw_dir

        m_bx = {"package": "systemd-boot-omarchy-signed", "arch": "x86_64", "channels": "edge", "publish_arches": "x86_64"}
        m_ba = {"package": "systemd-boot-omarchy-signed", "arch": "aarch64", "channels": "edge", "publish_arches": "aarch64"}
        m_ka = {"package": "linux-omarchy-efi-signed", "arch": "aarch64", "channels": "edge", "publish_arches": "aarch64"}

        # 1. Combined x86_64 + aarch64 EFI packages alongside unsigned aarch64 linux-omarchy (Limine raw Image)
        res, wd, raw_dir = run_aa_step(
            "both_arches",
            [m_bx, m_ba, m_ka],
            [
                {"package": "systemd-boot-omarchy-signed", "arch": "x86_64", "source": "pr-artifact"},
                {"package": "systemd-boot-omarchy-signed", "arch": "aarch64", "source": "pr-artifact"},
                {"package": "linux-omarchy-efi-signed", "arch": "aarch64", "source": "pr-artifact"},
            ],
            write_x64=True,
            write_aa64=True,
            write_aa64_raw_kernel=True,
            write_aa64_signed_kernel=True,
            sig_x=True,
            sig_a=True,
            sig_ak=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw_dir / b_x64), str(wd / "build-output/edge/x86_64" / b_x64)).returncode,
            0,
        )
        self.assertEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw_dir / b_aa64), str(wd / "build-output/edge/aarch64" / b_aa64)).returncode,
            0,
        )
        self.assertEqual(
            self.run_tool("verify", "--cert", str(self.root_crt), str(raw_dir / k_aa64_signed), str(wd / "build-output/edge/aarch64" / k_aa64_signed)).returncode,
            0,
        )
        # aarch64 linux-omarchy carries raw ARM64 Image for Limine and stays untouched
        self.assertEqual((raw_dir / k_aa64_raw).read_bytes(), (wd / "build-output/edge/aarch64" / k_aa64_raw).read_bytes())

        # 2. Missing .sig for aarch64 systemd-boot-omarchy-signed fails closed with arch=aarch64
        res, wd, raw_dir = run_aa_step(
            "missing_aa64_sig",
            [m_ba],
            [{"package": "systemd-boot-omarchy-signed", "arch": "aarch64", "source": "pr-artifact"}],
            write_aa64=True,
            sig_a=False,
        )
        self.assertNotEqual(res.returncode, 0)
        rec = json.loads((wd / "publish-record.json").read_text())
        self.assertTrue(
            any(
                s["package"] == "systemd-boot-omarchy-signed"
                and s["arch"] == "aarch64"
                and s["source"] == "efi-sign-failed"
                for s in rec["sources"]
            )
        )
        self.assertEqual((raw_dir / b_aa64).read_bytes(), (wd / "build-output/edge/aarch64" / b_aa64).read_bytes())

        # 3. Missing .sig for aarch64 linux-omarchy-efi-signed fails closed with arch=aarch64
        res, wd, raw_dir = run_aa_step(
            "missing_aa64_kernel_sig",
            [m_ka],
            [{"package": "linux-omarchy-efi-signed", "arch": "aarch64", "source": "pr-artifact"}],
            write_aa64_signed_kernel=True,
            sig_ak=False,
        )
        self.assertNotEqual(res.returncode, 0)
        rec = json.loads((wd / "publish-record.json").read_text())
        self.assertTrue(
            any(
                s["package"] == "linux-omarchy-efi-signed"
                and s["arch"] == "aarch64"
                and s["source"] == "efi-sign-failed"
                for s in rec["sources"]
            )
        )
        self.assertEqual((raw_dir / k_aa64_signed).read_bytes(), (wd / "build-output/edge/aarch64" / k_aa64_signed).read_bytes())

    def test_inspect_reports_unsigned_sha256_and_sig_status(self) -> None:
        pe_aa64 = build_minimal_pe64(b"aarch64-inspect-test", machine=0xAA64)
        expected_sha = sha256_hex(pe_aa64)
        target = "usr/lib/modules/7.3.6-32-omarchy/vmlinuz.efi.signed"
        raw_pkg = self.tmp / "linux-omarchy-efi-signed-7.3-7-aarch64.pkg.tar.zst"
        write_pkg(
            raw_pkg,
            pe_aa64,
            pkgname="linux-omarchy-efi-signed",
            pkgver="7.3-7",
            arch="aarch64",
            target_path=target,
            include_sibling=False,
        )

        # Without --sig-dir
        res = self.run_tool("inspect", str(raw_pkg))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            res.stdout.strip(),
            f"linux-omarchy-efi-signed\taarch64\t{target}\t{expected_sha}",
        )

        # With --sig-dir when signature is missing
        res = self.run_tool("inspect", "--sig-dir", str(self.sig_dir), str(raw_pkg))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            res.stdout.strip(),
            f"linux-omarchy-efi-signed\taarch64\t{target}\t{expected_sha}\tmissing",
        )

        # With --sig-dir when signature is present
        sig_bytes = sign_detached(pe_aa64, self.boot_key, self.boot_crt, self.tmp)
        (self.sig_dir / f"{expected_sha}.sig").write_bytes(sig_bytes)
        res = self.run_tool("inspect", "--sig-dir", str(self.sig_dir), str(raw_pkg))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            res.stdout.strip(),
            f"linux-omarchy-efi-signed\taarch64\t{target}\t{expected_sha}\tpresent",
        )

        # Already-signed package is rejected
        signed_pkg = self.tmp / "signed.pkg.tar.zst"
        attach_res = self.run_tool(
            "attach", "--sig-dir", str(self.sig_dir), "--cert", str(self.root_crt), str(raw_pkg), str(signed_pkg)
        )
        self.assertEqual(attach_res.returncode, 0, attach_res.stderr)
        res = self.run_tool("inspect", str(signed_pkg))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("already signed", res.stderr)

    def test_build_pr_reused_artifact_reports_efi_signature_status(self) -> None:
        wf = yaml.safe_load((ROOT / ".github/workflows/build-pr.yml").read_text())
        list_steps = [
            s["run"]
            for s in wf["jobs"]["changes"]["steps"]
            if s.get("id") == "list" and s.get("run")
        ]
        self.assertEqual(len(list_steps), 1)
        list_script = list_steps[0]

        pe_aa64 = build_minimal_pe64(b"aarch64-reused-artifact-test", machine=0xAA64)
        expected_sha = sha256_hex(pe_aa64)
        target = "usr/lib/modules/7.3.6-32-omarchy/vmlinuz.efi.signed"
        raw_pkg = self.tmp / "linux-omarchy-efi-signed-7.3-7-aarch64.pkg.tar.zst"
        write_pkg(
            raw_pkg,
            pe_aa64,
            pkgname="linux-omarchy-efi-signed",
            pkgver="7.3-7",
            arch="aarch64",
            target_path=target,
            include_sibling=False,
        )

        # Pack the package inside packages.tar inside artifact.zip (exact upload-artifact format)
        pkg_tar = self.tmp / "packages.tar"
        with tarfile.open(pkg_tar, "w") as tf:
            tf.add(raw_pkg, arcname=raw_pkg.name)
        art_zip = self.tmp / "reused-artifact.zip"
        with zipfile.ZipFile(art_zip, "w") as zf:
            zf.write(pkg_tar, arcname="packages.tar")

        # Create a fixture git repo with base -> PR unsigned commit -> PR signed commit
        repo = self.tmp / "repo"
        (repo / "bin").mkdir(parents=True)
        (repo / "helpers").mkdir(parents=True)
        (repo / "pkgbuilds" / "linux-omarchy-efi-signed").mkdir(parents=True)
        (repo / "release" / "efi-signatures").mkdir(parents=True)
        shutil.copy2(TOOL, repo / "bin" / "efi-sign-pkg")
        shutil.copy2(ROOT / "helpers" / "artifact-helpers.sh", repo / "helpers" / "artifact-helpers.sh")
        bm = repo / "bin" / "build-matrix"
        bm.write_text(
            '#!/bin/bash\n'
            'cat >/dev/null\n'
            'echo \'{"include":[{"package":"linux-omarchy-efi-signed","arch":"aarch64","channels":"edge","publish_arches":"aarch64"}]}\'\n'
        )
        bm.chmod(0o755)
        (repo / "pkgbuilds" / "linux-omarchy-efi-signed" / "PKGBUILD").write_text("pkgver=7.3\npkgrel=6\n")
        (repo / "release" / "efi-signatures" / "README.md").write_text("sigs\n")

        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", "init", "-q", "-b", "master"], cwd=repo, env=git_env, check=True)
        subprocess.run(["git", "add", "."], cwd=repo, env=git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, env=git_env, check=True)
        base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

        (repo / "pkgbuilds" / "linux-omarchy-efi-signed" / "PKGBUILD").write_text("pkgver=7.3\npkgrel=7\n")
        subprocess.run(["git", "add", "."], cwd=repo, env=git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "bump 7.3-7"], cwd=repo, env=git_env, check=True)
        head_unsigned = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

        (repo / "release" / "efi-signatures" / f"{expected_sha}.sig").write_bytes(b"fake-sig")
        subprocess.run(["git", "add", "."], cwd=repo, env=git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add detached sig"], cwd=repo, env=git_env, check=True)
        head_signed = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

        # Check out base tooling and overlay only pkgbuilds/ (exact build-pr.yml changes job setup)
        subprocess.run(["git", "checkout", "-q", base_sha], cwd=repo, env=git_env, check=True)
        subprocess.run(["git", "checkout", "-q", head_signed, "--", "pkgbuilds/"], cwd=repo, env=git_env, check=True)

        stubs = self.tmp / "stubs"
        stubs.mkdir()
        gh_stub = stubs / "gh"
        gh_stub.write_text(
            "#!/bin/bash\n"
            "printf 'pkgbuilds/linux-omarchy-efi-signed/PKGBUILD\\nrelease/efi-signatures/%s.sig\\n'\n"
            % expected_sha
        )
        gh_stub.chmod(0o755)
        curl_stub = stubs / "curl"
        curl_stub.write_text(
            f"#!/bin/bash\n"
            f'out=""\n'
            f'for ((i=1; i<=$#; i++)); do\n'
            f'  if [[ "${{!i}}" == "-o" ]]; then j=$((i+1)); out="${{!j}}"; fi\n'
            f'done\n'
            f'if [[ -n "$out" ]]; then\n'
            f'  cp {str(art_zip)!r} "$out"\n'
            f'else\n'
            f'  printf \'{{"artifacts":[{{"expired":false,"created_at":"2026-12-05T00:00:00Z","archive_download_url":"https://example.invalid/artifact.zip","workflow_run":{{"head_sha":"%s"}}}}]}}\' "$PR_HEAD_SHA"\n'
            f'fi\n'
        )
        curl_stub.chmod(0o755)
        if shutil.which("unzip") is None:
            unzip_stub = stubs / "unzip"
            unzip_stub.write_text(
                "#!/bin/bash\n"
                'zipfile=""; dest="."\n'
                'while (($#)); do\n'
                '  case "$1" in -d) dest="$2"; shift 2 ;; -*) shift ;; *) zipfile="$1"; shift ;; esac\n'
                'done\n'
                'python3 -c "import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "$zipfile" "$dest"\n'
            )
            unzip_stub.chmod(0o755)

        for pr_head, expected_status in (
            (head_unsigned, "missing"),
            (head_signed, "present in PR"),
        ):
            gh_out = self.tmp / f"gh-out-{expected_status.replace(' ', '_')}"
            gh_summary = self.tmp / f"gh-sum-{expected_status.replace(' ', '_')}"
            gh_out.write_text("")
            gh_summary.write_text("")
            env = {
                **os.environ,
                "PATH": f"{stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_REPOSITORY": "omacom/omarchy-pkgs",
                "GITHUB_OUTPUT": str(gh_out),
                "GITHUB_STEP_SUMMARY": str(gh_summary),
                "GH_TOKEN": "test-token",
                "INPUT_PACKAGES": "",
                "PR_NUMBER": "4803",
                "PR_BASE_SHA": base_sha,
                "PR_HEAD_SHA": pr_head,
            }
            r = subprocess.run(["bash", "-c", list_script], cwd=repo, env=env, text=True, capture_output=True)
            self.assertEqual(r.returncode, 0, f"stderr:\n{r.stderr}\nstdout:\n{r.stdout}")
            self.assertIn("planned=0", gh_out.read_text())
            summary = gh_summary.read_text()
            self.assertIn("### Detached EFI signature status", summary)
            self.assertIn(
                f"| `linux-omarchy-efi-signed` | `aarch64` | `{target}` | `{expected_sha}` | `release/efi-signatures/{expected_sha}.sig` ({expected_status}) |",
                summary,
            )


    def test_publish_workflow_efi_jobs_and_separation_of_duties(self) -> None:
        wf = yaml.safe_load((ROOT / ".github" / "workflows" / "publish.yml").read_text())
        jobs = wf["jobs"]

        sign_job = jobs["sign-efi"]
        attach_job = jobs["attach-efi"]
        verify_job = jobs["verify-efi"]
        pub_job = jobs["publish"]
        res_job = jobs["result"]
        db_job = jobs["database"]

        # sign-efi holds the release identity only; never secrets, sbsigntool, or docker
        self.assertEqual(sign_job["environment"], "release")
        self.assertEqual(sign_job["permissions"]["id-token"], "write")
        self.assertIn("github.event_name == 'push'", sign_job["if"])
        self.assertIn("needs.changes.outputs.efi_count != '0'", sign_job["if"])
        sign_yaml = yaml.safe_dump(sign_job)
        self.assertNotIn("secrets.", sign_yaml)
        self.assertNotIn("sbsigntool", sign_yaml)
        self.assertNotIn("docker", sign_yaml)
        ts = next(st for st in sign_job["steps"] if str(st.get("uses", "")).startswith("tailscale/github-action@"))
        self.assertIs(ts["with"]["use-cache"], False)
        self.assertEqual(len(ts["with"]["sha256sum"]), 64)

        # attach-efi and verify-efi are separate unprivileged jobs with no env/OIDC/secrets
        for j in (attach_job, verify_job):
            self.assertNotIn("environment", j)
            self.assertNotIn("id-token", j.get("permissions", {}))
            self.assertNotIn("secrets.", yaml.safe_dump(j))
        self.assertIn("sign-efi", attach_job["needs"])
        self.assertIn("attach-efi", verify_job["needs"])
        self.assertIn("bin/efi-sign-pkg attach", yaml.safe_dump(attach_job))
        self.assertIn("efi-attached.tar", yaml.safe_dump(attach_job))
        self.assertIn("bin/efi-sign-pkg verify", yaml.safe_dump(verify_job))

        # sign-efi, attach-efi, and verify-efi must NOT use !cancelled() (preserves implicit success())
        for j in (sign_job, attach_job, verify_job):
            self.assertNotIn("cancelled()", j["if"])
        self.assertIn("bin/efi-sign-pkg unpack-attached", yaml.safe_dump(verify_job))
        self.assertIn("bin/efi-sign-pkg unpack-attached", yaml.safe_dump(pub_job))

        # publish, database, and result gate on all 3 EFI jobs
        for efi_j in ("sign-efi", "attach-efi", "verify-efi"):
            self.assertIn(efi_j, pub_job["needs"])
            self.assertIn(f"needs.{efi_j}.result == 'success'", pub_job["if"])
            self.assertIn(efi_j, db_job["needs"])
            self.assertIn(f"needs.{efi_j}.result == 'success'", db_job["if"])
            self.assertIn(efi_j, res_job["needs"])
        self.assertIn("publish", res_job["needs"])
        self.assertNotIn("release/efi-signatures", yaml.safe_dump(pub_job))
        collect = next(st for st in pub_job["steps"] if st.get("name") == "Collect artifacts")
        self.assertIn("efi-verified.json", collect["run"])
        self.assertIn("/actions/runs/$efi_run_id/artifacts", collect["run"])

    def test_sign_and_fetch_subcommands_roundtrip_and_refusals(self) -> None:
        loader = importlib.machinery.SourceFileLoader("efi_sign_pkg_mod", str(TOOL))
        spec = importlib.util.spec_from_loader("efi_sign_pkg_mod", loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        pe_x64 = build_minimal_pe64(b"\x90" * 512, machine=0x8664)
        pe_aa64 = build_minimal_pe64(b"\x1f\x20\x03\xd5" * 192, machine=0xAA64)
        sig_x64 = sign_detached(pe_x64, self.boot_key, self.boot_crt, self.tmp, tag="srv_x64")
        sig_aa64 = sign_detached(pe_aa64, self.boot_key, self.boot_crt, self.tmp, tag="srv_aa64")

        k_pkg = self.tmp / "linux-omarchy-1:7.3.6-11-x86_64.pkg.tar.zst"
        b_pkg = self.tmp / "systemd-boot-omarchy-signed-262.2-1-aarch64.pkg.tar.zst"
        write_pkg(k_pkg, pe_x64)
        write_systemd_boot_pkg(b_pkg, pe_aa64, arch="aarch64")
        k_bytes, b_bytes = k_pkg.read_bytes(), b_pkg.read_bytes()

        tree_k = "a" * 40
        tree_b = "b" * 40
        merge_sha = "c" * 40
        pr_head_k = "1" * 40
        pr_head_b = "2" * 40

        oidc_calls: list[str] = []
        signer_calls: list[tuple[str, dict]] = []
        signer_override: dict[str, tuple[int, bytes]] = {}
        fetch_tamper = {"enabled": False}

        idx_k = json.dumps({
            "packages": [{"file": k_pkg.name, "sha256": sha256_hex(k_bytes), "size": len(k_bytes)}]
        }).encode()
        idx_b = json.dumps({
            "packages": [{"file": b_pkg.name, "sha256": sha256_hex(b_bytes), "size": len(b_bytes)}]
        }).encode()

        def dispatch(method: str, path: str, headers, body: bytes):
            parsed = urllib.parse.urlparse(path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/oidc":
                aud = (qs.get("audience") or [""])[0]
                oidc_calls.append(aud)
                return 200, {"Content-Type": "application/json"}, json.dumps({"value": f"tok-{len(oidc_calls)}"}).encode()
            if parsed.path == "/v1/efi" and method == "POST":
                req = json.loads(body)
                auth = headers.get("Authorization", "")
                signer_calls.append((auth, req))
                if "resp" in signer_override:
                    return signer_override["resp"]
                if req["artifact_id"] == 101:
                    return 200, {"Content-Type": "application/json"}, json.dumps({
                        "policy": "2026-12-06.2",
                        "signatures": [{
                            "package": k_pkg.name,
                            "target_path": "usr/lib/modules/7.3.6-11-omarchy/vmlinuz",
                            "raw_sha256": sha256_hex(pe_x64),
                            "authenticode_sha256": "e" * 64,
                            "signature": base64.b64encode(sig_x64).decode("ascii"),
                        }],
                    }).encode()
                if req["artifact_id"] == 202:
                    return 200, {"Content-Type": "application/json"}, json.dumps({
                        "policy": "2026-12-06.2",
                        "signatures": [{
                            "package": b_pkg.name,
                            "target_path": "usr/lib/systemd/boot/efi/systemd-bootaa64.efi.signed",
                            "raw_sha256": sha256_hex(pe_aa64),
                            "authenticode_sha256": "f" * 64,
                            "signature": base64.b64encode(sig_aa64).decode("ascii"),
                        }],
                    }).encode()
                return 422, {}, b"unexpected artifact_id"
            if parsed.path == "/repos/omacom/omarchy-pkgs/actions/artifacts":
                name = (qs.get("name") or [""])[0]
                if name == f"index-linux-omarchy-x86_64-{tree_k}.json":
                    return 200, {}, json.dumps({"artifacts": [
                        {"id": 999, "name": name, "expired": False, "created_at": "2026-12-06T03:00:00Z", "workflow_run": {"id": 9001}},
                        {"id": 997, "name": name, "expired": False, "created_at": "2026-12-06T02:45:00Z", "workflow_run": {"id": 9002}},
                        {"id": 998, "name": name, "expired": True, "created_at": "2026-12-06T02:30:00Z", "workflow_run": {"id": 5001}},
                        {"id": 101, "name": name, "expired": False, "created_at": "2026-12-06T02:00:00Z", "workflow_run": {"id": 5001}},
                    ]}).encode()
                if name == f"index-systemd-boot-omarchy-signed-aarch64-{tree_b}.json":
                    return 200, {}, json.dumps({"artifacts": [
                        {"id": 202, "name": name, "expired": False, "created_at": "2026-12-06T02:05:00Z", "workflow_run": {"id": 5002}},
                    ]}).encode()
                return 200, {}, json.dumps({"artifacts": []}).encode()
            if parsed.path == "/repos/omacom/omarchy-pkgs/actions/runs/9001":
                return 200, {}, json.dumps({"status": "completed", "path": ".github/workflows/publish.yml", "event": "push", "head_sha": merge_sha, "head_branch": "master", "head_repository": {"id": 1043833332, "owner": {"login": "omacom"}}}).encode()
            if parsed.path == "/repos/omacom/omarchy-pkgs/actions/runs/9002":
                return 200, {}, json.dumps({"status": "completed", "conclusion": "failure", "path": ".github/workflows/build-pr.yml", "event": "pull_request", "head_sha": pr_head_k, "head_branch": "kernel-bump", "head_repository": {"id": 1043833332, "owner": {"login": "omacom"}}}).encode()
            if parsed.path == "/repos/omacom/omarchy-pkgs/actions/runs/5001":
                return 200, {}, json.dumps({"status": "completed", "conclusion": "success", "path": ".github/workflows/build-pr.yml", "event": "pull_request", "head_sha": pr_head_k, "head_branch": "kernel-bump", "head_repository": {"id": 1043833332, "owner": {"login": "omacom"}}}).encode()
            if parsed.path == "/repos/omacom/omarchy-pkgs/actions/runs/5002":
                return 200, {}, json.dumps({"status": "completed", "conclusion": "success", "path": ".github/workflows/build-pr.yml", "event": "pull_request", "head_sha": pr_head_b, "head_branch": "boot-bump", "head_repository": {"id": 1043833332, "owner": {"login": "omacom"}}}).encode()
            if parsed.path == "/repos/omacom/omarchy-pkgs/pulls":
                head = (qs.get("head") or [""])[0]
                if head == "omacom:kernel-bump":
                    return 200, {}, json.dumps([{"base": {"ref": "master"}, "merged_at": "2026-12-06T02:10:00Z", "merge_commit_sha": merge_sha, "head": {"sha": pr_head_k, "repo": {"id": 1043833332}}}]).encode()
                if head == "omacom:boot-bump":
                    return 200, {}, json.dumps([{"base": {"ref": "master"}, "merged_at": "2026-12-06T02:11:00Z", "merge_commit_sha": merge_sha, "head": {"sha": pr_head_b, "repo": {"id": 1043833332}}}]).encode()
                return 200, {}, b"[]"
            if parsed.path == "/repos/omacom/omarchy-pkgs/actions/runs/5001/artifacts":
                return 200, {}, json.dumps({"artifacts": [{"id": 301, "name": k_pkg.name.replace(":", "%3A"), "expired": False}]}).encode()
            if parsed.path == "/repos/omacom/omarchy-pkgs/actions/runs/5002/artifacts":
                return 200, {}, json.dumps({"artifacts": [{"id": 302, "name": b_pkg.name, "expired": False}]}).encode()
            if parsed.path.endswith("/zip"):
                aid = int(parsed.path.split("/")[-2])
                return 302, {"Location": f"http://127.0.0.1:{srv.server_port}/blob/{aid}"}, b""
            if parsed.path == "/blob/101":
                return 200, {}, idx_k
            if parsed.path == "/blob/202":
                return 200, {}, idx_b
            if parsed.path == "/blob/301":
                return 200, {}, (k_bytes[:-1] + bytes([k_bytes[-1] ^ 1])) if fetch_tamper["enabled"] else k_bytes
            if parsed.path == "/blob/302":
                return 200, {}, b_bytes
            return 404, {}, b"not found"

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self):
                n = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(n) if n else b""
                code, hdrs, out = dispatch(self.command, self.path, self.headers, body)
                self.send_response(code)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_GET = _handle
            do_POST = _handle
            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_port}"
        orig_api = mod.GITHUB_API
        orig_env = {k: os.environ.get(k) for k in ("GH_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")}
        try:
            mod.GITHUB_API = base
            os.environ["GH_TOKEN"] = "ghs_test"
            os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] = f"{base}/oidc"
            os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "oidc_req"

            out_sig = self.tmp / "sign_out"
            targets = json.dumps([
                {"package": "linux-omarchy", "arch": "x86_64", "tree": tree_k},
                {"package": "systemd-boot-omarchy-signed", "arch": "aarch64", "tree": tree_b},
            ])
            rc = mod.main([
                "sign",
                "--signer-url", f"{base}/v1/efi",
                "--repo", "omacom/omarchy-pkgs",
                "--sha", merge_sha,
                "--targets-json", targets,
                "--out", str(out_sig),
            ])
            self.assertEqual(rc, 0)
            self.assertEqual(oidc_calls, ["omarchy-signer", "omarchy-signer"])
            self.assertEqual([c[0] for c in signer_calls], ["Bearer tok-1", "Bearer tok-2"])
            self.assertEqual([c[1] for c in signer_calls], [
                {"arch": "x86_64", "artifact_id": 101},
                {"arch": "aarch64", "artifact_id": 202},
            ])
            self.assertEqual((out_sig / f"{sha256_hex(pe_x64)}.sig").read_bytes(), sig_x64)
            self.assertEqual((out_sig / f"{sha256_hex(pe_aa64)}.sig").read_bytes(), sig_aa64)
            manifest = json.loads((out_sig / "manifest.json").read_text())
            self.assertEqual(len(manifest), 2)
            self.assertEqual(manifest[0]["run_id"], 5001)
            self.assertEqual(manifest[1]["run_id"], 5002)

            out_fetch = self.tmp / "fetch_out"
            rc = mod.main([
                "fetch",
                "--repo", "omacom/omarchy-pkgs",
                "--manifest", str(out_sig / "manifest.json"),
                "--out", str(out_fetch),
            ])
            self.assertEqual(rc, 0)
            self.assertEqual((out_fetch / "x86_64" / k_pkg.name).read_bytes(), k_bytes)
            self.assertEqual((out_fetch / "aarch64" / b_pkg.name).read_bytes(), b_bytes)

            fetch_tamper["enabled"] = True
            rc = mod.main([
                "fetch",
                "--repo", "omacom/omarchy-pkgs",
                "--manifest", str(out_sig / "manifest.json"),
                "--out", str(self.tmp / "fetch_bad"),
            ])
            self.assertNotEqual(rc, 0)
            fetch_tamper["enabled"] = False

            signer_override["resp"] = (403, {}, b"no approval from an EFI reviewer")
            rc = mod.main([
                "sign", "--signer-url", f"{base}/v1/efi", "--repo", "omacom/omarchy-pkgs",
                "--sha", merge_sha, "--targets-json", json.dumps([{"package": "linux-omarchy", "arch": "x86_64", "tree": tree_k}]),
                "--out", str(self.tmp / "sign_403"),
            ])
            self.assertNotEqual(rc, 0)

            signer_override["resp"] = (200, {}, json.dumps({
                "policy": "2026-12-06.2",
                "signatures": [{
                    "package": k_pkg.name,
                    "target_path": "usr/lib/modules/7.3.6-11-omarchy/vmlinuz",
                    "raw_sha256": sha256_hex(pe_x64),
                    "authenticode_sha256": "e" * 64,
                    "signature": base64.b64encode(b"not-der").decode("ascii"),
                }],
            }).encode())
            rc = mod.main([
                "sign", "--signer-url", f"{base}/v1/efi", "--repo", "omacom/omarchy-pkgs",
                "--sha", merge_sha, "--targets-json", json.dumps([{"package": "linux-omarchy", "arch": "x86_64", "tree": tree_k}]),
                "--out", str(self.tmp / "sign_badder"),
            ])
            self.assertNotEqual(rc, 0)
            good_tar = self.tmp / "good_attached.tar"
            with tarfile.open(good_tar, "w") as tf:
                tf.add(k_pkg, arcname=f"x86_64/{k_pkg.name}")
            unpack_ok = self.tmp / "unpack_ok"
            self.assertEqual(mod.main(["unpack-attached", str(good_tar), str(unpack_ok)]), 0)
            self.assertEqual((unpack_ok / "x86_64" / k_pkg.name).read_bytes(), k_bytes)

            sym_tar = self.tmp / "sym_attached.tar"
            with tarfile.open(sym_tar, "w") as tf:
                ti = tarfile.TarInfo(f"x86_64/{k_pkg.name}")
                ti.type = tarfile.SYMTYPE
                ti.linkname = "/etc/passwd"
                tf.addfile(ti)
            self.assertNotEqual(mod.main(["unpack-attached", str(sym_tar), str(self.tmp / "unpack_sym")]), 0)

            trav_tar = self.tmp / "trav_attached.tar"
            with tarfile.open(trav_tar, "w") as tf:
                ti = tarfile.TarInfo(f"../{k_pkg.name}")
                ti.size = len(k_bytes)
                tf.addfile(ti, io.BytesIO(k_bytes))
            self.assertNotEqual(mod.main(["unpack-attached", str(trav_tar), str(self.tmp / "unpack_trav")]), 0)
        finally:
            srv.shutdown()
            srv.server_close()
            mod.GITHUB_API = orig_api
            for k, v in orig_env.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


if __name__ == "__main__":
    unittest.main()
