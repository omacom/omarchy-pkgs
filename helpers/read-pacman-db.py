#!/usr/bin/env python3
"""Read %VERSION% entries for requested packages from a pacman .db.tar.zst."""

import io
import re
import subprocess
import sys
import tarfile

PKGNAME_RE = re.compile(r"^[A-Za-z0-9@_+][A-Za-z0-9@._+-]*$")
PKGVER_RE = re.compile(r"^(?:[0-9]+:)?[^\x00-\x20\x7f:/-]+$")
PKGREL_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*$")


def parse_desc(text: str) -> tuple[str, str]:
    name = version = ""
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        header = lines[i]
        if not header:
            i += 1
            continue
        if not (len(header) > 2 and header.startswith("%") and header.endswith("%")):
            raise ValueError(f"malformed section header {header!r}")
        i += 1
        vals: list[str] = []
        while i < len(lines) and lines[i] != "":
            vals.append(lines[i])
            i += 1
        if header == "%NAME%":
            if name or len(vals) != 1 or not PKGNAME_RE.fullmatch(vals[0]):
                raise ValueError(f"malformed %NAME% {vals!r}")
            name = vals[0]
        elif header == "%VERSION%":
            if version or len(vals) != 1:
                raise ValueError(f"malformed %VERSION% {vals!r}")
            parts = vals[0].split("-")
            if len(parts) != 2 or not PKGVER_RE.fullmatch(parts[0]) or not PKGREL_RE.fullmatch(parts[1]):
                raise ValueError(f"malformed %VERSION% {vals[0]!r}")
            version = vals[0]
    if not name or not version:
        raise ValueError("desc missing %NAME% or %VERSION%")
    return name, version


def main(argv: list[str]) -> int:
    args = argv[1:]
    with_name = False
    if args and args[0] == "--with-name":
        with_name = True
        args = args[1:]
    if len(args) < 2:
        print("usage: read-pacman-db.py [--with-name] <db.tar.zst> <pkg> [pkg...]", file=sys.stderr)
        return 2
    want = set(args[1:])
    try:
        proc = subprocess.run(["zstd", "-dc", args[0]], capture_output=True, check=True)
        raw = proc.stdout
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
            members = tf.getmembers()
            # tarfile treats a bad header after the first member as EOF.
            tail = raw[tf.offset:]
            if len(tail) < 1024 or tail.strip(b"\x00"):
                raise ValueError("archive does not end in a clean EOF marker")
            if not members:
                return 0
            pkg_dirs: set[str] = set()
            desc_dirs: set[str] = set()
            seen_names: set[str] = set()
            for m in members:
                parts = [p for p in m.name.split("/") if p and p != "."]
                if not parts:
                    continue
                pkg_dirs.add(parts[0])
                if len(parts) == 2 and parts[1] == "desc":
                    if not m.isfile():
                        raise ValueError(f"non-regular desc entry {m.name!r}")
                    desc_dirs.add(parts[0])
                    fh = tf.extractfile(m)
                    if fh is None:
                        raise ValueError(f"cannot extract {m.name}")
                    name, version = parse_desc(fh.read().decode("utf-8"))
                    if parts[0] != f"{name}-{version}":
                        raise ValueError(f"desc directory {parts[0]!r} does not match {name}-{version}")
                    if name in seen_names:
                        raise ValueError(f"duplicate package record for {name!r}")
                    seen_names.add(name)
                    if name in want:
                        print(f"{name} {version}" if with_name else version)
            if not desc_dirs or pkg_dirs != desc_dirs:
                raise ValueError("archive has package entry without desc")
    except (subprocess.CalledProcessError, tarfile.TarError, UnicodeDecodeError, OSError, ValueError) as exc:
        print(f"read-pacman-db: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
