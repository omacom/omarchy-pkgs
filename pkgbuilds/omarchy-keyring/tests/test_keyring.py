#!/usr/bin/env python3
"""Validate omarchy-keyring files against pacman-key --populate contracts."""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parents[1]
TRUSTED_RE = re.compile(r"^([0-9A-F]{40}):([2-6]):$")
REVOKED_RE = re.compile(r"^([0-9A-F]{40})$")


def primary_fingerprints(keyring_path: Path) -> list[str]:
    """Return primary key fingerprints from an OpenPGP keyring via gpg."""
    raw = keyring_path.read_bytes()
    if b"BEGIN PGP PRIVATE KEY BLOCK" in raw:
        raise AssertionError(f"{keyring_path.name}: contains private key material")
    with tempfile.TemporaryDirectory() as gnupghome:
        Path(gnupghome).chmod(0o700)
        res = subprocess.run(
            [
                "gpg",
                "--homedir",
                gnupghome,
                "--batch",
                "--no-options",
                "--show-keys",
                "--with-colons",
                "--with-fingerprint",
                str(keyring_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    if res.returncode != 0:
        raise AssertionError(f"gpg --show-keys failed: {res.stderr.strip()}")
    fprs: list[str] = []
    expect_primary_fpr = False
    for line in res.stdout.splitlines():
        fields = line.split(":")
        tag = fields[0]
        if tag in ("sec", "ssb"):
            raise AssertionError(f"{keyring_path.name}: contains private key material")
        if tag == "pub":
            expect_primary_fpr = True
        elif tag in ("sub", "uid", "uat"):
            expect_primary_fpr = False
        elif tag == "fpr" and expect_primary_fpr:
            fprs.append(fields[9])
            expect_primary_fpr = False
    return fprs


def parse_list_file(path: Path, pattern: re.Pattern[str]) -> list[str]:
    """Parse a pacman-key trusted/revoked file and enforce LF line endings."""
    raw = path.read_bytes()
    if not raw:
        return []
    if not raw.endswith(b"\n"):
        raise AssertionError(
            f"{path.name}: missing trailing newline (pacman-key --populate drops the last line)"
        )
    text = raw.decode("ascii")
    entries: list[str] = []
    seen: set[str] = set()
    for lineno, line in enumerate(text.split("\n")[:-1], start=1):
        m = pattern.match(line)
        if not m:
            raise AssertionError(f"{path.name}:{lineno}: invalid entry {line!r}")
        fpr = m.group(1)
        if fpr in seen:
            raise AssertionError(f"{path.name}:{lineno}: duplicate fingerprint {fpr}")
        seen.add(fpr)
        entries.append(fpr)
    return entries


def validate_keyring_dir(pkg_dir: Path) -> tuple[list[str], list[str]]:
    gpg_path = pkg_dir / "omarchy.gpg"
    trusted_path = pkg_dir / "omarchy-trusted"
    revoked_path = pkg_dir / "omarchy-revoked"

    if not gpg_path.read_bytes().endswith(b"\n"):
        raise AssertionError("omarchy.gpg: missing trailing newline")

    keyring_fprs = primary_fingerprints(gpg_path)
    if not keyring_fprs:
        raise AssertionError("omarchy.gpg: contains no primary keys")
    if len(keyring_fprs) != len(set(keyring_fprs)):
        raise AssertionError("omarchy.gpg: contains duplicate primary keys")

    trusted = parse_list_file(trusted_path, TRUSTED_RE)
    revoked = parse_list_file(revoked_path, REVOKED_RE)

    if not trusted:
        raise AssertionError("omarchy-trusted: must list at least one trusted key")

    overlap = set(trusted) & set(revoked)
    if overlap:
        raise AssertionError(f"fingerprints in both trusted and revoked: {sorted(overlap)}")

    keyring_set = set(keyring_fprs)
    missing_from_gpg = (set(trusted) | set(revoked)) - keyring_set
    if missing_from_gpg:
        raise AssertionError(f"fingerprints missing from omarchy.gpg: {sorted(missing_from_gpg)}")

    orphan_in_gpg = keyring_set - (set(trusted) | set(revoked))
    if orphan_in_gpg:
        raise AssertionError(
            f"keys in omarchy.gpg listed in neither omarchy-trusted nor omarchy-revoked: {sorted(orphan_in_gpg)}"
        )
    return trusted, revoked


class KeyringTest(unittest.TestCase):
    def test_package_keyring_is_valid(self) -> None:
        trusted, _ = validate_keyring_dir(PKG_DIR)
        self.assertIn("0C370F6E842C95CE724A651F8421F6BC798B6132", trusted)

    def test_rejects_missing_trailing_newline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "pkg"
            shutil.copytree(PKG_DIR, dst)
            trusted = dst / "omarchy-trusted"
            trusted.write_bytes(trusted.read_bytes().rstrip(b"\n"))
            with self.assertRaisesRegex(AssertionError, "missing trailing newline"):
                validate_keyring_dir(dst)

    def test_rejects_crlf_line_endings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "pkg"
            shutil.copytree(PKG_DIR, dst)
            trusted = dst / "omarchy-trusted"
            trusted.write_bytes(trusted.read_bytes().replace(b"\n", b"\r\n"))
            with self.assertRaisesRegex(AssertionError, "invalid entry"):
                validate_keyring_dir(dst)

    def test_rejects_trusted_key_missing_from_gpg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "pkg"
            shutil.copytree(PKG_DIR, dst)
            trusted = dst / "omarchy-trusted"
            trusted.write_bytes(trusted.read_bytes() + b"0" * 40 + b":4:\n")
            with self.assertRaisesRegex(AssertionError, "missing from omarchy.gpg"):
                validate_keyring_dir(dst)

    def test_rejects_private_key_material(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "pkg"
            shutil.copytree(PKG_DIR, dst)
            gpg = dst / "omarchy.gpg"
            gpg.write_bytes(gpg.read_bytes() + b"\n-----BEGIN PGP PRIVATE KEY BLOCK-----\n")
            with self.assertRaisesRegex(AssertionError, "private key material"):
                validate_keyring_dir(dst)


if __name__ == "__main__":
    unittest.main()
