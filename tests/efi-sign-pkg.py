#!/usr/bin/env python3
"""Unit tests for bin/efi-sign-pkg (detached EFI signature attach + verify)."""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import shutil
import stat
import struct
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "bin" / "efi-sign-pkg"
ROOT_CA_PEM = ROOT / "release" / "efi-ca" / "root.pem"
PINNED_ROOT_CA_SHA256 = "b9b3aef73dd1b80336f2ecd768a96d7697decbc1e22e23c6f9311c069c997307"


def build_minimal_pe64(payload: bytes = b"\x90" * 512) -> bytes:
    """Build a minimal valid unsigned PE32+ (x86_64) binary accepted by sbsign/sbattach."""
    # DOS header (64 bytes): MZ + e_lfanew = 0x40
    dos = bytearray(0x40)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x40)

    # PE signature + COFF header (24 bytes): AMD64, 1 section, OptionalHeader=240 bytes
    coff = struct.pack("<4sHHIIIHH", b"PE\x00\x00", 0x8664, 1, 0, 0, 0, 240, 0x0022)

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
    pkginfo_override: bytes | None = None,
    mtree_override: bytes | None = None,
    duplicate_vmlinuz: bool = False,
) -> None:
    """Create a realistic makepkg-format .pkg.tar.zst fixture."""
    vmlinuz_path = f"usr/lib/modules/{kver}/vmlinuz"
    sibling_path = f"usr/lib/modules/{kver}/modules.builtin"
    files: list[tuple[str, bytes, int]] = [
        (sibling_path, b"kernel/fs/btrfs/btrfs.ko\n", 0o644),
        (vmlinuz_path, vmlinuz, 0o644),
    ]
    if extra_files:
        for path, data in sorted(extra_files.items()):
            files.append((path, data, 0o644))

    installed_size = sum(len(data) for _, data, _ in files)
    pkginfo = pkginfo_override if pkginfo_override is not None else (
        f"# Generated by makepkg 7.1.0\n"
        f"pkgname = linux-omarchy\n"
        f"pkgbase = linux-omarchy\n"
        f"pkgver = {pkgver}\n"
        f"builddate = {mtime}\n"
        f"packager = Omarchy <pkgs@omarchy.org>\n"
        f"size = {installed_size}\n"
        f"arch = x86_64\n"
    ).encode("utf-8")
    buildinfo = b"format = 2\npkgname = linux-omarchy\n"

    mtree_lines = [
        "#mtree",
        "/set type=file uid=0 gid=0 mode=644",
        f"./.BUILDINFO time={mtime}.0 size={len(buildinfo)} sha256digest={sha256_hex(buildinfo)}",
        f"./.PKGINFO time={mtime}.0 size={len(pkginfo)} sha256digest={sha256_hex(pkginfo)}",
        f"./usr time={mtime}.0 mode=755 type=dir",
        f"./usr/lib time={mtime}.0 mode=755 type=dir",
        f"./usr/lib/modules time={mtime}.0 mode=755 type=dir",
        f"./usr/lib/modules/{kver} time={mtime}.0 mode=755 type=dir",
    ]
    for path, data, mode in files:
        mtree_lines.append(
            f"./{path} time={mtime}.0 size={len(data)} sha256digest={sha256_hex(data)}"
        )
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
        for d in ("usr", "usr/lib", "usr/lib/modules", f"usr/lib/modules/{kver}"):
            add_dir(d)
        for path, data, mode in files:
            add_file(path, data, mode)
        if duplicate_vmlinuz:
            add_file(vmlinuz_path, vmlinuz)
    proc.stdin.close()
    if proc.wait() != 0:
        raise RuntimeError("zstd failed")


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


if __name__ == "__main__":
    unittest.main()
