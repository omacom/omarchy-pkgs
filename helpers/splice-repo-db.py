#!/usr/bin/env python3
"""Splice verified package entries from source repo DBs into destination repo DBs.

Used by bin/promote-channel for server-side channel promotions: copies exact
repo-add metadata entries (<name>-<ver>/desc and files) from the source channel
into the destination channel without downloading or re-signing package files.
"""

import argparse
import base64
import hashlib
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


FILENAME_RE = re.compile(r"^[A-Za-z0-9@._+:-]+\.pkg\.tar\.[A-Za-z0-9]+$")


def parse_desc(desc_path: Path) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}
    key = None
    for raw in desc_path.read_text(encoding="utf-8").splitlines():
        if raw.startswith("%") and raw.endswith("%") and len(raw) > 2:
            key = raw[1:-1]
            fields.setdefault(key, [])
        elif raw == "":
            key = None
        elif key is not None:
            fields[key].append(raw)
    return fields


def single(fields: dict[str, list[str]], key: str, entry: str) -> str:
    vals = fields.get(key) or []
    if len(vals) != 1 or not vals[0]:
        raise ValueError(f"{entry}: missing or malformed %{key}%")
    return vals[0]


def unpack_db(archive: Path, dest: Path) -> dict[str, Path]:
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["bsdtar", "-xf", str(archive), "-C", str(dest)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise ValueError(f"failed to unpack {archive}: {proc.stderr.strip()}")
    entries: dict[str, Path] = {}
    for child in sorted(dest.iterdir()):
        if child.is_symlink() or not child.is_dir():
            raise ValueError(f"{archive}: unexpected non-directory member {child.name}")
        for member in child.rglob("*"):
            if member.is_symlink():
                raise ValueError(f"{archive}: unexpected symlink member {member.relative_to(dest)}")
        entries[child.name] = child
    return entries


def index_by_pkgname(entries: dict[str, Path], label: str) -> dict[str, str]:
    by_name: dict[str, str] = {}
    for dirname, path in entries.items():
        desc = path / "desc"
        if not desc.is_file():
            raise ValueError(f"{label}: entry {dirname} is missing desc")
        name = single(parse_desc(desc), "NAME", f"{label}/{dirname}")
        if name in by_name:
            raise ValueError(f"{label}: duplicate package %NAME% {name!r}")
        by_name[name] = dirname
    return by_name


def pack_db(src_dir: Path, out_archive: Path) -> None:
    entries = sorted(p.name for p in src_dir.iterdir() if p.is_dir())
    cmd = ["bsdtar", "--zstd", "-cf", str(out_archive)]
    if entries:
        cmd.extend(["-C", str(src_dir), "--", *entries])
    else:
        cmd.extend(["-T", "/dev/null"])
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise ValueError(f"failed to pack {out_archive}: {proc.stderr.strip()}")


def splice(
    src_db: Path,
    src_files: Path,
    dst_db: Path | None,
    dst_files: Path | None,
    out_db: Path,
    out_files: Path,
    manifest_path: Path,
    pkgnames: list[str],
    prune_names: list[str] | None = None,
) -> int:
    prune = prune_names or []
    if not pkgnames and not prune:
        raise ValueError("at least one package name or --prune is required")
    if len(set(pkgnames)) != len(pkgnames):
        raise ValueError("duplicate package names in splice request")
    if len(set(prune)) != len(prune):
        raise ValueError("duplicate package names in prune request")
    if set(pkgnames) & set(prune):
        raise ValueError("cannot promote and prune the same package")
    if (dst_db is None) != (dst_files is None):
        raise ValueError("--dst-db and --dst-files must be passed together")

    with tempfile.TemporaryDirectory(prefix="splice-repo-db-") as td:
        tmp = Path(td)
        src_db_entries = unpack_db(src_db, tmp / "src-db")
        src_files_entries = unpack_db(src_files, tmp / "src-files")
        src_by_name = index_by_pkgname(src_db_entries, "source db")

        dst_db_dir = tmp / "dst-db"
        dst_files_dir = tmp / "dst-files"
        dst_db_dir.mkdir()
        dst_files_dir.mkdir()
        if dst_db is not None and dst_files is not None:
            dst_db_entries = unpack_db(dst_db, dst_db_dir)
            dst_files_entries = unpack_db(dst_files, dst_files_dir)
            dst_by_name = index_by_pkgname(dst_db_entries, "destination db")
        else:
            dst_db_entries = {}
            dst_files_entries = {}
            dst_by_name = {}

        # Match publish-artifact: drop stale omarchy.files entries left behind
        # if an earlier run uploaded omarchy.files before failing on omarchy.db.
        incoming = set(pkgnames) | set(prune)
        incoming_bases: set[str] = set()
        for name in pkgnames:
            if name in src_by_name:
                fields = parse_desc(src_db_entries[src_by_name[name]] / "desc")
                base_vals = fields.get("BASE") or []
                incoming_bases.add(base_vals[0] if len(base_vals) == 1 and base_vals[0] else name)
        for dirname, path in list(dst_files_entries.items()):
            if dirname in dst_db_entries:
                continue
            desc = path / "desc"
            orphan_base = None
            if desc.is_file():
                try:
                    dfields = parse_desc(desc)
                    orphan_name = single(dfields, "NAME", dirname)
                    bvals = dfields.get("BASE") or []
                    if len(bvals) == 1 and bvals[0]:
                        orphan_base = bvals[0]
                except ValueError:
                    orphan_name = dirname.rsplit("-", 2)[0]
            else:
                orphan_name = dirname.rsplit("-", 2)[0]
            if orphan_name in incoming or (
                orphan_base in incoming_bases and orphan_name == f"{orphan_base}-debug"
            ):
                shutil.rmtree(path)

        for name in prune:
            old_dir = dst_by_name.get(name)
            if old_dir is not None:
                for root in (dst_db_dir, dst_files_dir):
                    target = root / old_dir
                    if target.exists():
                        shutil.rmtree(target)

        manifest_lines: list[str] = []
        for name in pkgnames:
            if name not in src_by_name:
                raise ValueError(f"source db does not contain package {name!r}")
            dirname = src_by_name[name]
            if dirname not in src_files_entries:
                raise ValueError(f"source files db is missing entry {dirname!r}")
            src_desc_path = src_db_entries[dirname] / "desc"
            fields = parse_desc(src_desc_path)
            filename = single(fields, "FILENAME", dirname)
            if not FILENAME_RE.match(filename):
                raise ValueError(f"{dirname}: invalid %FILENAME% {filename!r}")
            csize = single(fields, "CSIZE", dirname)
            if not csize.isdigit():
                raise ValueError(f"{dirname}: invalid %CSIZE% {csize!r}")
            sha256sum = single(fields, "SHA256SUM", dirname).lower()
            if len(sha256sum) != 64 or any(c not in "0123456789abcdef" for c in sha256sum):
                raise ValueError(f"{dirname}: invalid %SHA256SUM% {sha256sum!r}")

            if "PGPSIG" in fields:
                pgpsig_b64 = single(fields, "PGPSIG", dirname)
                try:
                    sig_bytes = base64.b64decode(pgpsig_b64, validate=True)
                except Exception as exc:
                    raise ValueError(f"{dirname}: invalid base64 %PGPSIG%: {exc}") from exc
                if not sig_bytes:
                    raise ValueError(f"{dirname}: empty %PGPSIG%")
                sig_size = str(len(sig_bytes))
                sig_md5 = hashlib.md5(sig_bytes).hexdigest()
            else:
                sig_size = "-"
                sig_md5 = "-"

            old_dir = dst_by_name.get(name)
            if old_dir is not None:
                for root in (dst_db_dir, dst_files_dir):
                    target = root / old_dir
                    if target.exists():
                        shutil.rmtree(target)

            if (dst_db_dir / dirname).exists() or (dst_files_dir / dirname).exists():
                raise ValueError(f"destination db already has conflicting entry {dirname!r}")

            shutil.copytree(src_db_entries[dirname], dst_db_dir / dirname)
            shutil.copytree(src_files_entries[dirname], dst_files_dir / dirname)

            manifest_lines.append(f"{filename}\t{csize}\t{sha256sum}\tpkg")
            manifest_lines.append(f"{filename}.sig\t{sig_size}\t{sig_md5}\tsig")

        out_db_names = sorted(p.name for p in dst_db_dir.iterdir() if p.is_dir())
        out_files_names = sorted(p.name for p in dst_files_dir.iterdir() if p.is_dir())
        if out_db_names != out_files_names:
            raise ValueError("Refusing upload: omarchy.db.tar.zst and omarchy.files.tar.zst entries diverge")

        pack_db(dst_db_dir, out_db)
        pack_db(dst_files_dir, out_files)
        manifest_path.write_text(("\n".join(manifest_lines) + "\n") if manifest_lines else "", encoding="utf-8")
        return len(out_db_names)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--src-db", type=Path, required=True)
    ap.add_argument("--src-files", type=Path, required=True)
    ap.add_argument("--dst-db", type=Path)
    ap.add_argument("--dst-files", type=Path)
    ap.add_argument("--out-db", type=Path, required=True)
    ap.add_argument("--out-files", type=Path, required=True)
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--prune", action="append", default=[])
    ap.add_argument("pkgnames", nargs="*")
    args = ap.parse_args()
    try:
        count = splice(
            args.src_db,
            args.src_files,
            args.dst_db,
            args.dst_files,
            args.out_db,
            args.out_files,
            args.manifest,
            args.pkgnames,
            args.prune,
        )
    except ValueError as exc:
        print(f"splice-repo-db: {exc}", file=sys.stderr)
        return 1
    print(f"Database now has {count} entries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
