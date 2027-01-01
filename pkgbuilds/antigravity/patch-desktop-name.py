#!/usr/bin/env python3
"""Rewrite package.json desktopName inside Electron app.asar to antigravity.desktop."""
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import sys

OLD_DESKTOP_NAME = "antigravity-app.desktop"
NEW_DESKTOP_NAME = "antigravity.desktop"


def patch_package_json(raw: bytes) -> bytes:
    pkg = json.loads(raw.decode("utf-8"))
    current = pkg.get("desktopName")
    if current != OLD_DESKTOP_NAME:
        raise ValueError(
            f"Unexpected desktopName in package.json: {current!r} (expected {OLD_DESKTOP_NAME!r})"
        )
    pkg["desktopName"] = NEW_DESKTOP_NAME
    return (json.dumps(pkg, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def patch_archive(path: Path) -> None:
    data = path.read_bytes()
    _, header_size, _, json_size = struct.unpack_from("<4I", data)
    header = json.loads(data[16 : 16 + json_size].decode("utf-8"))
    payload = data[8 + header_size :]

    files = header.get("files")
    if not isinstance(files, dict) or "package.json" not in files:
        raise ValueError("package.json entry missing from app.asar")
    entry = files["package.json"]
    if "offset" not in entry or "size" not in entry:
        raise ValueError("package.json entry is unpacked or malformed")

    offset, size = int(entry["offset"]), int(entry["size"])
    updated = patch_package_json(payload[offset : offset + size])
    delta = len(updated) - size

    def shift(tree: dict) -> None:
        for item in tree.values():
            if "files" in item:
                shift(item["files"])
            elif "offset" in item and int(item["offset"]) > offset:
                item["offset"] = str(int(item["offset"]) + delta)

    shift(files)
    entry["size"] = len(updated)

    integrity = entry.get("integrity")
    if integrity is not None:
        if integrity.get("algorithm") != "SHA256":
            raise ValueError(f"Unsupported integrity algorithm: {integrity.get('algorithm')!r}")
        block = int(integrity["blockSize"])
        integrity["hash"] = hashlib.sha256(updated).hexdigest()
        integrity["blocks"] = [
            hashlib.sha256(updated[i : i + block]).hexdigest()
            for i in range(0, len(updated), block)
        ]

    encoded = json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    padded = encoded + b"\0" * (-len(encoded) % 4)
    prefix = struct.pack("<4I", 4, len(padded) + 8, len(padded) + 4, len(encoded))

    mode = stat.S_IMODE(path.stat().st_mode)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_bytes(prefix + padded + payload[:offset] + updated + payload[offset + size :])
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(f"Usage: {sys.argv[0]} <path/to/app.asar>")
    patch_archive(Path(sys.argv[1]))
