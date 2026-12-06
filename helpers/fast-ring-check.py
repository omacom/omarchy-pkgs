#!/usr/bin/env python3
"""Compatibility checks for fast-ring packages and channel promotions.

Subcommands run inside containers built from the edge builder image (or on the
host for `diff`):
  prepare <channel> <arch> [--no-omarchy]
  prepare-view <channel> <from> <arch> <name>...
  warm-cache <dir> <name>...
  check <results> <package file>...
  check-plan <results> <name>=<file>...
  diff <edge results> <channel results>
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import IO

CHANNEL_MIRRORS = {
    ("x86_64", "stable"): "https://stable-mirror.omarchy.org/$repo/os/$arch",
    ("x86_64", "rc"): "https://rc-mirror.omarchy.org/$repo/os/$arch",
    ("x86_64", "edge"): "https://mirror.omarchy.org/$repo/os/$arch",
    ("aarch64", "stable"): "https://arm-stable-mirror.omarchy.org/$arch/$repo",
    ("aarch64", "rc"): "https://arm-rc-mirror.omarchy.org/$arch/$repo",
    ("aarch64", "edge"): "https://arm-mirror.omarchy.org/$arch/$repo",
}

REBUILD_SONAME_RE = re.compile(r"^(?:libQt[0-9]|libpython3)")
SO_FILE_RE = re.compile(r"\.so(?:\.[0-9]+)*\Z")
PYTHON_DIR_RE = re.compile(r"^/usr/lib/python(3\.[0-9]+)/")
NEEDED_RE = re.compile(r"\(NEEDED\).*\[(.+)\]")
INTERP_RE = re.compile(r"Requesting program interpreter:\s*(.+)\]")
NOT_FOUND_RE = re.compile(r"^\s*([^ ]+)\s+=>\s+not found")
LOAD_ADDR_RE = re.compile(r" \(0x[0-9a-f]+\)$")
CANNOT_RESOLVE_RE = re.compile(r'warning: cannot resolve "([^"]+)", a dependency of "([^"]+)"$')
REPO_PKG_RE = re.compile(r"^[a-zA-Z0-9._-]+/[^\s]+\Z")


class CheckError(Exception):
    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


def _run(
    cmd: list[str],
    *,
    check: bool = False,
    capture: bool = False,
    stderr: int | IO[str] | None = None,
    stdout: int | IO[str] | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | str | None = None,
) -> subprocess.CompletedProcess[str]:
    if capture and stdout is None:
        stdout = subprocess.PIPE
    return subprocess.run(
        cmd,
        check=check,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        env=env,
        cwd=cwd,
    )


def channel_mirror(channel: str, arch: str) -> str:
    url = CHANNEL_MIRRORS.get((arch, channel))
    if url is None:
        raise CheckError(f"unknown channel {channel} for {arch}", code=2)
    return url


def ldd_problems(kind: str, text: str) -> list[str]:
    return [
        line
        for line in text.splitlines()
        if "=> not found" in line
        or ("version `" in line and "' not found" in line)
        or ("undefined symbol: " in line and (", version " in line or kind == "strict"))
    ]


def elf_kind(path: str, readelf_l: str) -> str:
    return "strict" if ("INTERP" in readelf_l or re.fullmatch(r"/usr/lib/[^/]+", path)) else "plugin"


def rebuild_sonames(sonames: list[str]) -> list[str]:
    return [s for s in sonames if REBUILD_SONAME_RE.match(s)]


def is_elf(path: str | Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == b"\x7fELF"
    except OSError:
        return False


def bundled_dir(binary: str, dirs: list[str]) -> str:
    bin_dir = (binary.rsplit("/", 1)[0] + "/") if "/" in binary else "/"
    best, best_len = "", -1
    for directory in dirs:
        prefix = directory
        while prefix and not bin_dir.startswith(prefix + "/"):
            prefix = prefix.rsplit("/", 1)[0] if "/" in prefix else ""
        if len(prefix) > best_len or (len(prefix) == best_len and len(directory) < len(best)):
            best, best_len = directory, len(prefix)
    return best


def format_problems(kind: str, path: str, details: list[str]) -> list[str]:
    return [f"{kind}\t{path}\t{detail}" for detail in details]


def _write_results(path: Path, lines: list[str]) -> None:
    path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")


def _rewrite_pacman_conf(
    conf_path: Path, *, drop_omarchy: bool = False, insert_before: str | None = None, block: str = ""
) -> None:
    lines = conf_path.read_text(encoding="utf-8").splitlines(keepends=True)
    out: list[str] = []
    skipping = False
    for line in lines:
        if drop_omarchy and line.strip() == "[omarchy]":
            skipping = True
            continue
        if skipping:
            if line.lstrip().startswith("["):
                skipping = False
                out.append(line)
            continue
        out.append(line)

    if insert_before and block:
        idx = next((i for i, line in enumerate(out) if line.strip() == insert_before), None)
        if idx is None:
            raise CheckError(f"missing {insert_before} section in {conf_path}")
        out.insert(idx, block)

    conf_path.write_text("".join(out), encoding="utf-8")


def _configure_options(conf_path: Path, cache_dir: str) -> None:
    lines = conf_path.read_text(encoding="utf-8").splitlines(keepends=True)
    idx = next((i for i, line in enumerate(lines) if line.strip() == "[options]"), None)
    if idx is None:
        return
    cache_line = f"CacheDir = {cache_dir}/"
    additions: list[str] = []
    if not any(line.strip() == cache_line for line in lines):
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        additions.append(f"CacheDir = /var/cache/pacman/pkg/\n{cache_line}\n")
    if not any(line.startswith("ParallelDownloads") for line in lines):
        additions.append("ParallelDownloads = 8\n")
    if additions:
        lines[idx + 1 : idx + 1] = additions
        conf_path.write_text("".join(lines), encoding="utf-8")


def prepare(channel: str, arch: str, *, no_omarchy: bool = False) -> None:
    base = os.environ.get("OMARCHY_PKGS_BASE") or "https://pkgs.omarchy.org"
    conf = Path(os.environ.get("PACMAN_CONF") or "/etc/pacman.conf")
    mirrorlist = Path(os.environ.get("PACMAN_MIRRORLIST") or "/etc/pacman.d/mirrorlist")
    server = channel_mirror(channel, arch)

    mirrorlist.write_text(f"Server = {server}\n", encoding="utf-8")
    block = "" if no_omarchy else f"[omarchy]\nSigLevel = Required DatabaseOptional\nServer = {base}/{channel}/{arch}\n\n"
    _rewrite_pacman_conf(conf, drop_omarchy=True, insert_before="[core]", block=block)

    _run(["pacman", "-Syy", "--noconfirm"], check=True)
    foreign = [line for line in _run(["pacman", "-Qmq"], capture=True).stdout.splitlines() if line]
    if foreign:
        _run(["pacman", "-Rdd", "--noconfirm", *foreign], check=True)
    _run(["pacman", "-Suu", "--noconfirm"], check=True)


def _db_entry_name(desc_path: Path) -> str:
    if not desc_path.is_file():
        raise CheckError(f"missing %NAME% in {desc_path.parent.name}")
    lines = desc_path.read_text(encoding="utf-8", errors="replace").splitlines()
    name = next((lines[i + 1] for i, line in enumerate(lines) if line == "%NAME%" and i + 1 < len(lines)), "")
    if not name:
        raise CheckError(f"missing %NAME% in {desc_path.parent.name}")
    return name


def _pack_db_atomic(dest: Path, src_dir: Path | None) -> None:
    resolved = dest.resolve()
    fd, tmp_name = tempfile.mkstemp(prefix=".db.tmp.", dir=resolved.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        entries = sorted(p.name for p in src_dir.iterdir()) if src_dir is not None else []
        if entries:
            proc = _run(["bsdtar", "-czf", str(tmp_path), "--", *entries], cwd=src_dir, capture=True, stderr=subprocess.STDOUT)
        else:
            proc = _run(["bsdtar", "-czf", str(tmp_path), "-T", "/dev/null"], capture=True, stderr=subprocess.STDOUT)
        if proc.returncode != 0:
            raise CheckError(f"cannot write database {dest}: {proc.stdout.strip()}")
        os.chmod(tmp_path, 0o644)
        tmp_path.replace(resolved)
    finally:
        tmp_path.unlink(missing_ok=True)


def _extract_db_dirs(db_path: Path, dest_dir: Path) -> dict[str, Path]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    proc = _run(["bsdtar", "-xf", str(db_path), "-C", str(dest_dir)], capture=True, stderr=subprocess.STDOUT)
    if proc.returncode != 0:
        raise CheckError(f"cannot read database {db_path}: {proc.stdout.strip()}")
    return {_db_entry_name(d / "desc"): d for d in sorted(dest_dir.iterdir()) if d.is_dir()}


def split_db(channel_db: Path, from_db: Path, promoted_db: Path, names: list[str]) -> None:
    """Split channel_db and from_db using bsdtar so zstd/gz DBs work on any Python."""
    with tempfile.TemporaryDirectory(prefix="fast-ring-db-") as tmp_root:
        tmp = Path(tmp_root)
        chan_dir, from_dir, promo_dir = tmp / "channel", tmp / "from", tmp / "promoted"
        promo_dir.mkdir()
        in_channel = _extract_db_dirs(channel_db, chan_dir)
        in_from = _extract_db_dirs(from_db, from_dir)

        for name in names:
            if name not in in_from:
                raise CheckError(f"{name} is not in the source database")

        moved: set[str] = set()
        for name in names:
            if name in moved:
                continue
            moved.add(name)
            shutil.copytree(in_from[name], promo_dir / in_from[name].name)
            if name in in_channel:
                shutil.rmtree(in_channel[name])

        _pack_db_atomic(promoted_db, promo_dir)
        _pack_db_atomic(channel_db, chan_dir)


def prepare_view(channel: str, from_channel: str, arch: str, names: list[str]) -> None:
    base = os.environ.get("OMARCHY_PKGS_BASE") or "https://pkgs.omarchy.org"
    conf = Path(os.environ.get("PACMAN_CONF") or "/etc/pacman.conf")
    sync = Path(os.environ.get("PACMAN_SYNC") or "/var/lib/pacman/sync")
    cache = (os.environ.get("PKG_CACHE_DIR") or "/pkg-cache").rstrip("/")

    with tempfile.TemporaryDirectory(prefix="fast-ring-view-") as tmp_root:
        tmp = Path(tmp_root)
        chan_tmp = tmp / "channel.db"
        proc = _run(
            ["curl", "-sSL", "--retry", "3", "-o", str(chan_tmp), "-w", "%{http_code}", f"{base}/{channel}/{arch}/omarchy.db?{secrets.token_hex(4)}"],
            capture=True,
        )
        code = proc.stdout.strip() or "000"
        if proc.returncode == 0 and code == "200":
            prepare(channel, arch)
            shutil.move(str(chan_tmp), str(sync / "omarchy.db"))
        elif proc.returncode == 0 and code == "404" and channel != from_channel and channel != "edge":
            prepare(channel, arch, no_omarchy=True)
            _pack_db_atomic(sync / "omarchy.db", None)
        else:
            raise CheckError(f"cannot fetch {base}/{channel}/{arch}/omarchy.db (curl exit {proc.returncode}, HTTP {code})")

        from_tmp = tmp / "from.db"
        from_proc = _run(["curl", "-fsSL", "--retry", "3", "-o", str(from_tmp), f"{base}/{from_channel}/{arch}/omarchy.db?{secrets.token_hex(4)}"])
        if from_proc.returncode != 0:
            raise CheckError(f"cannot fetch {base}/{from_channel}/{arch}/omarchy.db (curl exit {from_proc.returncode})")
        split_db(sync / "omarchy.db", from_tmp, sync / "promoted.db", names)

    (sync / "omarchy.db.sig").unlink(missing_ok=True)
    promoted_block = f"[promoted]\nSigLevel = Required DatabaseOptional\nServer = {base}/{from_channel}/{arch}\n\n"
    if any(line.strip() == "[omarchy]" for line in conf.read_text(encoding="utf-8").splitlines()):
        _rewrite_pacman_conf(conf, insert_before="[omarchy]", block=promoted_block)
    else:
        (sync / "omarchy.db").unlink(missing_ok=True)
        _rewrite_pacman_conf(conf, insert_before="[core]", block=promoted_block)
    _configure_options(conf, cache)


def warm_cache(cache_dir: str, names: list[str]) -> None:
    if not names:
        return
    targets: set[str] = set()
    for name in names:
        proc = _run(
            ["pacman", "-S", "--print", "--print-format", "%r/%n", "--noconfirm", "--ask", "4", f"promoted/{name}"],
            capture=True, stderr=subprocess.DEVNULL,
        )
        targets.update(line for line in proc.stdout.splitlines() if REPO_PKG_RE.fullmatch(line))
    if not targets:
        return
    if _run(["pacman", "-Sddw", "--noconfirm", "--ask", "4", "--cachedir", cache_dir, *sorted(targets)]).returncode != 0:
        for name in names:
            _run(["pacman", "-Sw", "--noconfirm", "--ask", "4", "--cachedir", cache_dir, f"promoted/{name}"])


def _readelf_machine(path: str) -> str:
    proc = _run(["readelf", "-h", path], capture=True, stderr=subprocess.DEVNULL)
    for line in proc.stdout.splitlines():
        if m := re.match(r"^\s*Machine:\s*(.*)$", line):
            return m.group(1)
    return ""


def inspect_files(paths: list[str], *, compiled: bool = False, promotion: bool = False) -> list[str]:
    machine = _readelf_machine("/usr/bin/bash")
    if not machine:
        raise CheckError("cannot determine host ELF machine from /usr/bin/bash")

    shipped: dict[str, list[str]] = {}
    for path in paths:
        base = os.path.basename(path)
        if SO_FILE_RE.search(base):
            shipped.setdefault(base, []).append(os.path.dirname(path))

    problems: list[str] = []
    seen_python: set[str] = set()
    for path in paths:
        if py_match := PYTHON_DIR_RE.match(path):
            py_ver = py_match.group(1)
            if not promotion:
                problems.extend(format_problems("rule", path, ["a Python module, which breaks when Python's minor version moves"]))
                continue
            if py_ver not in seen_python and not os.access(f"/usr/bin/python{py_ver}", os.X_OK):
                seen_python.add(py_ver)
                problems.extend(format_problems("link", f"/usr/lib/python{py_ver}", [f"Python {py_ver} modules, and this channel has no Python {py_ver}"]))

        if path.startswith("/usr/lib/debug/") or os.path.islink(path) or not os.path.isfile(path) or not is_elf(path):
            continue
        if _readelf_machine(path) != machine:
            continue

        dyn = _run(["readelf", "-d", path], capture=True, stderr=subprocess.DEVNULL).stdout
        if "(NEEDED)" not in dyn:
            continue

        needed_entries = NEEDED_RE.findall(dyn)
        if compiled and (bad_sonames := rebuild_sonames(needed_entries)):
            problems.extend(format_problems("rule", path, [f"links {' '.join(bad_sonames)}, which needs rebuilds the fast ring cannot give it"]))
            continue

        prog = _run(["readelf", "-l", path], capture=True, stderr=subprocess.DEVNULL).stdout
        if (interp_match := INTERP_RE.search(prog)) and not os.path.exists(interp_match.group(1)):
            problems.extend(format_problems("link", path, [f"interpreter {interp_match.group(1)} not found"]))
            continue

        kind = elf_kind(path, prog)
        found = ldd_problems(kind, _run(["ldd", "-r", path], capture=True, stderr=subprocess.STDOUT).stdout)
        if found:
            dirs: list[str] = []
            missing_sonames = [m.group(1) for line in found if (m := NOT_FOUND_RE.match(line))]
            for soname in (*needed_entries, *missing_sonames):
                if copies := shipped.get(soname):
                    chosen = bundled_dir(path, copies)
                    if chosen and chosen not in dirs:
                        dirs.append(chosen)
            if dirs:
                ldd_env = {**os.environ, "LD_LIBRARY_PATH": ":".join(dirs)}
                found = ldd_problems(kind, _run(["ldd", "-r", path], capture=True, stderr=subprocess.STDOUT, env=ldd_env).stdout)

        if found:
            problems.extend(format_problems("link", path, [LOAD_ADDR_RE.sub("", line.lstrip()) for line in found]))

    return problems


def _read_pkginfo(pkg_file: str) -> str:
    return _run(["bsdtar", "-xOf", pkg_file, ".PKGINFO"], check=True, capture=True).stdout


def install_resolvable_dependencies(pacman_log: str, pkg_files: list[str]) -> bool:
    skip = {
        m.group(1)
        for line in pacman_log.splitlines()
        if (m := re.search(r'warning: cannot resolve "([^"]+)", a dependency of ', line))
    }
    pkginfos = [_read_pkginfo(f) for f in pkg_files]
    for info in pkginfos:
        for line in info.splitlines():
            if (m := re.match(r"^(?:pkgname|provides) = ([^=<>]*)", line)) and m.group(1):
                skip.add(m.group(1))
    wanted = [
        dep
        for info in pkginfos
        for line in info.splitlines()
        if line.startswith("depend = ")
        and (dep := line.removeprefix("depend = ")) not in skip
        and re.split(r"[<>=]", dep, maxsplit=1)[0] not in skip
    ]
    if not wanted:
        return True
    return _run(["pacman", "-S", "--needed", "--asdeps", "--noconfirm", "--noscriptlet", "--ask", "4", *wanted]).returncode == 0


def check(results_path: Path, pkg_files: list[str]) -> None:
    _write_results(results_path, [])
    lines: list[str] = []
    proc = _run(["pacman", "-U", "--noconfirm", "--noscriptlet", "--ask", "4", *pkg_files], capture=True, stderr=subprocess.STDOUT)
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout)
        if proc.stdout and not proc.stdout.endswith("\n"):
            sys.stderr.write("\n")
        missing = [
            f"{m.group(2)} needs {m.group(1)}, which this channel cannot provide"
            for line in proc.stdout.splitlines()
            if (m := CANNOT_RESOLVE_RE.search(line))
        ]
        if not missing:
            _write_results(results_path, format_problems("rule", "-", ["the packages cannot be installed on this channel"]))
            return
        lines.extend(format_problems("link", "-", missing))
        _write_results(results_path, lines)
        if not install_resolvable_dependencies(proc.stdout, pkg_files):
            _write_results(results_path, format_problems("rule", "-", ["the packages' other dependencies cannot be installed on this channel"]))
            return
        _run(["pacman", "-Udd", "--noconfirm", "--noscriptlet", "--ask", "4", *pkg_files], check=True)

    names: list[str] = []
    for pkg_file in pkg_files:
        info = _read_pkginfo(pkg_file)
        name = next((line.removeprefix("pkgname = ") for line in info.splitlines() if line.startswith("pkgname = ")), "")
        version = next((line.removeprefix("pkgver = ") for line in info.splitlines() if line.startswith("pkgver = ")), "")
        installed = _run(["pacman", "-Q", name], capture=True, stderr=subprocess.STDOUT).stdout.strip()
        if installed != f"{name} {version}":
            lines.extend(format_problems("rule", "-", [f"{name} {version} was not installed ({installed})"]))
            _write_results(results_path, lines)
            return
        names.append(name)

    ql = _run(["pacman", "-Qlq", *names], capture=True)
    if ql.returncode != 0:
        lines.extend(format_problems("rule", "-", ["pacman could not list the installed files"]))
        _write_results(results_path, lines)
        return

    installed_files = [line for line in ql.stdout.splitlines() if line and not line.endswith("/")]
    lines.extend(inspect_files(installed_files, compiled=os.environ.get("COMPILED") == "1", promotion=os.environ.get("PROMOTION") == "1"))
    _write_results(results_path, lines)


def check_plan(results_path: Path, pairs: list[str]) -> None:
    cache = Path((os.environ.get("PKG_CACHE_DIR") or "/pkg-cache").rstrip("/"))
    pkgdir = Path((os.environ.get("PACMAN_PKG_DIR") or "/var/cache/pacman/pkg").rstrip("/"))
    promoted_names: list[str] = []
    for pair in pairs:
        name, sep, expected_file = pair.partition("=")
        if not sep or not name or not expected_file:
            raise CheckError(f"invalid name=file argument: {pair}", code=2)
        promoted_names.append(f"promoted/{name}")
        proc = _run(["pacman", "-Sddp", "--print-format", "%f", f"promoted/{name}"], capture=True, stderr=subprocess.DEVNULL)
        served = proc.stdout.strip() if proc.returncode == 0 else ""
        if served != expected_file:
            _write_results(results_path, format_problems("rule", "-", [f"the source serves {served or 'nothing'} for {name}, not the planned {expected_file}"]))
            return

    if _run(["pacman", "-Sddw", "--noconfirm", *promoted_names], stdout=sys.stderr).returncode != 0:
        _write_results(results_path, format_problems("rule", "-", ["the packages cannot be downloaded from the promotion's source"]))
        return

    files = [
        str(cache / fn) if not (pkgdir / fn).is_file() and (cache / fn).is_file() else str(pkgdir / fn)
        for fn in (pair.partition("=")[2] for pair in pairs)
    ]
    check(results_path, files)


def channel_failures(edge_path: Path, channel_path: Path) -> list[str]:
    edge_links = {line for line in edge_path.read_text(encoding="utf-8").splitlines() if line.startswith("link\t")}
    return [
        line
        for line in channel_path.read_text(encoding="utf-8").splitlines()
        if line and (line.startswith("rule\t") or line not in edge_links)
    ]


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd, rest = (args[0], args[1:]) if args else ("", [])
    try:
        if cmd == "prepare" and len(rest) in (2, 3):
            if len(rest) == 3 and rest[2] != "--no-omarchy":
                raise CheckError(f"unknown option: {rest[2]}", code=2)
            prepare(rest[0], rest[1], no_omarchy=len(rest) == 3)
        elif cmd == "prepare-view" and len(rest) >= 3:
            prepare_view(rest[0], rest[1], rest[2], rest[3:])
        elif cmd == "warm-cache" and len(rest) >= 1:
            warm_cache(rest[0], rest[1:])
        elif cmd == "check" and len(rest) >= 2:
            check(Path(rest[0]), rest[1:])
        elif cmd == "check-plan" and len(rest) >= 2:
            check_plan(Path(rest[0]), rest[1:])
        elif cmd == "diff" and len(rest) == 2:
            if out := channel_failures(Path(rest[0]), Path(rest[1])):
                print("\n".join(out))
        else:
            print(
                f"usage: {sys.argv[0]} prepare <channel> <arch> [--no-omarchy]"
                " | prepare-view <channel> <from> <arch> <name>..."
                " | warm-cache <dir> <name>..."
                " | check <results> <package file>..."
                " | check-plan <results> <name>=<file>..."
                " | diff <edge results> <channel results>",
                file=sys.stderr,
            )
            return 2
    except CheckError as exc:
        print(str(exc), file=sys.stderr)
        return exc.code
    except subprocess.CalledProcessError as exc:
        return exc.returncode or 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
