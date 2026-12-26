"""Verify app.asar desktopName patching preserves offsets, integrity, and mode."""
import hashlib
import importlib.util
import json
from pathlib import Path
import stat
import struct
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parent.parent / "patch-desktop-name.py"
SPEC = importlib.util.spec_from_file_location("patch_desktop_name", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MOD)


def make_asar(pkg_bytes: bytes, trailing: bytes = b"unchanged payload") -> bytes:
    entry = {
        "size": len(pkg_bytes),
        "offset": "0",
        "integrity": {
            "algorithm": "SHA256",
            "blockSize": 64,
            "hash": hashlib.sha256(pkg_bytes).hexdigest(),
            "blocks": [
                hashlib.sha256(pkg_bytes[i : i + 64]).hexdigest()
                for i in range(0, len(pkg_bytes), 64)
            ],
        },
    }
    header = {
        "files": {
            "package.json": entry,
            "dist": {
                "files": {
                    "main.js": {"offset": str(len(pkg_bytes)), "size": len(trailing)},
                }
            },
        }
    }
    raw = json.dumps(header, separators=(",", ":")).encode("utf-8")
    padded = raw + b"\0" * (-len(raw) % 4)
    prefix = struct.pack("<4I", 4, len(padded) + 8, len(padded) + 4, len(raw))
    return prefix + padded + pkg_bytes + trailing


class DesktopNamePatchTest(unittest.TestCase):
    def test_rewrites_desktop_name_and_updates_offsets_and_integrity(self):
        orig = json.dumps(
            {
                "name": "antigravity",
                "productName": "Antigravity",
                "desktopName": "antigravity-app.desktop",
                "version": "2.43.1",
            },
            indent=2,
        ).encode("utf-8")
        trailing = b"console.log(\"ok\");"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "app.asar"
            path.write_bytes(make_asar(orig, trailing))
            path.chmod(0o644)
            MOD.patch_archive(path)

            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
            data = path.read_bytes()

        _, header_size, _, json_size = struct.unpack_from("<4I", data)
        head = json.loads(data[16 : 16 + json_size].decode("utf-8"))
        payload = data[8 + header_size :]

        pkg_entry = head["files"]["package.json"]
        new_pkg_raw = payload[int(pkg_entry["offset"]) : int(pkg_entry["offset"]) + pkg_entry["size"]]
        new_pkg = json.loads(new_pkg_raw.decode("utf-8"))
        self.assertEqual(new_pkg["desktopName"], "antigravity.desktop")
        self.assertEqual(new_pkg["name"], "antigravity")

        integrity = pkg_entry["integrity"]
        self.assertEqual(integrity["hash"], hashlib.sha256(new_pkg_raw).hexdigest())
        self.assertEqual(
            integrity["blocks"],
            [
                hashlib.sha256(new_pkg_raw[i : i + 64]).hexdigest()
                for i in range(0, len(new_pkg_raw), 64)
            ],
        )

        main_entry = head["files"]["dist"]["files"]["main.js"]
        main_offset = int(main_entry["offset"])
        self.assertEqual(payload[main_offset : main_offset + main_entry["size"]], trailing)

    def test_rejects_unexpected_desktop_name(self):
        other = json.dumps({"desktopName": "something-else.desktop"}).encode("utf-8")
        with self.assertRaises(ValueError):
            MOD.patch_package_json(other)

    def test_rejects_missing_desktop_name(self):
        other = json.dumps({"name": "antigravity"}).encode("utf-8")
        with self.assertRaises(ValueError):
            MOD.patch_package_json(other)
