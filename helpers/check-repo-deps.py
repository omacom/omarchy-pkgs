#!/usr/bin/env python3
"""Keep a channel from pinning a version of a package it serves at another.

    check-repo-deps.py <db> <channel> <pkgname>...
        exit 1 when a named package in <db> has such a pin
    check-repo-deps.py --plan [--prune <pkgname>...] <source db> <destination db> <channel> <pkgbase>...
        print "<pkgbase> TAB <reason>" for each base to hold back so that
        promoting the rest (with any --prune entries removed from the
        destination) leaves no such pin; a missing destination is empty
    check-repo-deps.py --reverse <pacman.conf> <sync dir> <package file>...
        print "<repo>/<pkgname> TAB <detail>" for each visible package in the
        channel's pacman.conf repository stack whose versioned dependency on a
        candidate package is broken by the candidate version and does not
        conflict with it

pacman satisfies a versioned dependency from the first repository whose
package of exactly that name matches, before it looks at provides anywhere,
so when [omarchy] serves the wrong version it quietly takes Arch's build,
which may lack what ours carries. Only the packages being added are checked:
dependants are left alone, since linux-omarchy-efi-signed is rebuilt from the
kernel already published and always trails it. Exit 2 means it could not check.
"""

import subprocess
import sys
import tarfile
from pathlib import Path

OPERATORS = (">=", "<=", "=", ">", "<")

# Kernel + out-of-tree module pairs promote atomically so a channel never
# serves a new kernel whose matching extramodules were held back.
KERNEL_MODULE_UNITS: tuple[tuple[str, str], ...] = (
    ("linux-omarchy", "linux-omarchy-modules"),
    ("linux-omarchy-aarch64", "linux-omarchy-aarch64-modules"),
    ("linux-omarchy-eevdf", "linux-omarchy-eevdf-modules"),
)


def iter_db_entries(archive: Path, *, skip_nul: bool = False):
    # Arch Linux ARM puts dependency fields in a sibling depends file.
    # Join by package directory regardless of archive order. Only desc
    # establishes an entry, so a skipped all-NUL desc stays skipped.
    names: dict[str, str] = {}
    packages: dict[str, dict[str, list[str]]] = {}
    # We keep the relevant fields, so avoid also retaining every tar header.
    options = {"stream": True} if sys.version_info >= (3, 13) else {}
    with tarfile.open(archive, "r|*", **options) as tf:
        for member in tf:
            directory, _, part = member.name.rpartition("/")
            if not member.isfile() or not directory or part not in ("desc", "depends"):
                continue
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            raw = extracted.read()
            if skip_nul and raw and not raw.strip(b"\x00"):
                continue
            fields = packages.setdefault(directory, {})
            key = None
            for line in raw.decode("utf-8").splitlines():
                if len(line) > 2 and line.startswith("%") and line.endswith("%"):
                    key = line[1:-1]
                    if key not in ("NAME", "VERSION", "BASE", "DEPENDS", "PROVIDES", "CONFLICTS"):
                        key = None
                    else:
                        fields[key] = []
                elif not line:
                    key = None
                elif key:
                    fields[key].append(line)
            if part == "desc":
                names[directory] = fields["NAME"][0]
    for directory, name in names.items():
        yield name, packages[directory]


def read_db(archive: Path) -> dict[str, dict[str, list[str]]]:
    if not archive.exists():
        return {}
    return dict(iter_db_entries(archive))


def read_pkginfo(pkg: Path) -> dict[str, list[str]]:
    if not pkg.is_file():
        raise OSError(f"no package at {pkg}")
    fields: dict[str, list[str]] = {}
    with tarfile.open(pkg, "r|*") as tf:
        for member in tf:
            if member.isfile() and member.name == ".PKGINFO":
                extracted = tf.extractfile(member)
                if extracted is None:
                    break
                for line in extracted.read().decode("utf-8").splitlines():
                    if not line or line.startswith("#"):
                        continue
                    key, sep, val = line.partition(" = ")
                    if sep:
                        fields.setdefault(key, []).append(val)
                break
    if "pkgname" not in fields or "pkgver" not in fields:
        raise ValueError(f"missing pkgname or pkgver in {pkg}")
    return fields


def version(entry: dict[str, list[str]]) -> str:
    return entry["VERSION"][0]


def base(name: str, entry: dict[str, list[str]]) -> str:
    return (entry.get("BASE") or [name])[0]


def split_dep(spec: str) -> tuple[str, str, str]:
    for op in OPERATORS:
        name, found, wanted = spec.partition(op)
        if found:
            return name, op, wanted
    return spec, "", ""


def satisfies(served: str, op: str, wanted: str) -> bool:
    # As pacman does, a version without a pkgrel matches every pkgrel.
    if "-" not in wanted:
        served = served.rsplit("-", 1)[0]
    cmp = int(subprocess.run(["vercmp", served, wanted], check=True, capture_output=True, text=True).stdout)
    return {"=": cmp == 0, ">=": cmp >= 0, "<=": cmp <= 0, ">": cmp > 0, "<": cmp < 0}[op]


def matches_target(spec: str, name: str, ver: str, provides: list[str]) -> bool:
    req_name, op, wanted = split_dep(spec)
    if req_name == name:
        return True if not op else satisfies(ver, op, wanted)
    for prov in provides:
        p_name, p_sep, p_ver = prov.partition("=")
        if p_name == req_name:
            if not op:
                return True
            if p_sep and satisfies(p_ver, op, wanted):
                return True
    return False


def conflicts_with(cand: dict[str, list[str]], name: str, ver: str, entry: dict[str, list[str]]) -> bool:
    cand_name = cand["pkgname"][0]
    cand_ver = cand["pkgver"][0]
    if any(matches_target(c, name, ver, entry.get("PROVIDES", [])) for c in cand.get("conflict", [])):
        return True
    return any(matches_target(c, cand_name, cand_ver, cand.get("provides", [])) for c in entry.get("CONFLICTS", []))


def unmet_pins(entry: dict[str, list[str]], served: dict[str, str]):
    """Yield (dependency, dep_name, served_ver) for each pin served does not meet."""
    for dep in entry.get("DEPENDS", []):
        dep_name, op, wanted = split_dep(dep)
        if op and dep_name in served and not satisfies(served[dep_name], op, wanted):
            yield dep, dep_name, served[dep_name]


def broken_pins(names, entries, served):
    """Yield (name, dependency, its name, served version) for each pin served does not meet."""
    for name in names:
        for dep, dep_name, have in unmet_pins(entries[name], served):
            yield name, dep, dep_name, have


def parse_pacman_repos(conf: Path) -> list[str]:
    repos: list[str] = []
    seen: set[str] = set()
    for raw in conf.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if len(line) > 2 and line.startswith("[") and line.endswith("]"):
            repo = line[1:-1].strip()
            if repo and repo != "options" and repo not in seen:
                repos.append(repo)
                seen.add(repo)
    if not repos:
        raise ValueError(f"no repositories in {conf}")
    return repos


def check(db: Path, channel: str, names: list[str]) -> int:
    if not db.exists():
        raise OSError(f"no database at {db}")
    entries = read_db(db)
    served = {name: version(entry) for name, entry in entries.items()}
    broken = list(broken_pins([n for n in names if n in entries], entries, served))
    for name, dep, dep_name, have in broken:
        print(f"ERROR: {name} {served[name]} depends on {dep}, but {channel} serves {dep_name} {have}", file=sys.stderr)
    if broken:
        print(f"ERROR: publish the dependency to {channel} in the same run, or first", file=sys.stderr)
    return 1 if broken else 0


def plan(source: Path, destination: Path, channel: str, bases: list[str], prune: set[str] | None = None) -> int:
    if not source.exists():
        raise OSError(f"no database at {source}")
    src, dest = read_db(source), read_db(destination)
    if prune:
        for name in prune:
            dest.pop(name, None)
    # A base the destination already serves as it is adds nothing to check.
    moving = {base(n, e) for n, e in src.items() if version(e) != version(dest.get(n, {"VERSION": [""]}))}
    moving &= set(bases)
    while True:
        names = [n for n, e in src.items() if base(n, e) in moving]
        served = {n: version(e) for n, e in dest.items()} | {n: version(src[n]) for n in names}
        held = {}
        for name, dep, _, have in broken_pins(names, src, served):
            held.setdefault(base(name, src[name]), f"{name} pins {dep}, which {channel} would serve as {have}")
        for kernel_base, modules_base in KERNEL_MODULE_UNITS:
            if kernel_base not in moving or modules_base in moving:
                continue
            dest_mod_names = [n for n, e in dest.items() if base(n, e) == modules_base or (n in src and base(n, src[n]) == modules_base)]
            for mod_name, dep, _, have in broken_pins(dest_mod_names, dest, served):
                held.setdefault(
                    kernel_base,
                    f"{mod_name} in {channel} pins {dep}, which promoting {kernel_base} alone would break ({have})",
                )
        if not held:
            return 0
        for held_base, reason in sorted(held.items()):
            print(f"{held_base}\t{reason}")
        moving -= held.keys()


def reverse(pacman_conf: Path, sync_dir: Path, pkg_files: list[str]) -> int:
    if not pkg_files:
        raise ValueError("no candidate packages given")
    candidates = {info["pkgname"][0]: info for info in (read_pkginfo(Path(p)) for p in pkg_files)}
    served = {name: info["pkgver"][0] for name, info in candidates.items()}
    seen: set[str] = set()
    broken: list[tuple[str, str]] = []
    for repo in parse_pacman_repos(pacman_conf):
        db = sync_dir / f"{repo}.db"
        if not db.exists():
            raise OSError(f"no database at {db}")
        for name, entry in iter_db_entries(db, skip_nul=True):
            if name in seen:
                continue
            seen.add(name)
            if name in candidates:
                continue
            ver = version(entry)
            for dep, dep_name, cand_ver in unmet_pins(entry, served):
                if not conflicts_with(candidates[dep_name], name, ver, entry):
                    broken.append((f"{repo}/{name}", f"{ver} depends on {dep}, broken by {dep_name} {cand_ver}"))
    for target, detail in sorted(broken):
        print(f"{target}\t{detail}")
    return 0


def main() -> int:
    args = sys.argv[1:]
    try:
        if args and args[0] == "--plan":
            prune: set[str] = set()
            rest: list[str] = []
            i = 1
            while i < len(args):
                if args[i] == "--prune":
                    if i + 1 >= len(args):
                        raise ValueError("--prune requires a package name")
                    prune.add(args[i + 1])
                    i += 2
                else:
                    rest.append(args[i])
                    i += 1
            if len(rest) >= 3:
                return plan(Path(rest[0]), Path(rest[1]), rest[2], rest[3:], prune)
        if len(args) >= 4 and args[0] == "--reverse":
            return reverse(Path(args[1]), Path(args[2]), args[3:])
        if len(args) >= 2 and args[0] not in ("--plan", "--reverse"):
            return check(Path(args[0]), args[1], args[2:])
        print(__doc__.strip(), file=sys.stderr)
    except Exception as error:
        print(f"ERROR: could not check version pins: {error}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
