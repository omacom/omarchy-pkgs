#!/usr/bin/env python3
"""Simulate the full [omarchy] + Arch package world before publishing or promoting.

Runs four checks over [omarchy] + [core] + [extra] + [multilib|alarm] using
stdlib Python 3, ctypes bindings to libalpm.so, and stdlib tarfile:
  1. alpm          Real libalpm install and -Syu transactions (including shadowed Arch rdeps)
  2. rebuild-abi   .BUILDINFO + PROFILE.json exact ABI check on rebuild_on packages
  3. versions      Lockstep groups, split-pkg version coherence, downgrades, dropped SONAMEs
  4. files         Cross-repo *.files ownership collisions
"""

from __future__ import annotations

import argparse
import ctypes
import gzip
import io
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any

try:
    from compression import zstd as _zstd
except ImportError:
    _zstd = None

ROOT = Path(__file__).resolve().parent.parent
REPO_ORDER = {
    "x86_64": ("omarchy", "core", "extra", "multilib"),
    "aarch64": ("omarchy", "core", "extra", "alarm"),
}
CHANNEL_ARCH_MIRRORS = {
    ("x86_64", "stable"): "https://stable-mirror.omarchy.org/{repo}/os/x86_64/{repo}.{ext}",
    ("x86_64", "rc"): "https://rc-mirror.omarchy.org/{repo}/os/x86_64/{repo}.{ext}",
    ("x86_64", "edge"): "https://mirror.omarchy.org/{repo}/os/x86_64/{repo}.{ext}",
    ("aarch64", "stable"): "https://arm-stable-mirror.omarchy.org/aarch64/{repo}/{repo}.{ext}",
    ("aarch64", "rc"): "https://arm-rc-mirror.omarchy.org/aarch64/{repo}/{repo}.{ext}",
    ("aarch64", "edge"): "https://arm-mirror.omarchy.org/aarch64/{repo}/{repo}.{ext}",
}
OMARCHY_CHANNEL_URL = "https://pkgs.omarchy.org/{channel}/{arch}/omarchy.{ext}"
OPS = (">=", "<=", "=", ">", "<")
_LIB_PREFIXES = (b"usr/lib/", b"usr/lib32/", b"lib/", b"lib64/", b"lib32/")


class SimError(Exception):
    pass


# --- Native libalpm ctypes bindings -----------------------------------------

ALPM_SIG_USE_DEFAULT = 1 << 30
ALPM_TRANS_FLAG_NOLOCK = 1 << 17
ALPM_Q_INSTALL_IGNOREPKG, ALPM_Q_REPLACE_PKG = 1, 2
ALPM_Q_CONFLICT_PKG, ALPM_Q_REMOVE_PKGS, ALPM_Q_SELECT_PROVIDER = 4, 16, 32
ALPM_ERR_PKG_INVALID_ARCH, ALPM_ERR_UNSATISFIED_DEPS, ALPM_ERR_CONFLICTING_DEPS = 42, 45, 46


class _AlpmList(ctypes.Structure):
    pass


_AlpmList._fields_ = [("data", ctypes.c_void_p), ("prev", ctypes.POINTER(_AlpmList)), ("next", ctypes.POINTER(_AlpmList))]


class _AlpmQuestionAny(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("answer", ctypes.c_int)]


class _AlpmDepMissing(ctypes.Structure):
    _fields_ = [("target", ctypes.c_char_p), ("depend", ctypes.c_void_p), ("causingpkg", ctypes.c_char_p)]


class _AlpmDepend(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char_p)]


class _AlpmConflict(ctypes.Structure):
    _fields_ = [("package1", ctypes.c_void_p), ("package2", ctypes.c_void_p), ("reason", ctypes.POINTER(_AlpmDepend))]


_QCB_T = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.POINTER(_AlpmQuestionAny))


def _qcb(_ctx: int, q_ptr: Any) -> None:
    q = q_ptr.contents
    if q.type in (ALPM_Q_REPLACE_PKG, ALPM_Q_INSTALL_IGNOREPKG):
        q.answer = 1
    elif q.type in (ALPM_Q_CONFLICT_PKG, ALPM_Q_REMOVE_PKGS, ALPM_Q_SELECT_PROVIDER):
        q.answer = 0


_QUESTION_CB = _QCB_T(_qcb)
_LIBC = ctypes.CDLL(None)
_LIBC.free.argtypes, _LIBC.free.restype = [ctypes.c_void_p], None


def _load_libalpm() -> ctypes.CDLL | None:
    vp, cp, ci, lp = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.POINTER(_AlpmList)
    for lib in ("libalpm.so.16", "libalpm.so.15", "libalpm.so"):
        try:
            a = ctypes.CDLL(lib)
        except OSError:
            continue
        for name, args, res in (
            ("alpm_pkg_vercmp", [cp, cp], ci),
            ("alpm_initialize", [cp, cp, ctypes.POINTER(ci)], vp),
            ("alpm_release", [vp], ci),
            ("alpm_errno", [vp], ci),
            ("alpm_strerror", [ci], cp),
            ("alpm_option_add_architecture", [vp, cp], ci),
            ("alpm_option_set_questioncb", [vp, _QCB_T, vp], ci),
            ("alpm_register_syncdb", [vp, cp, ci], vp),
            ("alpm_get_syncdbs", [vp], lp),
            ("alpm_db_get_name", [vp], cp),
            ("alpm_db_get_pkgcache", [vp], lp),
            ("alpm_db_get_pkg", [vp, cp], vp),
            ("alpm_dep_compute_string", [vp], vp),
            ("alpm_trans_init", [vp, ci], ci),
            ("alpm_trans_release", [vp], ci),
            ("alpm_add_pkg", [vp, vp], ci),
            ("alpm_sync_sysupgrade", [vp, ci], ci),
            ("alpm_trans_prepare", [vp, ctypes.POINTER(lp)], ci),
            ("alpm_trans_get_add", [vp], lp),
            ("alpm_pkg_get_db", [vp], vp),
            ("alpm_list_free", [lp], None),
            ("alpm_depmissing_free", [vp], None),
            ("alpm_conflict_free", [vp], None),
        ):
            fn = getattr(a, name)
            fn.argtypes, fn.restype = args, res
        for name in ("alpm_pkg_get_name", "alpm_pkg_get_base", "alpm_pkg_get_version", "alpm_pkg_get_arch", "alpm_pkg_get_filename"):
            fn = getattr(a, name)
            fn.argtypes, fn.restype = [vp], cp
        for name in ("alpm_pkg_get_depends", "alpm_pkg_get_provides", "alpm_pkg_get_conflicts", "alpm_pkg_get_replaces"):
            fn = getattr(a, name)
            fn.argtypes, fn.restype = [vp], lp
        return a
    return None


_LIBALPM = _load_libalpm()


def _require_libalpm() -> ctypes.CDLL:
    if _LIBALPM is None:
        raise SimError("libalpm shared library not found (must run on Arch Linux with pacman/libalpm)")
    return _LIBALPM


def _alpm_iter(lst: Any):
    cur = lst
    while cur:
        yield cur.contents.data
        cur = cur.contents.next


def _alpm_str(raw: bytes | None, default: str = "") -> str:
    return raw.decode("utf-8", "replace") if raw else default


def _alpm_deplist(alpm: ctypes.CDLL, lst: Any) -> list[str]:
    out: list[str] = []
    for dep in _alpm_iter(lst):
        ptr = alpm.alpm_dep_compute_string(dep)
        if ptr:
            out.append(ctypes.string_at(ptr).decode("utf-8", "replace"))
            _LIBC.free(ptr)
    return out


def _prep_sync_dir(dbdir: Path, src_dir: Path, repos: tuple[str, ...]) -> None:
    sync_dir, local_dir = dbdir / "sync", dbdir / "local"
    sync_dir.mkdir(parents=True, exist_ok=True)
    local_dir.mkdir(parents=True, exist_ok=True)
    (local_dir / "ALPM_DB_VERSION").write_text("9\n")
    for r in repos:
        src = src_dir / f"{r}.db"
        if not src.is_file():
            raise SimError(f"missing repository database: {src}")
        dst = sync_dir / f"{r}.db"
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        dst.symlink_to(src.resolve())


def _init_sync(alpm: ctypes.CDLL, dbdir: Path, arch: str, repos: tuple[str, ...]) -> int:
    err = ctypes.c_int(0)
    bdir = str(dbdir).encode()
    h = alpm.alpm_initialize(bdir, bdir, ctypes.byref(err))
    if not h:
        raise SimError(f"alpm_initialize({dbdir}): {_alpm_str(alpm.alpm_strerror(err.value))}")
    alpm.alpm_option_add_architecture(h, arch.encode())
    alpm.alpm_option_set_questioncb(h, _QUESTION_CB, None)
    for r in repos:
        db = alpm.alpm_register_syncdb(h, r.encode(), ALPM_SIG_USE_DEFAULT)
        if not db:
            alpm.alpm_release(h)
            raise SimError(f"alpm_register_syncdb({r}) failed")
        cache = alpm.alpm_db_get_pkgcache(db)
        if not cache and alpm.alpm_errno(h) != 0:
            err_s = _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(h)))
            alpm.alpm_release(h)
            raise SimError(f"failed to load sync database {r}.db: {err_s}")
    return int(h)


def _find_spec(alpm: ctypes.CDLL, h: int, spec: str) -> int | None:
    dbs = alpm.alpm_get_syncdbs(h)
    if "/" in spec:
        repo, name = spec.split("/", 1)
        rb, nb = repo.encode(), name.encode()
        for db in _alpm_iter(dbs):
            if alpm.alpm_db_get_name(db) == rb:
                pkg = alpm.alpm_db_get_pkg(db, nb)
                return int(pkg) if pkg else None
        return None
    nb = spec.encode()
    for db in _alpm_iter(dbs):
        if pkg := alpm.alpm_db_get_pkg(db, nb):
            return int(pkg)
    return None


def _fmt_alpm_err(alpm: ctypes.CDLL, h: int, data: Any) -> str:
    err = alpm.alpm_errno(h)
    parts: list[str] = []
    if err == ALPM_ERR_UNSATISFIED_DEPS and data:
        for ptr in _alpm_iter(data):
            m = ctypes.cast(ptr, ctypes.POINTER(_AlpmDepMissing)).contents
            dp = alpm.alpm_dep_compute_string(m.depend)
            ds = ctypes.string_at(dp).decode("utf-8", "replace") if dp else ""
            if dp:
                _LIBC.free(dp)
            tgt = _alpm_str(m.target)
            parts.append(f"installing {_alpm_str(m.causingpkg)} breaks dependency '{ds}' required by {tgt}" if m.causingpkg else f"{tgt} requires '{ds}' (unsatisfied)")
            alpm.alpm_depmissing_free(ptr)
        alpm.alpm_list_free(data)
    elif err == ALPM_ERR_CONFLICTING_DEPS and data:
        for ptr in _alpm_iter(data):
            c = ctypes.cast(ptr, ctypes.POINTER(_AlpmConflict)).contents
            p1, p2 = _alpm_str(alpm.alpm_pkg_get_name(c.package1)), _alpm_str(alpm.alpm_pkg_get_name(c.package2))
            reason = _alpm_str(c.reason.contents.name, "conflict") if c.reason else "conflict"
            parts.append(f"{p1} conflicts with {p2} ({reason})")
            alpm.alpm_conflict_free(ptr)
        alpm.alpm_list_free(data)
    elif err == ALPM_ERR_PKG_INVALID_ARCH and data:
        for ptr in _alpm_iter(data):
            if ptr:
                parts.append(f"invalid architecture: {ctypes.string_at(ptr).decode('utf-8', 'replace')}")
                _LIBC.free(ptr)
        alpm.alpm_list_free(data)
    else:
        parts.append(_alpm_str(alpm.alpm_strerror(err)))
        if data:
            alpm.alpm_list_free(data)
    return "; ".join(parts).replace("\n", " ").replace("\r", " ").replace("\t", " ")


def _snapshot_pkg(alpm: ctypes.CDLL, pkg: int) -> dict[str, Any]:
    name = _alpm_str(alpm.alpm_pkg_get_name(pkg))
    return {
        "name": name, "base": _alpm_str(alpm.alpm_pkg_get_base(pkg), name),
        "version": _alpm_str(alpm.alpm_pkg_get_version(pkg)), "arch": _alpm_str(alpm.alpm_pkg_get_arch(pkg), "any"),
        "filename": _alpm_str(alpm.alpm_pkg_get_filename(pkg)),
        "depends": _alpm_deplist(alpm, alpm.alpm_pkg_get_depends(pkg)),
        "provides": _alpm_deplist(alpm, alpm.alpm_pkg_get_provides(pkg)),
        "conflicts": _alpm_deplist(alpm, alpm.alpm_pkg_get_conflicts(pkg)),
        "replaces": _alpm_deplist(alpm, alpm.alpm_pkg_get_replaces(pkg)),
    }


def _write_local_pkg(local_dir: Path, p: dict[str, Any]) -> None:
    pdir = local_dir / f"{p['name']}-{p['version']}"
    pdir.mkdir(exist_ok=True)
    lines = [f"%NAME%\n{p['name']}\n", f"%VERSION%\n{p['version']}\n", f"%BASE%\n{p['base']}\n", f"%ARCH%\n{p['arch']}\n"]
    for hdr, key in (("DEPENDS", "depends"), ("PROVIDES", "provides"), ("CONFLICTS", "conflicts"), ("REPLACES", "replaces")):
        if p[key]:
            lines.append(f"%{hdr}%\n" + "\n".join(p[key]) + "\n")
    (pdir / "desc").write_text("\n".join(lines) + "\n")
    (pdir / "files").write_text("%FILES%\n\n")


def _run_upgrade_batch(args: tuple[str, tuple[str, ...], str, list[tuple[str, list[dict[str, Any]]]]]) -> list[tuple[str, str, str]]:
    """Worker entrypoint for ProcessPoolExecutor: test -Syu on prepared local-DB closures."""
    arch, repos, after_dir_s, batch = args
    alpm = _require_libalpm()
    after_dir = Path(after_dir_s)
    fails: list[tuple[str, str, str]] = []
    with tempfile.TemporaryDirectory(prefix="world-sim-upg-") as td:
        udir = Path(td)
        _prep_sync_dir(udir, after_dir, repos)
        ulocal = udir / "local"
        for label, closure in batch:
            for child in ulocal.iterdir():
                shutil.rmtree(child) if child.is_dir() else child.unlink()
            (ulocal / "ALPM_DB_VERSION").write_text("9\n")
            for p in closure:
                _write_local_pkg(ulocal, p)
            uh = _init_sync(alpm, udir, arch, repos)
            try:
                if alpm.alpm_trans_init(uh, ALPM_TRANS_FLAG_NOLOCK) != 0:
                    raise SimError(f"alpm_trans_init failed for upgrade [{label}]")
                adata = ctypes.POINTER(_AlpmList)()
                if alpm.alpm_sync_sysupgrade(uh, 0) != 0:
                    fails.append((label, "sysupgrade", _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(uh)))))
                elif alpm.alpm_trans_prepare(uh, ctypes.byref(adata)) != 0:
                    fails.append((label, _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(uh))), _fmt_alpm_err(alpm, uh, adata)))
                alpm.alpm_trans_release(uh)
            finally:
                alpm.alpm_release(uh)
    return fails


# --- Helpers & WorldView ----------------------------------------------------

def vercmp(a: str, b: str) -> int:
    return 0 if a == b else int(_require_libalpm().alpm_pkg_vercmp(a.encode(), b.encode()))


def split_dep(dep: str) -> tuple[str, str | None, str | None]:
    for op in OPS:
        if op in dep:
            n, v = dep.split(op, 1)
            return n, op, v
    return dep, None, None


def satisfies(have: str | None, op: str | None, want: str | None) -> bool:
    if op is None or want is None:
        return True
    if have is None:
        return False
    if "-" not in want:
        have = have.split("-", 1)[0]
    c = vercmp(have, want)
    return {">=": c >= 0, "<=": c <= 0, "=": c == 0, ">": c > 0, "<": c < 0}[op]


def upstream_pkgver(ver: str) -> str:
    no_epoch = ver.split(":", 1)[1] if ":" in ver else ver
    return no_epoch.rsplit("-", 1)[0] if "-" in no_epoch else no_epoch


def packages_conflict(a: dict[str, Any], b: dict[str, Any], *, include_replaces: bool = False) -> bool:
    def one_way(x: dict[str, Any], y: dict[str, Any]) -> bool:
        y_syms: dict[str, list[str | None]] = {y["name"]: [y["version"]]}
        for p in y["provides"]:
            pn, _, pv = split_dep(p)
            y_syms.setdefault(pn, []).append(pv)
        for c in x["conflicts"] + (x["replaces"] if include_replaces else []):
            cn, op, cv = split_dep(c)
            if cn in y_syms and any(satisfies(yv, op, cv) for yv in y_syms[cn]):
                return True
        return False
    return one_way(a, b) or one_way(b, a)


def decompress_bytes(raw: bytes, *, allow_truncated: bool = False) -> bytes:
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        if _zstd is None:
            raise SimError("zstd decompression requires Python 3.14+ compression.zstd")
        try:
            return _zstd.ZstdDecompressor().decompress(raw) if allow_truncated else _zstd.decompress(raw)
        except Exception as exc:
            if allow_truncated:
                return b""
            raise SimError(f"zstd decompression failed: {exc}") from exc
    if raw[:4] == b"\xfd7zX":
        try:
            return lzma.LZMADecompressor().decompress(raw) if allow_truncated else lzma.decompress(raw)
        except lzma.LZMAError as exc:
            if allow_truncated:
                return b""
            raise SimError(f"xz decompression failed: {exc}") from exc
    if raw[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(raw)
        except EOFError:
            if allow_truncated:
                return b""
            raise
    return raw


class WorldView:
    def __init__(self, arch: str, dbs: dict[str, dict[str, dict[str, Any]]]) -> None:
        self.arch = arch
        self.repos = REPO_ORDER[arch]
        self.dbs = dbs
        self.effective: dict[str, tuple[str, dict[str, Any]]] = {}
        self.shadowed: set[str] = set()
        self.om_provides: set[str] = set()
        for repo in self.repos:
            for name, pkg in dbs[repo].items():
                if repo == "omarchy":
                    self.om_provides.add(name)
                    self.om_provides.update(split_dep(p)[0] for p in pkg["provides"])
                if name not in self.effective:
                    self.effective[name] = (repo, pkg)
                elif repo != "omarchy" and name in dbs["omarchy"]:
                    self.shadowed.add(name)

    def version(self, name: str) -> str | None:
        item = self.effective.get(name)
        return item[1]["version"] if item else None


def open_world(arch: str, src_dir: Path, dbdir: Path) -> tuple[WorldView, int]:
    alpm = _require_libalpm()
    repos = REPO_ORDER[arch]
    _prep_sync_dir(dbdir, src_dir, repos)
    h = _init_sync(alpm, dbdir, arch, repos)
    dbs: dict[str, dict[str, dict[str, Any]]] = {}
    for repo, db in zip(repos, _alpm_iter(alpm.alpm_get_syncdbs(h))):
        dbs[repo] = {
            (p := _snapshot_pkg(alpm, pkg))["name"]: p
            for pkg in _alpm_iter(alpm.alpm_db_get_pkgcache(db))
        }
    return WorldView(arch, dbs), h


def load_pkgbuild_metadata(pkgbuilds_dir: Path | None, *, explicit: bool = False) -> tuple[dict[str, list[str]], dict[str, list[str]], set[str], dict[str, list[str]]]:
    migration_packages: dict[str, list[str]] = {}
    rebuild_on: dict[str, list[str]] = {}
    lockstep: dict[str, list[str]] = {}
    rebuild_in_pr: set[str] = set()
    if not pkgbuilds_dir:
        return rebuild_on, lockstep, rebuild_in_pr, migration_packages
    if not pkgbuilds_dir.is_dir():
        if explicit:
            raise SimError(f"missing --pkgbuilds-dir: {pkgbuilds_dir}")
        return rebuild_on, lockstep, rebuild_in_pr, migration_packages
    for meta_path in sorted(pkgbuilds_dir.glob("*/.omarchy/package.json")):
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SimError(f"invalid metadata {meta_path}: {exc}") from exc
        if not isinstance(data, dict):
            continue
        base = meta_path.parent.parent.name
        if base == "omarchy":
            declared = data.get("migration_packages", {})
            if not isinstance(declared, dict):
                raise SimError(f"migration_packages must be an object in {meta_path}")
            package_spec = re.compile(r"[a-z0-9@][a-z0-9@._+-]*(?:(?:>=|<=|=|>|<)[^<=>\s]+)?")
            for timestamp, specs in declared.items():
                if (not timestamp.isdigit() or not isinstance(specs, list) or not specs
                        or not all(isinstance(spec, str) and package_spec.fullmatch(spec) for spec in specs)):
                    raise SimError(f"invalid migration_packages entry {timestamp} in {meta_path}")
                migration_packages[timestamp] = specs
        if isinstance(data.get("rebuild_on"), list) and data["rebuild_on"]:
            rebuild_on[base] = [t for t in data["rebuild_on"] if isinstance(t, str) and t]
            if data.get("rebuild_in_pr") is True:
                rebuild_in_pr.add(base)
        if isinstance(data.get("lockstep"), str) and data["lockstep"]:
            lockstep.setdefault(data["lockstep"], []).append(base)
    return rebuild_on, lockstep, rebuild_in_pr, migration_packages


# --- Gate 1: Real libalpm installs & -Syu upgrades --------------------------

def _alpm_finding(op: str, label: str, reason: str, detail: str, world: WorldView) -> dict[str, Any]:
    gate = "alpm-install" if op == "INSTALL" else "alpm-upgrade"
    return {"gate": gate, "kind": op.lower(), "package": label, "version": world.version(label.split("/", 1)[-1]) or "", "key": f"{gate}:{label}:{detail}", "detail": f"libalpm {op} [{label}] failed ({reason}): {detail}"}


def gate_alpm(
    after: WorldView, after_h: int, after_dir: Path,
    before: WorldView | None, before_h: int, *, audit: bool,
) -> tuple[list[dict[str, Any]], set[str], dict[str, int]]:
    alpm = _require_libalpm()
    om_after = after.dbs["omarchy"]
    ref = before if before is not None else after
    diff_mode = before is not None and not audit

    changed = (
        {n for n, (r, p) in after.effective.items() if n not in before.effective or before.effective[n][0] != r or before.effective[n][1]["version"] != p["version"]}
        | (set(before.effective) - set(after.effective))
    ) if before is not None else set(om_after)

    # 1. Installs: [omarchy] pkgs (incl. consumers of retired/changed deps) + shadowed/retired Arch rdeps
    retired_syms = (before.om_provides - after.om_provides) if before is not None else set()
    changed_syms: set[str] = set(changed)
    for w in (after, before):
        if w is not None:
            for n in changed:
                if n in w.effective:
                    changed_syms.update(split_dep(pr)[0] for pr in w.effective[n][1]["provides"])
    install_jobs: list[tuple[str, list[str]]] = [
        (n, [f"omarchy/{n}"])
        for n, pkg in sorted(om_after.items())
        if not n.endswith("-debug") and (
            not diff_mode
            or n in changed
            or any(split_dep(d)[0] in retired_syms or (split_dep(d)[1] is not None and split_dep(d)[0] in changed_syms) for d in pkg["depends"])
        )
    ]
    all_shadowed_syms: set[str] = set()
    changed_shadowed_syms: set[str] = set()
    for n in after.shadowed:
        syms = {n} | {split_dep(pr)[0] for pr in om_after[n]["provides"]}
        all_shadowed_syms |= syms
        if n in changed:
            changed_shadowed_syms |= syms
    seen_inst = {lbl for lbl, _ in install_jobs}
    for r in after.repos[1:]:
        for n, pkg in sorted(after.dbs[r].items()):
            if n in om_after or n.endswith("-debug") or f"{r}/{n}" in seen_inst:
                continue
            watch_shadowed = all_shadowed_syms if (not diff_mode or n in changed) else changed_shadowed_syms
            for dep in pkg["depends"]:
                dn, op, _ = split_dep(dep)
                if (dn in watch_shadowed and op is not None and not (dn in om_after and packages_conflict(om_after[dn], pkg, include_replaces=True))) or dn in retired_syms:
                    seen_inst.add(f"{r}/{n}")
                    install_jobs.append((f"{r}/{n}", [f"{r}/{n}"]))
                    break

    # 2. Upgrades: packages affected by changed/shadowed symbols or [omarchy] replaces=
    trigger_syms: set[str] = set()
    if diff_mode:
        trigger_syms |= changed
        for w in (after, before):
            assert w is not None
            for n in changed:
                if n in w.effective:
                    p = w.effective[n][1]
                    trigger_syms.update(split_dep(x)[0] for x in p["provides"] + p["conflicts"] + p["replaces"])
    else:
        trigger_syms |= after.shadowed
        for n in after.shadowed:
            trigger_syms.update(split_dep(p)[0] for p in om_after[n]["provides"])
    om_replaces = {split_dep(rep)[0] for p in om_after.values() for rep in p["replaces"]}

    upgrade_jobs: list[str] = []
    for r in ref.repos:
        for n, pkg in sorted(ref.dbs[r].items()):
            if n.endswith("-debug"):
                continue
            if (
                n in om_replaces
                or (diff_mode and (n in trigger_syms or any(split_dep(p)[0] in trigger_syms for p in pkg["provides"])))
                or any(split_dep(d)[0] in trigger_syms and (diff_mode or split_dep(d)[1] is not None or r == "omarchy") for d in pkg["depends"])
                or any(split_dep(c)[0] in trigger_syms for c in pkg["conflicts"] + pkg["replaces"])
            ):
                upgrade_jobs.append(f"{r}/{n}")

    def check_install(h: int, world: WorldView, label: str, specs: list[str]) -> dict[str, Any] | None:
        if alpm.alpm_trans_init(h, ALPM_TRANS_FLAG_NOLOCK) != 0:
            raise SimError(f"alpm_trans_init failed for install [{label}]")
        try:
            for sp in specs:
                pkg = _find_spec(alpm, h, sp)
                if pkg is None:
                    return _alpm_finding("INSTALL", label, "not_found", "package not found", world)
                if alpm.alpm_add_pkg(h, pkg) != 0:
                    err_s = _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(h)))
                    return _alpm_finding("INSTALL", label, err_s, err_s, world)
            data = ctypes.POINTER(_AlpmList)()
            if alpm.alpm_trans_prepare(h, ctypes.byref(data)) != 0:
                return _alpm_finding("INSTALL", label, _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(h))), _fmt_alpm_err(alpm, h, data), world)
            om_w = world.dbs["omarchy"]
            bypassed = [
                f"{_alpm_str(alpm.alpm_db_get_name(db))}/{nm}={_alpm_str(alpm.alpm_pkg_get_version(ap))} (omarchy serves {om_w[nm]['version']})"
                for ap in _alpm_iter(alpm.alpm_trans_get_add(h))
                if (nm := _alpm_str(alpm.alpm_pkg_get_name(ap))) in world.shadowed
                and (db := alpm.alpm_pkg_get_db(ap)) and _alpm_str(alpm.alpm_db_get_name(db)) != "omarchy"
            ]
            if bypassed:
                return _alpm_finding("INSTALL", label, "shadowed_bypass", f"bypassed [omarchy] to pull {', '.join(bypassed)}", world)
            return None
        finally:
            alpm.alpm_trans_release(h)

    findings: list[dict[str, Any]] = []
    base_install_keys: set[str] = set()
    for label, specs in install_jobs:
        finding = check_install(after_h, after, label, specs)
        if finding is not None:
            findings.append(finding)
            if diff_mode and before is not None and label.split("/", 1)[-1] not in changed:
                if (bf := check_install(before_h, before, label, specs)) is not None:
                    base_install_keys.add(bf["key"])

    # Collect baseline closures that actually need -Syu, then test in parallel via ProcessPoolExecutor
    replaces_b = {split_dep(rep)[0].encode() for rpkgs in after.dbs.values() for p in rpkgs.values() for rep in p["replaces"]}
    after_dbs = list(_alpm_iter(alpm.alpm_get_syncdbs(after_h)))
    pending: list[tuple[str, list[dict[str, Any]]]] = []
    for spec in upgrade_jobs:
        if alpm.alpm_trans_init(before_h, ALPM_TRANS_FLAG_NOLOCK) != 0:
            raise SimError(f"alpm_trans_init failed for baseline [{spec}]")
        pkg = _find_spec(alpm, before_h, spec)
        bdata = ctypes.POINTER(_AlpmList)()
        if pkg is None or alpm.alpm_add_pkg(before_h, pkg) != 0 or alpm.alpm_trans_prepare(before_h, ctypes.byref(bdata)) != 0:
            if bdata:
                _fmt_alpm_err(alpm, before_h, bdata)
            alpm.alpm_trans_release(before_h)
            continue
        closure = list(_alpm_iter(alpm.alpm_trans_get_add(before_h)))
        needs_upg = False
        for lpkg in closure:
            nb = alpm.alpm_pkg_get_name(lpkg)
            if nb in replaces_b:
                needs_upg = True
                break
            lv = alpm.alpm_pkg_get_version(lpkg)
            for db in after_dbs:
                if spkg := alpm.alpm_db_get_pkg(db, nb):
                    if alpm.alpm_pkg_vercmp(alpm.alpm_pkg_get_version(spkg), lv) > 0:
                        needs_upg = True
                    break
            if needs_upg:
                break
        if needs_upg:
            pending.append((spec, [_snapshot_pkg(alpm, p) for p in closure]))
        alpm.alpm_trans_release(before_h)

    if pending:
        nw = min(8, os.cpu_count() or 4, len(pending))
        if len(pending) < 4 or nw <= 1:
            raw_fails = _run_upgrade_batch((after.arch, after.repos, str(after_dir), pending))
        else:
            chunks = [(after.arch, after.repos, str(after_dir), pending[i::nw]) for i in range(nw)]
            with ProcessPoolExecutor(max_workers=nw) as ex:
                raw_fails = [item for sub in ex.map(_run_upgrade_batch, chunks) for item in sub]
        for label, reason, detail in raw_fails:
            findings.append(_alpm_finding("UPGRADE", label, reason, detail, after))

    return findings, base_install_keys, {"installs_simulated": len(install_jobs), "upgrades_simulated": len(upgrade_jobs)}


# --- Gate 2: rebuild_on .BUILDINFO + PROFILE.json ABI check -----------------

def _extract_abi_meta(raw: bytes, *, allow_truncated: bool) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    tar_bytes = decompress_bytes(raw, allow_truncated=allow_truncated)
    if not tar_bytes:
        return None, None
    installed, profile = None, None
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
            for m in tf:
                if not m.isfile():
                    continue
                if m.name == ".BUILDINFO":
                    fobj = tf.extractfile(m)
                    data = fobj.read() if fobj else b""
                    if len(data) < m.size:
                        break
                    installed = {p[0]: f"{p[1]}-{p[2]}" for ln in data.decode("utf-8", "replace").splitlines() if ln.startswith("installed = ") and len(p := ln[12:].rsplit("-", 3)) == 4}
                elif m.name.startswith("usr/share/") and m.name.endswith("/PROFILE.json"):
                    fobj = tf.extractfile(m)
                    data = fobj.read() if fobj else b""
                    if len(data) < m.size:
                        break
                    try:
                        profile = json.loads(data.decode("utf-8", "replace"))
                    except ValueError:
                        profile = {"_error": "invalid PROFILE.json"}
    except (tarfile.ReadError, EOFError):
        pass
    return installed, profile


def _read_abi_meta(fn: str, *, pkg_dir: Path | None, pkg_base_urls: list[str], need_profile: bool, cache: dict[tuple[str, bool], tuple[Any, Any, str]] | None = None):
    if cache is not None and (fn, need_profile) in cache:
        return cache[(fn, need_profile)]
    if pkg_dir is not None and (pkg_dir / fn).is_file():
        res = (*_extract_abi_meta((pkg_dir / fn).read_bytes(), allow_truncated=False), "local")
        if cache is not None:
            cache[(fn, need_profile)] = res
        return res
    for idx, base_url in enumerate(pkg_base_urls):
        url = f"{base_url.rstrip('/')}/{fn}"
        missing = False
        for end_b in ((None,) if need_profile else (65535, 524287, None)):
            hdrs = {"User-Agent": "omarchy-world-sim/1.0", **({"Range": f"bytes=0-{end_b}"} if end_b else {})}
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=30) as r:
                    chunk = r.read()
            except urllib.error.HTTPError as exc:
                if exc.code == 404 and idx + 1 < len(pkg_base_urls):
                    missing = True
                    break
                raise SimError(f"failed to fetch {url}: {exc}") from exc
            except urllib.error.URLError as exc:
                raise SimError(f"failed to fetch {url}: {exc}") from exc
            inst, prof = _extract_abi_meta(chunk, allow_truncated=(end_b is not None))
            if inst is not None and (not need_profile or prof is not None or end_b is None):
                res = (inst, prof, "http")
                if cache is not None:
                    cache[(fn, need_profile)] = res
                return res
        if not missing:
            res = (None, None, "buildinfo-not-found")
            if cache is not None:
                cache[(fn, need_profile)] = res
            return res
    return None, None, "no-source"


def gate_rebuild_abi(
    world: WorldView, rebuild_on: dict[str, list[str]], profile_pkgs: set[str],
    *, pkg_dir: Path | None, pkg_base_urls: list[str], skip_rebuild_abi: bool = False,
    abi_cache: dict[tuple[str, bool], tuple[Any, Any, str]] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    if not rebuild_on or skip_rebuild_abi:
        return [], 0
    base_to_pkgs: dict[str, list[str]] = {}
    for n, (_, p) in sorted(world.effective.items()):
        if not n.endswith("-debug"):
            base_to_pkgs.setdefault(p["base"], []).append(n)
    targets, seen = [], set()
    for name, pkg in sorted(world.dbs["omarchy"].items()):
        if name.endswith("-debug") or pkg["base"] not in rebuild_on:
            continue
        need_prof = name in profile_pkgs or name == "cua-hyprland-plugin"
        if pkg["base"] not in seen or need_prof:
            seen.add(pkg["base"])
            targets.append((name, pkg["version"], pkg["filename"], rebuild_on[pkg["base"]], need_prof))
    if not targets:
        return [], 0
    if pkg_dir is None and not pkg_base_urls:
        sample = ", ".join(t[0] for t in targets[:5]) + (f" (+{len(targets) - 5} more)" if len(targets) > 5 else "")
        raise SimError(f"rebuild_on packages present ({sample}) but neither --pkg-dir nor --pkg-base-url was provided (pass --skip-rebuild-abi to skip)")

    with ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(lambda t: (*t, *_read_abi_meta(t[2], pkg_dir=pkg_dir, pkg_base_urls=pkg_base_urls, need_profile=t[4], cache=abi_cache)), targets))

    findings: list[dict[str, Any]] = []
    for name, ver, _, triggers, need_prof, inst, prof, src in results:
        if inst is None:
            findings.append({"gate": "rebuild-abi", "kind": "missing-buildinfo", "package": name, "version": ver, "key": f"rebuild-abi:{name}:missing-buildinfo", "detail": f"{name} {ver} declares rebuild_on={triggers} but .BUILDINFO could not be read ({src})"})
            continue
        for trig in triggers:
            if trig in world.effective and (trig in inst or trig not in base_to_pkgs):
                check_names = [trig]
            elif trig in base_to_pkgs:
                check_names = [cn for cn in base_to_pkgs[trig] if cn in inst] or [base_to_pkgs[trig][0]]
            else:
                check_names = [trig]
            for cn in check_names:
                bv, sv = inst.get(cn), world.version(cn)
                if bv is None or sv is None or bv != sv:
                    findings.append({"gate": "rebuild-abi", "kind": "buildinfo-mismatch", "package": name, "version": ver, "key": f"rebuild-abi:{name}:{cn}:{bv}->{sv}", "detail": f"{name} {ver} was built against {cn}={bv}, but channel serves {cn}={sv}"})
        if need_prof and prof is None:
            findings.append({"gate": "rebuild-abi", "kind": "missing-profile", "package": name, "version": ver, "key": f"rebuild-abi:{name}:missing-profile", "detail": f"{name} {ver} owns PROFILE.json, but it could not be read ({src})"})
        elif isinstance(prof, dict):
            if "_error" in prof:
                findings.append({"gate": "rebuild-abi", "kind": "profile-error", "package": name, "version": ver, "key": f"rebuild-abi:{name}:profile-invalid", "detail": f"{name} {ver} has unreadable PROFILE.json"})
            else:
                pins = {k: v for k, v in (prof.get("runtime", {}).get("packages") or {}).items() if isinstance(k, str) and isinstance(v, str)}
                if isinstance(hv := (prof.get("hyprland") or {}).get("package_version"), str):
                    pins["hyprland"] = hv
                for dn, pv in sorted(pins.items()):
                    if (sv := world.version(dn)) is None or pv != sv:
                        findings.append({"gate": "rebuild-abi", "kind": "profile-pin-mismatch", "package": name, "version": ver, "key": f"rebuild-abi:{name}:profile:{dn}:{pv}->{sv}", "detail": f"{name} {ver} PROFILE.json requires {dn}={pv}, but channel serves {dn}={sv}"})
    return findings, len(targets)


# --- Gate 3: Lockstep, split-pkg coherence, downgrades, dropped SONAMEs -----

def gate_lockstep(world: WorldView, lockstep_groups: dict[str, list[str]]) -> list[dict[str, Any]]:
    findings, om = [], world.dbs["omarchy"]
    for group, bases in sorted(lockstep_groups.items()):
        anchors = {n for n, p in om.items() if not n.endswith("-debug") and p["base"] in set(bases) and not n.startswith("linux-")}
        if not anchors:
            continue
        versions: dict[str, list[str]] = {}
        for n in sorted(anchors):
            versions.setdefault(upstream_pkgver(om[n]["version"]), []).append(f"omarchy/{n}={om[n]['version']}")
        for n, (repo, pkg) in sorted(world.effective.items()):
            if n.endswith("-debug"):
                continue
            for dep in pkg["depends"]:
                dn, op, dv = split_dep(dep)
                if dn in anchors and op == "=" and dv and not (repo != "omarchy" and dn in om and packages_conflict(om[dn], pkg, include_replaces=True)):
                    versions.setdefault(upstream_pkgver(dv), []).append(f"{repo}/{n} pins {dep}")
        if len(versions) > 1:
            summary = "; ".join(f"{uv} ({', '.join(srcs)})" for uv, srcs in sorted(versions.items()))
            findings.append({"gate": "lockstep", "kind": "lockstep-split", "package": f"lockstep:{group}", "version": ",".join(sorted(versions)), "key": f"lockstep:{group}", "detail": f"lockstep group '{group}' is split across versions: {summary}"})
    return findings


def gate_split_pkg(world: WorldView) -> list[dict[str, Any]]:
    by_base: dict[str, list[tuple[str, str]]] = {}
    for name, pkg in sorted(world.dbs["omarchy"].items()):
        if not name.endswith("-debug"):
            by_base.setdefault(pkg["base"], []).append((name, pkg["version"]))
    return [
        {"gate": "split-pkg", "kind": "split_version_mismatch", "package": f"pkgbase:{base}", "version": ",".join(sorted({v for _, v in ms})), "key": f"split-pkg:{base}:{', '.join(f'{n}={v}' for n, v in ms)}", "detail": f"split pkgbase '{base}' has mismatched versions in [omarchy]: {', '.join(f'{n}={v}' for n, v in ms)}"}
        for base, ms in sorted(by_base.items()) if len({v for _, v in ms}) > 1
    ]


def gate_forward_only(before: WorldView, after: WorldView) -> list[dict[str, Any]]:
    return [
        {"gate": "version-downgrade", "kind": "downgrade", "package": f"omarchy/{n}", "version": ap["version"], "key": f"version-downgrade:{n}:{bp['version']}->{ap['version']}", "detail": f"omarchy/{n} downgraded from {bp['version']} to {ap['version']} (breaks pacman -Syu)"}
        for n, ap in sorted(after.dbs["omarchy"].items())
        if (bp := before.dbs["omarchy"].get(n)) is not None and vercmp(ap["version"], bp["version"]) < 0
    ]


def gate_dropped_sonames(
    after: WorldView, changed: set[str], before_so: dict[str, list[str]], after_so: dict[str, list[str]],
    *, pending_rebuild_pkgs: set[str] | None = None, rebuild_on: dict[str, list[str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not before_so:
        return [], []
    surviving = {so for sos in after_so.values() for so in sos}
    def has_prefix(so: str) -> bool:
        base, ver = so.split(".so.", 1)
        parts = ver.split(".")
        return any(f"{base}.so.{'.'.join(parts[:i])}" in surviving for i in range(len(parts) - 1, 0, -1))
    findings: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    for pkg, old_sos in sorted(before_so.items()):
        if pkg not in after.dbs["omarchy"]:
            continue
        dropped = sorted(so for so in set(old_sos) - surviving if not has_prefix(so))
        if not dropped:
            continue
        apkg = after.dbs["omarchy"][pkg]
        syms = {pkg} | {split_dep(pr)[0] for pr in apkg["provides"]}
        untouched = [f"{dr}/{dn}" for dn, (dr, dpkg) in sorted(after.effective.items()) if dn != pkg and dn not in changed and not dn.endswith("-debug") and any(split_dep(d)[0] in syms for d in dpkg["depends"])]
        if untouched:
            sample = ", ".join(untouched[:5]) + (f" (+{len(untouched) - 5} more)" if len(untouched) > 5 else "")
            item = {"gate": "soname-drop", "kind": "dropped_soname", "package": f"omarchy/{pkg}", "version": apkg["version"], "key": f"soname-drop:{pkg}:{','.join(dropped)}", "detail": f"omarchy/{pkg} {apkg['version']} dropped {', '.join(dropped)} without rebuilding dependent(s): {sample}"}
            if pending_rebuild_pkgs and rebuild_on is not None and all(
                u.startswith("omarchy/")
                and (cn := u[8:]) in pending_rebuild_pkgs
                and cn in after.dbs["omarchy"]
                and bool({pkg, apkg["base"]} & set(rebuild_on.get(after.dbs["omarchy"][cn]["base"], ())))
                for u in untouched
            ):
                deferred.append(item)
            else:
                findings.append(item)
    return findings, deferred


# --- Gate 4: Cross-repo *.files collisions & public SONAMEs -----------------

def _iter_files_archive(path: Path):
    cur_dir, cur_name = "", ""
    with tarfile.open(path, "r:*") as tf:
        for m in tf:
            if not m.isfile() or "/" not in m.name:
                continue
            dname, leaf = m.name.split("/", 1)
            if leaf == "desc" and (f := tf.extractfile(m)) is not None:
                raw = f.read()
                if (idx := raw.find(b"%NAME%\n")) != -1:
                    nl = raw.find(b"\n", idx + 7)
                    cur_name, cur_dir = raw[idx + 7 : nl if nl != -1 else len(raw)].decode("utf-8", "replace"), dname
            elif leaf == "files" and (f := tf.extractfile(m)) is not None:
                pkg = cur_name if (cur_name and dname == cur_dir) else dname.rsplit("-", 2)[0]
                if not pkg.endswith("-debug"):
                    yield pkg, f.read()


def _scan_files_dir(world: WorldView, d: Path, migration_packages: dict[str, list[str]]) -> tuple[list[dict[str, Any]], set[str], dict[str, list[str]]]:
    om_paths: dict[bytes, list[str]] = {}
    raw_colls: list[tuple[str, str, str, str]] = []
    seen_om: set[tuple[str, str]] = set()
    profiles: set[str] = set()
    pub_so: dict[str, set[str]] = {}
    for pkg, raw in _iter_files_archive(d / f"{world.repos[0]}.files"):
        for ln in raw.splitlines():
            if not ln or ln[-1] == 47 or ln[0] == 37:
                continue
            if ln.endswith(b"/PROFILE.json"):
                profiles.add(pkg)
            if b".so." in ln and any(ln.startswith(p) and b"/" not in ln[len(p):] for p in _LIB_PREFIXES):
                pub_so.setdefault(pkg, set()).add(ln.decode("utf-8", "replace"))
            owners = om_paths.get(ln)
            if owners is None:
                om_paths[ln] = [pkg]
            else:
                for other in owners:
                    if other != pkg:
                        pair = (other, pkg) if other < pkg else (pkg, other)
                        if pair not in seen_om:
                            seen_om.add(pair)
                            raw_colls.append((pair[0], "omarchy", pair[1], ln.decode("utf-8", "replace")))
                if pkg not in owners:
                    owners.append(pkg)
    om_keys = set(om_paths)
    for r in world.repos[1:]:
        seen_r: set[tuple[str, str]] = set()
        for pkg, raw in _iter_files_archive(d / f"{r}.files"):
            for ln in om_keys.intersection(raw.splitlines()):
                for om_pkg in om_paths[ln]:
                    if om_pkg != pkg and (om_pkg, pkg) not in seen_r:
                        seen_r.add((om_pkg, pkg))
                        raw_colls.append((om_pkg, r, pkg, ln.decode("utf-8", "replace")))

    om = world.dbs["omarchy"]
    findings, seen = [], set()
    # The file list comes from the candidate build. Older releases need only
    # the prerequisites of migrations they actually ship.
    for timestamp, specs in migration_packages.items():
        path = f"usr/share/omarchy/migrations/{timestamp}.sh".encode()
        if "omarchy" not in om_paths.get(path, ()):
            continue
        for spec in specs:
            name, op, want = split_dep(spec)
            have = world.version(name)
            if have is None or not satisfies(have, op, want):
                findings.append({
                    "gate": "migration-package", "kind": "migration-package",
                    "package": "omarchy", "version": world.version("omarchy"),
                    "key": f"migration-package:{timestamp}:{spec}",
                    "detail": f"Omarchy migration {timestamp} needs {spec}; destination has {have or 'no such package'}",
                })
    for om_name, other_repo, other_name, fpath in raw_colls:
        if om_name not in om or other_name not in world.effective or world.effective[other_name][0] != other_repo:
            continue
        pair = (om_name, other_name) if om_name < other_name else (other_name, om_name)
        if pair in seen or packages_conflict(om[om_name], world.effective[other_name][1]):
            continue
        seen.add(pair)
        findings.append({"gate": "file-collision", "kind": "file-collision", "package": om_name, "version": om[om_name]["version"], "key": f"file-collision:{pair[0]}:{pair[1]}", "detail": f"omarchy/{om_name} and {other_repo}/{other_name} both own '/{fpath}' without CONFLICTS"})
    return findings, profiles, {k: sorted(v) for k, v in pub_so.items()}


# --- Orchestration & CLI ----------------------------------------------------

def fetch_live_channel(channel: str, arch: str, dest: Path, *, with_files: bool, include_omarchy: bool = True) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    exts = ("db", "files") if with_files else ("db",)
    bust = int(time.time())
    repos = REPO_ORDER[arch] if include_omarchy else REPO_ORDER[arch][1:]
    tasks = [
        (f"{OMARCHY_CHANNEL_URL.format(channel=channel, arch=arch, ext=ext)}?t={bust}" if r == "omarchy" else CHANNEL_ARCH_MIRRORS[(arch, channel)].format(repo=r, ext=ext), dest / f"{r}.{ext}")
        for r in repos for ext in exts
    ]
    def dl(item: tuple[str, Path]) -> None:
        url, out = item
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "omarchy-world-sim/1.0", "Cache-Control": "no-cache"}), timeout=45) as resp:
            tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
            tmp.write_bytes(resp.read())
            os.replace(tmp, out)
    with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
        list(ex.map(dl, tasks))


def _link_omarchy_overlay(arch_dir: Path, omarchy_dir: Path, dest: Path, repos: tuple[str, ...], *, with_files: bool) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    exts = ("db", "files") if with_files else ("db",)
    for r in repos[1:]:
        for ext in exts:
            os.symlink((arch_dir / f"{r}.{ext}").resolve(), dest / f"{r}.{ext}")
    for ext in exts:
        for cand in (omarchy_dir / f"omarchy.{ext}.tar.zst", omarchy_dir / f"omarchy.{ext}"):
            if cand.is_file():
                os.symlink(cand.resolve(), dest / f"omarchy.{ext}")
                break
        else:
            raise SimError(f"missing omarchy.{ext}[.tar.zst] in {omarchy_dir}")


def _read_pkginfo_meta(pkg_path: Path) -> tuple[str, str, str]:
    try:
        with tarfile.open(pkg_path, "r|*") as tf:
            for m in tf:
                if not m.isfile() or m.name != ".PKGINFO":
                    continue
                fobj = tf.extractfile(m)
                if fobj is None:
                    break
                name = base = ver = ""
                for ln in fobj.read().decode("utf-8", "replace").splitlines():
                    if ln.startswith("pkgname = "):
                        name = ln[10:]
                    elif ln.startswith("pkgbase = "):
                        base = ln[10:]
                    elif ln.startswith("pkgver = "):
                        ver = ln[9:]
                if not name or not ver:
                    raise SimError(f"missing pkgname/pkgver in {pkg_path}")
                return name, base or name, ver
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise SimError(f"unreadable .PKGINFO in {pkg_path}: {exc}") from exc
    raise SimError(f"missing .PKGINFO in {pkg_path}")


def _served_db_meta(db_path: Path) -> dict[str, tuple[str, str]]:
    served: dict[str, tuple[str, str]] = {}
    with tarfile.open(db_path, "r:*") as tf:
        for m in tf:
            if not m.isfile() or not m.name.endswith("/desc"):
                continue
            fobj = tf.extractfile(m)
            if fobj is None:
                continue
            name = base = ver = ""
            key = ""
            for ln in fobj.read().decode("utf-8", "replace").splitlines():
                if ln in ("%NAME%", "%BASE%", "%VERSION%"):
                    key = ln
                elif not ln:
                    key = ""
                elif key == "%NAME%":
                    name = ln
                elif key == "%BASE%":
                    base = ln
                elif key == "%VERSION%":
                    ver = ln
            if name and ver:
                served[name] = (base or name, ver)
    return served


def _stage_added_packages(before_dir: Path, after_dir: Path, pkg_stage: Path, pkg_paths: list[Path], repos: tuple[str, ...], *, with_files: bool) -> None:
    after_dir.mkdir(parents=True, exist_ok=True)
    pkg_stage.mkdir(parents=True, exist_ok=True)
    exts = ("db", "files") if with_files else ("db",)
    for r in repos[1:]:
        for ext in exts:
            os.symlink((before_dir / f"{r}.{ext}").resolve(), after_dir / f"{r}.{ext}")
    shutil.copyfile(before_dir / "omarchy.db", after_dir / "omarchy.db.tar.zst")
    if with_files:
        shutil.copyfile(before_dir / "omarchy.files", after_dir / "omarchy.files.tar.zst")

    staged: list[str] = []
    added_names: set[str] = set()
    added_base_ver: dict[str, str] = {}
    for p in pkg_paths:
        rp = p.resolve()
        if not rp.is_file():
            raise SimError(f"--add-pkg file not found: {p}")
        nm, bs, vr = _read_pkginfo_meta(rp)
        added_names.add(nm)
        if nm != f"{bs}-debug" and (bs not in added_base_ver or vercmp(vr, added_base_ver[bs]) > 0):
            added_base_ver[bs] = vr
        dst = pkg_stage / rp.name
        if not dst.exists():
            os.symlink(rp, dst)
        staged.append(str(dst))

    served_before = _served_db_meta(before_dir / "omarchy.db")
    stale_debug = sorted(
        f"{b}-debug"
        for b, new_ver in added_base_ver.items()
        if f"{b}-debug" not in added_names
        and f"{b}-debug" in served_before
        and served_before[f"{b}-debug"][0] == b
        and vercmp(new_ver, served_before[f"{b}-debug"][1]) > 0
    )
    proc = subprocess.run(["repo-add", "--quiet", str(after_dir / "omarchy.db.tar.zst"), *staged], capture_output=True, text=True)
    if proc.returncode != 0:
        raise SimError(f"repo-add failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
    if stale_debug:
        proc2 = subprocess.run(["repo-remove", "--quiet", str(after_dir / "omarchy.db.tar.zst"), *stale_debug], capture_output=True, text=True)
        if proc2.returncode != 0:
            raise SimError(f"repo-remove stale debug failed (rc={proc2.returncode}): {(proc2.stderr or proc2.stdout).strip()}")
    for ext in exts:
        link = after_dir / f"omarchy.{ext}"
        if not link.exists():
            os.symlink(f"omarchy.{ext}.tar.zst", link)


def _check_partial_files(d: Path, repos: tuple[str, ...]) -> bool:
    present = [r for r in repos if (d / f"{r}.files").is_file()]
    if present and len(present) != len(repos):
        raise SimError(f"partial *.files set in {d}: missing {', '.join(f'{r}.files' for r in repos if r not in present)}")
    return len(present) == len(repos)


def run_simulation(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    if args.allow_pending_rebuilds and args.audit:
        raise SimError("--allow-pending-rebuilds cannot be combined with --audit")
    if (args.add_pkg or args.before_omarchy or args.after_omarchy) and not args.channel:
        raise SimError("--add-pkg, --before-omarchy, and --after-omarchy require --channel")
    if args.add_pkg and (args.before_omarchy or args.after_omarchy or args.before_dir or args.pkg_dir):
        raise SimError("--add-pkg cannot be combined with --before-omarchy, --after-omarchy, --before-dir, or --pkg-dir")
    if args.before_omarchy and not args.after_omarchy:
        raise SimError("--before-omarchy requires --after-omarchy")
    if args.after_omarchy and args.before_dir:
        raise SimError("--after-omarchy cannot be combined with --before-dir")

    alpm = _require_libalpm()
    rebuild_on, lockstep_groups, rebuild_in_pr, migration_packages = load_pkgbuild_metadata(Path(args.pkgbuilds_dir) if args.pkgbuilds_dir else (ROOT / "pkgbuilds"), explicit=bool(args.pkgbuilds_dir))
    repos = REPO_ORDER[args.arch]
    tmp_live: tempfile.TemporaryDirectory | None = None
    try:
        pkg_dir = Path(args.pkg_dir) if args.pkg_dir else None
        pkg_base_urls = list(args.pkg_base_url or [])
        before_dir = Path(args.before_dir) if args.before_dir else None
        if args.channel:
            tmp_live = tempfile.TemporaryDirectory(prefix="world-sim-live-")
            live_root = Path(tmp_live.name)
            if not pkg_base_urls:
                pkg_base_urls = [f"https://pkgs.omarchy.org/{args.channel}/{args.arch}"]
            if args.after_omarchy:
                arch_dir = live_root / "arch"
                fetch_live_channel(args.channel, args.arch, arch_dir, with_files=not args.skip_files, include_omarchy=False)
                after_dir = live_root / "after"
                _link_omarchy_overlay(arch_dir, Path(args.after_omarchy), after_dir, repos, with_files=not args.skip_files)
                if args.before_omarchy:
                    before_dir = live_root / "before"
                    _link_omarchy_overlay(arch_dir, Path(args.before_omarchy), before_dir, repos, with_files=not args.skip_files)
            elif args.add_pkg:
                before_dir = live_root / "before"
                after_dir = live_root / "after"
                pkg_stage = live_root / "pkgs"
                fetch_live_channel(args.channel, args.arch, before_dir, with_files=not args.skip_files, include_omarchy=True)
                _stage_added_packages(before_dir, after_dir, pkg_stage, [Path(x) for x in args.add_pkg], repos, with_files=not args.skip_files)
                if pkg_dir is None:
                    pkg_dir = pkg_stage
            else:
                after_dir = live_root
                fetch_live_channel(args.channel, args.arch, after_dir, with_files=not args.skip_files, include_omarchy=True)
        else:
            after_dir = Path(args.after_dir)

        has_files = False if args.skip_files else _check_partial_files(after_dir, repos)
        has_before_files = bool(not args.skip_files and before_dir is not None and not args.audit and _check_partial_files(before_dir, repos))

        with tempfile.TemporaryDirectory(prefix="world-sim-") as scratch_s:
            scratch = Path(scratch_s)
            after, after_h = open_world(args.arch, after_dir, scratch / "after")
            before, before_h = None, after_h
            try:
                if before_dir is not None:
                    before, before_h = (after, after_h) if before_dir.resolve() == after_dir.resolve() else open_world(args.arch, before_dir, scratch / "before")
                all_findings, base_install_keys, alpm_stats = gate_alpm(after, after_h, after_dir, before, before_h, audit=args.audit)
            finally:
                if before_h != after_h:
                    alpm.alpm_release(before_h)
                alpm.alpm_release(after_h)

            all_findings.extend(gate_lockstep(after, lockstep_groups))
            all_findings.extend(gate_split_pkg(after))
            if before is not None:
                all_findings.extend(gate_forward_only(before, after))

            profile_pkgs: set[str] = set()
            before_profile_pkgs: set[str] = set()
            after_so, before_so, before_file_findings = {}, {}, []
            if has_files:
                file_findings, profile_pkgs, after_so = _scan_files_dir(after, after_dir, migration_packages)
                all_findings.extend(file_findings)
                if has_before_files and before is not None and before_dir is not None:
                    before_file_findings, before_profile_pkgs, before_so = _scan_files_dir(before, before_dir, migration_packages)

            abi_cache: dict[tuple[str, bool], tuple[Any, Any, str]] = {}
            abi_f, abi_checked = gate_rebuild_abi(after, rebuild_on, profile_pkgs, pkg_dir=pkg_dir, pkg_base_urls=pkg_base_urls, skip_rebuild_abi=args.skip_rebuild_abi, abi_cache=abi_cache)
            all_findings.extend(abi_f)

            failures, preexisting, pending_rebuilds = [], [], []
            if before is not None and not args.audit:
                changed = {n for n, (r, p) in after.effective.items() if n not in before.effective or before.effective[n][0] != r or before.effective[n][1]["version"] != p["version"]} | (set(before.effective) - set(after.effective))
                changed_bases = {w.effective[n][1]["base"] for w in (after, before) for n in changed if n in w.effective}
                downgraded = {
                    n for n in changed
                    if n in after.effective and n in before.effective
                    and vercmp(after.effective[n][1]["version"], before.effective[n][1]["version"]) < 0
                }
                downgraded_keys = downgraded | {after.effective[n][1]["base"] for n in downgraded}
                after_present = (set(after.effective) | {p["base"] for _, p in after.effective.values()}) - downgraded_keys
                surviving_changed = (changed | changed_bases) & after_present
                changed_lockstep = {g for g, bs in lockstep_groups.items() if set(bs) & changed_bases}
                changed_rebuild = {n for n, p in after.dbs["omarchy"].items() if p["base"] in rebuild_on and (set(rebuild_on[p["base"]]) & (changed | changed_bases))}
                pending_rebuild_pkgs = {
                    n for n in changed_rebuild
                    if n not in changed
                    and after.dbs["omarchy"][n]["base"] not in rebuild_in_pr
                    and (set(rebuild_on[after.dbs["omarchy"][n]["base"]]) & surviving_changed)
                } if args.allow_pending_rebuilds else set()
                if has_files:
                    so_f, so_def = gate_dropped_sonames(after, changed, before_so, after_so, pending_rebuild_pkgs=pending_rebuild_pkgs, rebuild_on=rebuild_on)
                    all_findings.extend(so_f)
                    pending_rebuilds.extend(so_def)
                b_abi, _ = gate_rebuild_abi(before, rebuild_on, before_profile_pkgs, pkg_dir=pkg_dir, pkg_base_urls=pkg_base_urls, skip_rebuild_abi=args.skip_rebuild_abi, abi_cache=abi_cache)
                base_keys = base_install_keys | {f["key"] for f in gate_lockstep(before, lockstep_groups) + gate_split_pkg(before) + b_abi + before_file_findings}
                trig_syms_map: dict[str, set[str]] = {}
                if args.allow_pending_rebuilds and pending_rebuild_pkgs:
                    all_trigs = {t for n in pending_rebuild_pkgs for t in rebuild_on[after.dbs["omarchy"][n]["base"]] if t in after_present}
                    for n, (_, p) in after.effective.items():
                        for key in (n, p["base"]):
                            if key in all_trigs:
                                s = trig_syms_map.setdefault(key, {key})
                                s.add(n)
                                s.update(split_dep(pr)[0] for pr in p["provides"])
                def _declared_trigger_syms_for(om_pkg: str) -> set[str]:
                    trigs = set(rebuild_on[after.dbs["omarchy"][om_pkg]["base"]]) & after_present
                    syms = set(trigs)
                    for t in trigs:
                        syms.update(trig_syms_map.get(t, ()))
                    return syms
                def _is_trigger_caused(f: dict[str, Any]) -> bool:
                    if not args.allow_pending_rebuilds:
                        return False
                    pkg = f["package"]
                    om_pkg = pkg[8:] if pkg.startswith("omarchy/") else (pkg if "/" not in pkg else "")
                    if om_pkg not in pending_rebuild_pkgs:
                        return False
                    syms = _declared_trigger_syms_for(om_pkg)
                    if f["gate"] == "rebuild-abi":
                        if f["kind"] not in ("buildinfo-mismatch", "profile-pin-mismatch"):
                            return False
                        parts = f["key"].split(":")
                        dep_name = parts[3] if f["kind"] == "profile-pin-mismatch" and len(parts) > 3 else (parts[2] if len(parts) > 2 else "")
                        return dep_name in syms
                    if f["gate"] in ("alpm-install", "alpm-upgrade"):
                        detail = f["detail"]
                        if "could not satisfy dependencies" not in detail or ": " not in detail:
                            return False
                        clauses = [c.strip() for c in detail.split(": ", 1)[1].split(";") if c.strip()]
                        return bool(clauses) and all(
                            any(f"'{s}'" in cl or f"'{s}=" in cl or f"'{s}>" in cl or f"'{s}<" in cl for s in syms)
                            for cl in clauses
                        )
                    return False
                for f in all_findings:
                    pkg_short = f["package"].split("/", 1)[-1]
                    if _is_trigger_caused(f):
                        pending_rebuilds.append(f)
                        continue
                    touched = (
                        f["gate"] in ("alpm-upgrade", "version-downgrade", "soname-drop")
                        or pkg_short in changed
                        or (f["gate"] == "lockstep" and f["package"].split(":", 1)[-1] in changed_lockstep)
                        or (f["gate"] == "split-pkg" and f["package"].split(":", 1)[-1] in changed_bases)
                        or (f["gate"] == "rebuild-abi" and pkg_short in changed_rebuild)
                    )
                    (failures if touched or f["key"] not in base_keys else preexisting).append(f)
            else:
                failures = all_findings

        total_s = round(time.monotonic() - t0, 3)
        report = {
            "ok": len(failures) == 0, "arch": args.arch, "channel": args.channel or "custom",
            "mode": "audit" if (args.audit or not before_dir) else "differential",
            "universe": {"total_packages": len(after.effective), "omarchy_packages": len(after.dbs["omarchy"]), "shadowed_packages": len(after.shadowed), "rebuild_abi_checked": abi_checked, **alpm_stats},
            "timings": {"total_s": total_s}, "failures": failures, "preexisting": preexisting, "pending_rebuilds": pending_rebuilds,
        }
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            u = report["universe"]
            print(f"[{'PASS' if report['ok'] else 'FAIL'}] world-sim ({report['channel']}/{args.arch}, {report['mode']}) in {total_s:.2f}s — {u['total_packages']} pkgs ({u['omarchy_packages']} omarchy, {u['shadowed_packages']} shadowed, {u['installs_simulated']} installs, {u['upgrades_simulated']} -Syu, {u['rebuild_abi_checked']} .BUILDINFO)")
            for f in failures:
                print(f"  FAIL [{f['gate']}] {f['detail']}")
            if pending_rebuilds:
                print(f"  ({len(pending_rebuilds)} downstream rebuild_on finding(s) deferred for sync-rebuilds on edge)")
            if preexisting:
                print(f"  ({len(preexisting)} pre-existing untouched baseline finding(s) ignored in differential mode)")
        return 0 if report["ok"] else 1
    finally:
        if tmp_live is not None:
            tmp_live.cleanup()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Simulate the full Omarchy + Arch package world before publishing.")
    p.add_argument("--arch", choices=("x86_64", "aarch64"), required=True)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--after-dir")
    src.add_argument("--channel", choices=("edge", "rc", "stable"))
    p.add_argument("--before-dir")
    p.add_argument("--before-omarchy")
    p.add_argument("--after-omarchy")
    p.add_argument("--add-pkg", action="append", default=[])
    p.add_argument("--pkgbuilds-dir")
    p.add_argument("--pkg-dir")
    p.add_argument("--pkg-base-url", action="append", default=[])
    p.add_argument("--skip-files", action="store_true")
    p.add_argument("--skip-rebuild-abi", action="store_true")
    p.add_argument("--allow-pending-rebuilds", action="store_true")
    p.add_argument("--audit", action="store_true")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    try:
        return run_simulation(args)
    except SimError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR: unexpected simulation failure: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
