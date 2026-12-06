#!/usr/bin/env python3
"""Keep a channel from pinning a version of a package it serves at another.

    check-repo-deps.py <db> <channel> <pkgname>...
        exit 1 when a named package in <db> has such a pin
    check-repo-deps.py --plan <source db> <destination db> <channel> <pkgbase>...
        print "<pkgbase> TAB <reason>" for each base to hold back so that
        promoting the rest leaves no such pin; a missing destination is empty

pacman satisfies a versioned dependency from the first repository whose
package of exactly that name matches, before it looks at provides anywhere,
so when [omarchy] serves the wrong version it quietly takes Arch's build,
which may lack what ours carries. Only the packages being added are checked:
dependants are left alone, since linux-omarchy-efi-signed is rebuilt from the
kernel already published and always trails it. Exit 2 means it could not check.
"""

import functools
import subprocess
import sys
import tempfile
from pathlib import Path

OPERATORS = (">=", "<=", "=", ">", "<")


def read_db(archive: Path) -> dict[str, dict[str, list[str]]]:
    if not archive.exists():
        return {}
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["bsdtar", "-xf", str(archive), "-C", tmp], check=True)
        entries = {}
        for desc in Path(tmp).glob("*/desc"):
            fields: dict[str, list[str]] = {}
            key = None
            for line in desc.read_text(encoding="utf-8").splitlines():
                if len(line) > 2 and line.startswith("%") and line.endswith("%"):
                    key = line[1:-1]
                    fields[key] = []
                elif not line:
                    key = None
                elif key:
                    fields[key].append(line)
            entries[fields["NAME"][0]] = fields
        return entries


def version(entry: dict[str, list[str]]) -> str:
    return entry["VERSION"][0]


def base(name: str, entry: dict[str, list[str]]) -> str:
    return (entry.get("BASE") or [name])[0]


@functools.cache
def satisfies(served: str, op: str, wanted: str) -> bool:
    # As pacman does, a version without a pkgrel matches every pkgrel.
    if "-" not in wanted:
        served = served.rsplit("-", 1)[0]
    cmp = int(subprocess.run(["vercmp", served, wanted], check=True, capture_output=True, text=True).stdout)
    return {"=": cmp == 0, ">=": cmp >= 0, "<=": cmp <= 0, ">": cmp > 0, "<": cmp < 0}[op]


def broken_pins(names, entries, served):
    """Yield (name, dependency, its name, served version) for each pin served does not meet."""
    for name in names:
        for dep in entries[name].get("DEPENDS", []):
            for op in OPERATORS:
                dep_name, found, wanted = dep.partition(op)
                if found:
                    if dep_name in served and not satisfies(served[dep_name], op, wanted):
                        yield name, dep, dep_name, served[dep_name]
                    break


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


def plan(source: Path, destination: Path, channel: str, bases: list[str]) -> int:
    if not source.exists():
        raise OSError(f"no database at {source}")
    src, dest = read_db(source), read_db(destination)

    def broken(moving: set[str]) -> dict[str, str]:
        names = [n for n, e in src.items() if base(n, e) in moving]
        served = {n: version(e) for n, e in dest.items()} | {n: version(src[n]) for n in names}
        found = {}
        for name, dep, _, have in broken_pins(names, src, served):
            found.setdefault(base(name, src[name]), f"{name} pins {dep}, which {channel} would serve as {have}")
        return found

    moving = set(bases)
    while found := broken(moving):
        moving -= found.keys()
    # Holding one base can restore what another pinned, so retry each held base.
    retried = True
    while retried:
        retried = False
        for held in sorted(set(bases) - moving):
            if not broken(moving | {held}):
                moving.add(held)
                retried = True
    for held in sorted(set(bases) - moving):
        found = broken(moving | {held})
        print(f"{held}\t{found.get(held) or 'moving it would break: ' + next(iter(found.values()))}")
    return 0


def main() -> int:
    args = sys.argv[1:]
    try:
        if len(args) >= 4 and args[0] == "--plan":
            return plan(Path(args[1]), Path(args[2]), args[3], args[4:])
        if len(args) >= 2 and args[0] != "--plan":
            return check(Path(args[0]), args[1], args[2:])
        print(__doc__.strip(), file=sys.stderr)
    except (OSError, KeyError, IndexError, ValueError, subprocess.CalledProcessError) as error:
        print(f"ERROR: could not check version pins: {error}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
