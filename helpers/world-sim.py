#!/usr/bin/env python3
"""Simulate the full Omarchy + Arch package world before publishing or promoting.

Orchestrates 5 gates over [omarchy] + [core] + [extra] + [multilib|alarm] in
stdlib Python 3 using ctypes bindings to libalpm for DB loading and real pacman
-S / -Syu transactions, plus stdlib tarfile for *.files collision scans:
  A. dep-closure    Forward + shadowed-reverse dependency closure
  B. alpm-install / Real libalpm C transactions (no-op -Syu skipped)
     alpm-upgrade
  C. rebuild-abi    .BUILDINFO + PROFILE.json exact ABI check on rebuild_on pkgs
  D. lockstep       Lockstep groups, split-pkg version coherence, forward-only vercmp
  E. file-collision Cross-repo *.files collisions, dropped SONAMEs, ELF/Python ABI
"""

from __future__ import annotations

import argparse
import ctypes
import gzip
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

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

CANONICAL_PROFILES = {
    "x86_64": {
        "dual-kernel-nvidia": ["core/linux", "omarchy/linux-omarchy", "extra/nvidia-open", "omarchy/linux-omarchy-nvidia-open", "nvidia-utils", "lib32-nvidia-utils"],
        "dual-kernel-nvidia-lts": ["core/linux-lts", "omarchy/linux-omarchy", "extra/nvidia-open-lts", "omarchy/linux-omarchy-nvidia-open", "nvidia-utils"],
        "nvidia-dkms-dual": ["core/linux", "omarchy/linux-omarchy", "nvidia-open-dkms", "nvidia-utils", "lib32-nvidia-utils"],
        "nvidia-580xx": ["omarchy/linux-omarchy", "omarchy/linux-omarchy-nvidia-580xx", "nvidia-580xx-utils", "lib32-nvidia-580xx-utils"],
        "cua-desktop": ["hyprland", "aquamarine", "cua-hyprland-plugin"],
    },
    "aarch64": {
        "arm-kernel-boot": ["omarchy/linux-omarchy", "omarchy/linux-omarchy-dtbs", "omarchy/linux-omarchy-efi-signed"],
        "arm-hyprland": ["hyprland", "aquamarine"],
    },
}

OPS = (">=", "<=", "=", ">", "<")
NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]")
VERNEED_RE = re.compile(r"Name:\s+([A-Za-z0-9_.+-]+)\s+Flags:")
PY_PATH_RE = re.compile(r"^usr/lib/python(\d+\.\d+)/")
GLIBC_VER_RE = re.compile(r"^GLIBC_(\d+\.\d+(?:\.\d+)?)$")
OPENSSL_VER_RE = re.compile(r"^OPENSSL_(\d+\.\d+\.\d+)$")
QT_PRIV_RE = re.compile(r"^Qt_(\d+\.\d+)_PRIVATE_API$")


class SimError(Exception):
    pass


# --- Native libalpm ctypes bindings (zero C compiler needed) ----------------

ALPM_SIG_USE_DEFAULT = 1 << 30
ALPM_TRANS_FLAG_NOLOCK = 1 << 17
ALPM_Q_INSTALL_IGNOREPKG = 1
ALPM_Q_REPLACE_PKG = 2
ALPM_Q_CONFLICT_PKG = 4
ALPM_Q_REMOVE_PKGS = 16
ALPM_Q_SELECT_PROVIDER = 32
ALPM_ERR_PKG_INVALID_ARCH = 42
ALPM_ERR_UNSATISFIED_DEPS = 45
ALPM_ERR_CONFLICTING_DEPS = 46


class _AlpmList(ctypes.Structure):
    pass


_AlpmList._fields_ = [
    ("data", ctypes.c_void_p),
    ("prev", ctypes.POINTER(_AlpmList)),
    ("next", ctypes.POINTER(_AlpmList)),
]


class _AlpmQuestionAny(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("answer", ctypes.c_int)]


class _AlpmDepMissing(ctypes.Structure):
    _fields_ = [
        ("target", ctypes.c_char_p),
        ("depend", ctypes.c_void_p),
        ("causingpkg", ctypes.c_char_p),
    ]


class _AlpmDepend(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char_p)]


class _AlpmConflict(ctypes.Structure):
    _fields_ = [
        ("package1", ctypes.c_void_p),
        ("package2", ctypes.c_void_p),
        ("reason", ctypes.POINTER(_AlpmDepend)),
    ]


_QUESTION_CB_TYPE = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.POINTER(_AlpmQuestionAny))


def _alpm_question_cb(_ctx: int, q_ptr: Any) -> None:
    q = q_ptr.contents
    t = q.type
    if t in (ALPM_Q_REPLACE_PKG, ALPM_Q_INSTALL_IGNOREPKG):
        q.answer = 1
    elif t in (ALPM_Q_CONFLICT_PKG, ALPM_Q_REMOVE_PKGS, ALPM_Q_SELECT_PROVIDER):
        q.answer = 0


_QUESTION_CB = _QUESTION_CB_TYPE(_alpm_question_cb)

_LIBC = ctypes.CDLL(None)
_LIBC.free.argtypes = [ctypes.c_void_p]
_LIBC.free.restype = None

_LIBALPM = None
for _lib in ("libalpm.so.16", "libalpm.so.15", "libalpm.so"):
    try:
        _alpm = ctypes.CDLL(_lib)
        _alpm.alpm_pkg_vercmp.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        _alpm.alpm_pkg_vercmp.restype = ctypes.c_int
        _alpm.alpm_initialize.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_int)]
        _alpm.alpm_initialize.restype = ctypes.c_void_p
        _alpm.alpm_release.argtypes = [ctypes.c_void_p]
        _alpm.alpm_release.restype = ctypes.c_int
        _alpm.alpm_errno.argtypes = [ctypes.c_void_p]
        _alpm.alpm_errno.restype = ctypes.c_int
        _alpm.alpm_strerror.argtypes = [ctypes.c_int]
        _alpm.alpm_strerror.restype = ctypes.c_char_p
        _alpm.alpm_option_add_architecture.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        _alpm.alpm_option_add_architecture.restype = ctypes.c_int
        _alpm.alpm_option_set_questioncb.argtypes = [ctypes.c_void_p, _QUESTION_CB_TYPE, ctypes.c_void_p]
        _alpm.alpm_option_set_questioncb.restype = ctypes.c_int
        _alpm.alpm_register_syncdb.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        _alpm.alpm_register_syncdb.restype = ctypes.c_void_p
        _alpm.alpm_get_syncdbs.argtypes = [ctypes.c_void_p]
        _alpm.alpm_get_syncdbs.restype = ctypes.POINTER(_AlpmList)
        _alpm.alpm_db_get_name.argtypes = [ctypes.c_void_p]
        _alpm.alpm_db_get_name.restype = ctypes.c_char_p
        _alpm.alpm_db_get_pkgcache.argtypes = [ctypes.c_void_p]
        _alpm.alpm_db_get_pkgcache.restype = ctypes.POINTER(_AlpmList)
        _alpm.alpm_db_get_pkg.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        _alpm.alpm_db_get_pkg.restype = ctypes.c_void_p
        for _fn in (
            "alpm_pkg_get_name", "alpm_pkg_get_base", "alpm_pkg_get_version",
            "alpm_pkg_get_arch", "alpm_pkg_get_filename", "alpm_pkg_get_sha256sum",
        ):
            f = getattr(_alpm, _fn)
            f.argtypes = [ctypes.c_void_p]
            f.restype = ctypes.c_char_p
        for _fn in (
            "alpm_pkg_get_depends", "alpm_pkg_get_provides",
            "alpm_pkg_get_conflicts", "alpm_pkg_get_replaces",
        ):
            f = getattr(_alpm, _fn)
            f.argtypes = [ctypes.c_void_p]
            f.restype = ctypes.POINTER(_AlpmList)
        _alpm.alpm_dep_compute_string.argtypes = [ctypes.c_void_p]
        _alpm.alpm_dep_compute_string.restype = ctypes.c_void_p
        _alpm.alpm_trans_init.argtypes = [ctypes.c_void_p, ctypes.c_int]
        _alpm.alpm_trans_init.restype = ctypes.c_int
        _alpm.alpm_trans_release.argtypes = [ctypes.c_void_p]
        _alpm.alpm_trans_release.restype = ctypes.c_int
        _alpm.alpm_add_pkg.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        _alpm.alpm_add_pkg.restype = ctypes.c_int
        _alpm.alpm_sync_sysupgrade.argtypes = [ctypes.c_void_p, ctypes.c_int]
        _alpm.alpm_sync_sysupgrade.restype = ctypes.c_int
        _alpm.alpm_trans_prepare.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(_AlpmList))]
        _alpm.alpm_trans_prepare.restype = ctypes.c_int
        _alpm.alpm_trans_get_add.argtypes = [ctypes.c_void_p]
        _alpm.alpm_trans_get_add.restype = ctypes.POINTER(_AlpmList)
        _alpm.alpm_list_free.argtypes = [ctypes.POINTER(_AlpmList)]
        _alpm.alpm_list_free.restype = None
        _alpm.alpm_depmissing_free.argtypes = [ctypes.c_void_p]
        _alpm.alpm_depmissing_free.restype = None
        _alpm.alpm_conflict_free.argtypes = [ctypes.c_void_p]
        _alpm.alpm_conflict_free.restype = None
        _LIBALPM = _alpm
        break
    except OSError:
        continue


def _require_libalpm() -> ctypes.CDLL:
    if _LIBALPM is None:
        raise SimError("libalpm shared library not found (must run on Arch Linux with pacman/libalpm)")
    return _LIBALPM


def _alpm_iter(lst: Any):
    cur = lst
    while cur:
        yield cur.contents.data
        cur = cur.contents.next


def _alpm_deplist(alpm: ctypes.CDLL, lst: Any) -> list[str]:
    out: list[str] = []
    for dep in _alpm_iter(lst):
        ptr = alpm.alpm_dep_compute_string(dep)
        if ptr:
            out.append(ctypes.string_at(ptr).decode("utf-8", "replace"))
            _LIBC.free(ptr)
    return out


def _alpm_str(raw: bytes | None, default: str = "") -> str:
    return raw.decode("utf-8", "replace") if raw else default


def _prep_sync_dir(dbdir: Path, src_dir: Path, repos: tuple[str, ...]) -> None:
    sync_dir = dbdir / "sync"
    local_dir = dbdir / "local"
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
        pkg = alpm.alpm_db_get_pkg(db, nb)
        if pkg:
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
            if m.causingpkg:
                parts.append(f"installing {_alpm_str(m.causingpkg)} breaks dependency '{ds}' required by {tgt}")
            else:
                parts.append(f"{tgt} requires '{ds}' (unsatisfied)")
            alpm.alpm_depmissing_free(ptr)
        alpm.alpm_list_free(data)
    elif err == ALPM_ERR_CONFLICTING_DEPS and data:
        for ptr in _alpm_iter(data):
            c = ctypes.cast(ptr, ctypes.POINTER(_AlpmConflict)).contents
            p1 = _alpm_str(alpm.alpm_pkg_get_name(c.package1))
            p2 = _alpm_str(alpm.alpm_pkg_get_name(c.package2))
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


def _write_local_pkg(alpm: ctypes.CDLL, local_dir: Path, pkg: int) -> None:
    name = _alpm_str(alpm.alpm_pkg_get_name(pkg))
    ver = _alpm_str(alpm.alpm_pkg_get_version(pkg))
    base = _alpm_str(alpm.alpm_pkg_get_base(pkg), name)
    arch = _alpm_str(alpm.alpm_pkg_get_arch(pkg), "any")
    pdir = local_dir / f"{name}-{ver}"
    pdir.mkdir(exist_ok=True)
    lines = [f"%NAME%\n{name}\n", f"%VERSION%\n{ver}\n", f"%BASE%\n{base}\n", f"%ARCH%\n{arch}\n"]
    for hdr, getter in (
        ("DEPENDS", alpm.alpm_pkg_get_depends),
        ("PROVIDES", alpm.alpm_pkg_get_provides),
        ("CONFLICTS", alpm.alpm_pkg_get_conflicts),
        ("REPLACES", alpm.alpm_pkg_get_replaces),
    ):
        items = _alpm_deplist(alpm, getter(pkg))
        if items:
            lines.append(f"%{hdr}%\n" + "\n".join(items) + "\n")
    (pdir / "desc").write_text("\n".join(lines) + "\n")
    (pdir / "files").write_text("%FILES%\n\n")


def _closure_needs_sysupgrade(alpm: ctypes.CDLL, closure: Any, after_h: int, replaces_targets: set[bytes]) -> bool:
    after_dbs = list(_alpm_iter(alpm.alpm_get_syncdbs(after_h)))
    for lpkg in _alpm_iter(closure):
        name_b = alpm.alpm_pkg_get_name(lpkg)
        if name_b in replaces_targets:
            return True
        lver_b = alpm.alpm_pkg_get_version(lpkg)
        for db in after_dbs:
            spkg = alpm.alpm_db_get_pkg(db, name_b)
            if spkg:
                if alpm.alpm_pkg_vercmp(alpm.alpm_pkg_get_version(spkg), lver_b) > 0:
                    return True
                break
    return False


def _run_forked(items: list[Any], max_workers: int, fn: Any) -> list[tuple[str, str, str, str]]:
    """Run libalpm jobs across forked CoW workers (keeps parent sync DBs shared)."""
    if not items:
        return []
    ncpu = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 4)
    nw = min(max_workers, ncpu, len(items))
    if len(items) < 8 or nw <= 1:
        return fn(0, 1)
    pipes: list[tuple[int, int]] = []
    pids: list[int] = []
    sys.stdout.flush()
    sys.stderr.flush()
    for w in range(nw):
        rfd, wfd = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(rfd)
            for pr, _ in pipes:
                os.close(pr)
            code = 0
            try:
                res = fn(w, nw)
                payload = json.dumps(res).encode()
                with os.fdopen(wfd, "wb") as wf:
                    wf.write(payload)
            except BaseException:
                traceback.print_exc()
                code = 1
            finally:
                os._exit(code)
        os.close(wfd)
        pipes.append((rfd, wfd))
        pids.append(pid)
    out: list[tuple[str, str, str, str]] = []
    first_err: str | None = None
    for (rfd, _), pid in zip(pipes, pids):
        with os.fdopen(rfd, "rb") as rf:
            raw = rf.read()
        _, st = os.waitpid(pid, 0)
        if st != 0:
            if first_err is None:
                first_err = f"libalpm worker exited with status {st}"
            continue
        if not raw:
            if first_err is None:
                first_err = "libalpm worker produced empty output"
            continue
        out.extend(tuple(x) for x in json.loads(raw))
    if first_err is not None:
        raise SimError(first_err)
    return out


def run_alpm_jobs(
    arch: str, repos: tuple[str, ...], after_dir: Path, before_dir: Path | None,
    scratch: Path, install_jobs: list[tuple[str, list[str]]], upgrade_jobs: list[tuple[str, list[str]]],
    replaces_targets: set[str],
) -> list[tuple[str, str, str, str]]:
    alpm = _require_libalpm()
    adir = scratch / "after"
    _prep_sync_dir(adir, after_dir, repos)
    after_h = _init_sync(alpm, adir, arch, repos)
    before_h = after_h
    try:
        if before_dir is not None and before_dir.resolve() != after_dir.resolve():
            bdir = scratch / "before"
            _prep_sync_dir(bdir, before_dir, repos)
            before_h = _init_sync(alpm, bdir, arch, repos)

        replaces_b = {r.encode() for r in replaces_targets}
        failures: list[tuple[str, str, str, str]] = []

        def run_installs(w: int, nw: int) -> list[tuple[str, str, str, str]]:
            res: list[tuple[str, str, str, str]] = []
            for idx in range(w, len(install_jobs), nw):
                label, specs = install_jobs[idx]
                if alpm.alpm_trans_init(after_h, ALPM_TRANS_FLAG_NOLOCK) != 0:
                    err_s = _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(after_h)))
                    raise SimError(f"alpm_trans_init failed for install [{label}]: {err_s}")
                miss = False
                add_err: str | None = None
                for sp in specs:
                    pkg = _find_spec(alpm, after_h, sp)
                    if pkg is None:
                        miss = True
                        break
                    if alpm.alpm_add_pkg(after_h, pkg) != 0:
                        add_err = _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(after_h)))
                        break
                data = ctypes.POINTER(_AlpmList)()
                if miss:
                    res.append(("INSTALL", label, "not_found", "package not found"))
                elif add_err is not None:
                    res.append(("INSTALL", label, add_err, add_err))
                elif alpm.alpm_trans_prepare(after_h, ctypes.byref(data)) != 0:
                    reason = _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(after_h)))
                    res.append(("INSTALL", label, reason, _fmt_alpm_err(alpm, after_h, data)))
                alpm.alpm_trans_release(after_h)
            return res

        def run_upgrades(w: int, nw: int) -> list[tuple[str, str, str, str]]:
            res: list[tuple[str, str, str, str]] = []
            w_after: int | None = None
            wdir = scratch / f"uw{w}"
            wlocal = wdir / "local"
            try:
                for idx in range(w, len(upgrade_jobs), nw):
                    label, specs = upgrade_jobs[idx]
                    if alpm.alpm_trans_init(before_h, ALPM_TRANS_FLAG_NOLOCK) != 0:
                        err_s = _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(before_h)))
                        raise SimError(f"alpm_trans_init failed for baseline [{label}]: {err_s}")
                    miss = False
                    for sp in specs:
                        pkg = _find_spec(alpm, before_h, sp)
                        if pkg is None or alpm.alpm_add_pkg(before_h, pkg) != 0:
                            miss = True
                            break
                    if miss:
                        alpm.alpm_trans_release(before_h)
                        continue
                    bdata = ctypes.POINTER(_AlpmList)()
                    if alpm.alpm_trans_prepare(before_h, ctypes.byref(bdata)) != 0:
                        if bdata:
                            _fmt_alpm_err(alpm, before_h, bdata)
                        alpm.alpm_trans_release(before_h)
                        continue
                    closure = alpm.alpm_trans_get_add(before_h)
                    if not _closure_needs_sysupgrade(alpm, closure, after_h, replaces_b):
                        alpm.alpm_trans_release(before_h)
                        continue
                    if w_after is None:
                        _prep_sync_dir(wdir, after_dir, repos)
                        w_after = _init_sync(alpm, wdir, arch, repos)
                    for child in wlocal.iterdir():
                        if child.is_dir():
                            shutil.rmtree(child)
                        else:
                            child.unlink()
                    (wlocal / "ALPM_DB_VERSION").write_text("9\n")
                    for pkg in _alpm_iter(closure):
                        _write_local_pkg(alpm, wlocal, pkg)
                    alpm.alpm_trans_release(before_h)

                    rfd, wfd = os.pipe()
                    gpid = os.fork()
                    if gpid == 0:
                        os.close(rfd)
                        code = 0
                        try:
                            if alpm.alpm_trans_init(w_after, ALPM_TRANS_FLAG_NOLOCK) != 0:
                                err_s = _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(w_after)))
                                raise SimError(f"alpm_trans_init failed for upgrade [{label}]: {err_s}")
                            msg = b"null"
                            adata = ctypes.POINTER(_AlpmList)()
                            if alpm.alpm_sync_sysupgrade(w_after, 0) != 0:
                                err_s = _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(w_after)))
                                msg = json.dumps(("UPGRADE", label, "sysupgrade", err_s)).encode()
                            elif alpm.alpm_trans_prepare(w_after, ctypes.byref(adata)) != 0:
                                reason = _alpm_str(alpm.alpm_strerror(alpm.alpm_errno(w_after)))
                                msg = json.dumps(("UPGRADE", label, reason, _fmt_alpm_err(alpm, w_after, adata))).encode()
                            alpm.alpm_trans_release(w_after)
                            with os.fdopen(wfd, "wb") as wf:
                                wf.write(msg)
                        except BaseException:
                            traceback.print_exc()
                            code = 1
                        finally:
                            os._exit(code)
                    os.close(wfd)
                    with os.fdopen(rfd, "rb") as rf:
                        raw = rf.read()
                    _, gst = os.waitpid(gpid, 0)
                    if gst != 0 or not raw:
                        raise SimError(f"libalpm upgrade worker [{label}] failed with status {gst}")
                    item = json.loads(raw)
                    if item is not None:
                        res.append(tuple(item))
            finally:
                if w_after is not None:
                    alpm.alpm_release(w_after)
            return res

        failures.extend(_run_forked(install_jobs, 16, run_installs))
        failures.extend(_run_forked(upgrade_jobs, 12, run_upgrades))
        return failures
    finally:
        if before_h != after_h:
            alpm.alpm_release(before_h)
        alpm.alpm_release(after_h)


def vercmp(a: str, b: str) -> int:
    if a == b:
        return 0
    if _LIBALPM is not None:
        return int(_LIBALPM.alpm_pkg_vercmp(a.encode(), b.encode()))
    return int(subprocess.run(["vercmp", a, b], capture_output=True, text=True, check=True).stdout.strip())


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
        entries = x["conflicts"] + (x["replaces"] if include_replaces else [])
        for c in entries:
            cn, op, cv = split_dep(c)
            if cn in y_syms and any(satisfies(yv, op, cv) for yv in y_syms[cn]):
                return True
        return False
    return one_way(a, b) or one_way(b, a)


def decompress_bytes(raw: bytes, *, allow_truncated: bool = False) -> bytes:
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        proc = subprocess.run(["zstd", "-dc"], input=raw, capture_output=True)
        if proc.returncode != 0 and not allow_truncated:
            raise SimError(f"zstd decompression failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
        return proc.stdout
    if raw[:4] == b"\xfd7zX":
        proc = subprocess.run(["xz", "-dc"], input=raw, capture_output=True)
        if proc.returncode != 0 and not allow_truncated:
            raise SimError(f"xz decompression failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
        return proc.stdout
    if raw[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(raw)
        except EOFError:
            if allow_truncated:
                return b""
            raise
    return raw


def pick_scratch_base() -> str | None:
    shm = Path("/dev/shm")
    if shm.is_dir() and os.access(shm, os.W_OK):
        try:
            st = os.statvfs(shm)
            if st.f_bavail * st.f_frsize >= 64 * 1024 * 1024:
                return str(shm)
        except OSError:
            pass
    return None


def _same_file(a: Path, b: Path) -> bool:
    try:
        sa, sb = a.stat(), b.stat()
        return (sa.st_ino == sb.st_ino and sa.st_dev == sb.st_dev) or (
            sa.st_size == sb.st_size and sa.st_mtime_ns == sb.st_mtime_ns and a.read_bytes() == b.read_bytes()
        )
    except OSError:
        return False


class WorldView:
    def __init__(self, arch: str, dbs: dict[str, dict[str, dict[str, Any]]]) -> None:
        self.arch = arch
        self.repos = REPO_ORDER[arch]
        self.dbs = dbs
        self.effective: dict[str, tuple[str, dict[str, Any]]] = {}
        self.provides: dict[str, list[tuple[str, str | None]]] = {}
        self.shadowed: set[str] = set()
        self.om_provides: set[str] = set()

        for repo in self.repos:
            for name, pkg in dbs[repo].items():
                if repo == "omarchy":
                    self.om_provides.add(name)
                    for p in pkg["provides"]:
                        self.om_provides.add(split_dep(p)[0])
                if name not in self.effective:
                    self.effective[name] = (repo, pkg)
                elif repo != "omarchy" and name in dbs["omarchy"]:
                    self.shadowed.add(name)

        for name, (_, pkg) in self.effective.items():
            ver = pkg["version"]
            self.provides.setdefault(name, []).append((name, ver))
            for p in pkg["provides"]:
                pn, _, pv = split_dep(p)
                self.provides.setdefault(pn, []).append((name, pv))

    def version(self, name: str) -> str | None:
        item = self.effective.get(name)
        return item[1]["version"] if item else None


def dump_repos(arch: str, repos: tuple[str, ...], src_dir: Path, scratch: Path) -> dict[str, dict[str, dict[str, Any]]]:
    alpm = _require_libalpm()
    dbdir = scratch / "dump"
    _prep_sync_dir(dbdir, src_dir, repos)
    h = _init_sync(alpm, dbdir, arch, repos)
    try:
        dbs: dict[str, dict[str, dict[str, Any]]] = {r: {} for r in repos}
        for repo, db in zip(repos, _alpm_iter(alpm.alpm_get_syncdbs(h))):
            rdict = dbs[repo]
            for pkg in _alpm_iter(alpm.alpm_db_get_pkgcache(db)):
                name = _alpm_str(alpm.alpm_pkg_get_name(pkg))
                rdict[name] = {
                    "name": name,
                    "base": _alpm_str(alpm.alpm_pkg_get_base(pkg), name),
                    "version": _alpm_str(alpm.alpm_pkg_get_version(pkg)),
                    "filename": _alpm_str(alpm.alpm_pkg_get_filename(pkg)),
                    "sha256": _alpm_str(alpm.alpm_pkg_get_sha256sum(pkg)),
                    "depends": _alpm_deplist(alpm, alpm.alpm_pkg_get_depends(pkg)),
                    "provides": _alpm_deplist(alpm, alpm.alpm_pkg_get_provides(pkg)),
                    "conflicts": _alpm_deplist(alpm, alpm.alpm_pkg_get_conflicts(pkg)),
                    "replaces": _alpm_deplist(alpm, alpm.alpm_pkg_get_replaces(pkg)),
                }
        return dbs
    finally:
        alpm.alpm_release(h)


def load_world(arch: str, src_dir: Path, scratch: Path, reuse_from: tuple[Path, WorldView] | None = None) -> WorldView:
    repos = REPO_ORDER[arch]
    dbs: dict[str, dict[str, dict[str, Any]]] = {}
    need: list[str] = []
    for r in repos:
        if reuse_from is not None and _same_file(reuse_from[0] / f"{r}.db", src_dir / f"{r}.db"):
            dbs[r] = reuse_from[1].dbs[r]
        else:
            need.append(r)
    if need:
        dbs.update(dump_repos(arch, tuple(need), src_dir, scratch))
    return WorldView(arch, dbs)


# --- Gate E: stdlib tarfile *.files collision & metadata scanner ------------

def _open_tar_ro(path: Path) -> tarfile.TarFile:
    raw_hdr = b""
    if path.is_file():
        with path.open("rb") as f:
            raw_hdr = f.read(4)
    if raw_hdr == b"\x28\xb5\x2f\xfd" and not hasattr(tarfile.TarFile, "zstopen"):
        return tarfile.open(fileobj=io.BytesIO(decompress_bytes(path.read_bytes())), mode="r:")
    return tarfile.open(path, "r:*")


def _iter_files_archive(path: Path):
    """Yield (pkgname, raw_files_bytes) for each package in a pacman *.files archive."""
    cur_dir = ""
    cur_name = ""
    with _open_tar_ro(path) as tf:
        for m in tf:
            if not m.isfile() or "/" not in m.name:
                continue
            dname, leaf = m.name.split("/", 1)
            if leaf == "desc":
                f = tf.extractfile(m)
                if f is not None:
                    raw = f.read()
                    idx = raw.find(b"%NAME%\n")
                    if idx != -1:
                        nl = raw.find(b"\n", idx + 7)
                        cur_name = raw[idx + 7 : nl if nl != -1 else len(raw)].decode("utf-8", "replace")
                        cur_dir = dname
                continue
            if leaf != "files":
                continue
            f = tf.extractfile(m)
            if f is not None:
                pkg = cur_name if (cur_name and dname == cur_dir) else dname.rsplit("-", 2)[0]
                if not pkg.endswith("-debug"):
                    yield pkg, f.read()


_LIB_PREFIXES = (b"usr/lib/", b"usr/lib32/", b"lib/", b"lib64/", b"lib32/")
_LIB32_PREFIXES = (b"usr/lib32/", b"lib32/")


def _collect_sonames(lines: list[bytes], repo: str, pkg: str, sonames: set[tuple[str, str, str, str]]) -> None:
    for ln in lines:
        if b".so" in ln and ln.startswith(_LIB_PREFIXES):
            abi = "32" if ln.startswith(_LIB32_PREFIXES) else "64"
            sonames.add((repo, pkg, abi, ln.rsplit(b"/", 1)[-1].decode("utf-8", "replace")))


def _pub_soname(ln: bytes) -> str | None:
    """Return top-level public versioned library path (e.g. usr/lib/libfoo.so.1)."""
    if b".so." not in ln:
        return None
    for pref in _LIB_PREFIXES:
        if ln.startswith(pref):
            rest = ln[len(pref):]
            if b"/" not in rest:
                return ln.decode("utf-8", "replace")
            return None
    return None


def _parse_omarchy_files(path: Path, *, want_sonames: bool) -> tuple[dict[bytes, list[str]], list[str], set[str], set[tuple[str, str, str, str]], dict[str, list[str]]]:
    om_paths: dict[bytes, list[str]] = {}
    colls: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()
    profiles: set[str] = set()
    sonames: set[tuple[str, str, str, str]] = set()
    pub_sonames: dict[str, set[str]] = {}

    for pkg, raw in _iter_files_archive(path):
        lines = raw.splitlines()
        if want_sonames:
            _collect_sonames(lines, "omarchy", pkg, sonames)
        for ln in lines:
            if not ln or ln[-1] == 47 or ln[0] == 37:  # '/' == 47, '%' == 37
                continue
            if ln.endswith(b"/PROFILE.json"):
                profiles.add(pkg)
            so = _pub_soname(ln)
            if so is not None:
                pub_sonames.setdefault(pkg, set()).add(so)
            owners = om_paths.get(ln)
            if owners is None:
                om_paths[ln] = [pkg]
            else:
                for other in owners:
                    if other != pkg:
                        pair = (other, pkg) if other < pkg else (pkg, other)
                        if pair not in seen_pairs:
                            seen_pairs.add(pair)
                            colls.append(f"{pair[0]}\tomarchy\t{pair[1]}\t{ln.decode('utf-8', 'replace')}")
                if pkg not in owners:
                    owners.append(pkg)
    return om_paths, colls, profiles, sonames, {k: sorted(v) for k, v in pub_sonames.items()}


def _scan_other_files(
    repo: str, path: Path,
    om_after: dict[bytes, list[str]], om_after_keys: set[bytes],
    om_before: dict[bytes, list[str]] | None, om_before_keys: set[bytes] | None,
    *, want_sonames: bool,
) -> tuple[list[str], list[str], set[tuple[str, str, str, str]]]:
    after_colls: list[str] = []
    before_colls: list[str] = []
    seen_a: set[tuple[str, str]] = set()
    seen_b: set[tuple[str, str]] = set()
    sonames: set[tuple[str, str, str, str]] = set()

    for pkg, raw in _iter_files_archive(path):
        lines = raw.splitlines()
        if want_sonames:
            _collect_sonames(lines, repo, pkg, sonames)
        # C-speed set intersection: zero Python loop iterations on the ~8M non-colliding lines!
        if om_after_keys:
            for ln in om_after_keys.intersection(lines):
                for om_pkg in om_after[ln]:
                    if om_pkg != pkg and (om_pkg, pkg) not in seen_a:
                        seen_a.add((om_pkg, pkg))
                        after_colls.append(f"{om_pkg}\t{repo}\t{pkg}\t{ln.decode('utf-8', 'replace')}")
        if om_before is not None and om_before_keys:
            for ln in om_before_keys.intersection(lines):
                for om_pkg in om_before[ln]:
                    if om_pkg != pkg and (om_pkg, pkg) not in seen_b:
                        seen_b.add((om_pkg, pkg))
                        before_colls.append(f"{om_pkg}\t{repo}\t{pkg}\t{ln.decode('utf-8', 'replace')}")
    return after_colls, before_colls, sonames


def scan_all_files(
    repos: tuple[str, ...], after_dir: Path, before_dir: Path | None, *, want_sonames: bool
) -> tuple[list[str], list[str], set[str], set[tuple[str, str, str, str]], dict[str, list[str]], dict[str, list[str]]]:
    om_after, after_colls, profiles, sonames, after_pub_so = _parse_omarchy_files(after_dir / f"{repos[0]}.files", want_sonames=want_sonames)
    om_after_keys = set(om_after)
    has_before = before_dir is not None and all((before_dir / f"{r}.files").is_file() for r in repos)
    om_before: dict[bytes, list[str]] | None = None
    om_before_keys: set[bytes] | None = None
    before_colls: list[str] = []
    before_pub_so: dict[str, list[str]] = {}
    if has_before and before_dir is not None:
        if _same_file(before_dir / f"{repos[0]}.files", after_dir / f"{repos[0]}.files"):
            om_before, om_before_keys = om_after, om_after_keys
            before_colls = list(after_colls)
            before_pub_so = after_pub_so
        else:
            om_before, before_colls, _, _, before_pub_so = _parse_omarchy_files(before_dir / f"{repos[0]}.files", want_sonames=False)
            om_before_keys = set(om_before)

    tasks: list[tuple[str, Path, dict[bytes, list[str]], set[bytes], dict[bytes, list[str]] | None, set[bytes] | None, bool, bool]] = []
    for r in repos[1:]:
        af = after_dir / f"{r}.files"
        if has_before and before_dir is not None:
            bf = before_dir / f"{r}.files"
            if _same_file(bf, af):
                tasks.append((r, af, om_after, om_after_keys, om_before, om_before_keys, want_sonames, True))
            else:
                tasks.append((r, af, om_after, om_after_keys, None, None, want_sonames, True))
                tasks.append((r, bf, {}, set(), om_before, om_before_keys, False, False))
        else:
            tasks.append((r, af, om_after, om_after_keys, None, None, want_sonames, True))

    def worker(t):
        r, p, oa, oak, ob, obk, ws, is_a = t
        ac, bc, sn = _scan_other_files(r, p, oa, oak, ob, obk, want_sonames=ws)
        return (ac if is_a else [], bc, sn)

    with ThreadPoolExecutor(max_workers=max(1, len(tasks))) as ex:
        for ac, bc, sn in ex.map(worker, tasks):
            after_colls.extend(ac)
            before_colls.extend(bc)
            sonames.update(sn)
    return after_colls, before_colls, profiles, sonames, after_pub_so, before_pub_so


def load_pkgbuild_metadata(pkgbuilds_dir: Path | None, *, explicit: bool = False) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    rebuild_on: dict[str, list[str]] = {}
    lockstep: dict[str, list[str]] = {}
    if not pkgbuilds_dir:
        return rebuild_on, lockstep
    if not pkgbuilds_dir.is_dir():
        if explicit:
            raise SimError(f"missing --pkgbuilds-dir: {pkgbuilds_dir}")
        return rebuild_on, lockstep
    for meta_path in sorted(pkgbuilds_dir.glob("*/.omarchy/package.json")):
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SimError(f"invalid metadata {meta_path}: {exc}") from exc
        if not isinstance(data, dict):
            continue
        base = meta_path.parent.parent.name
        if isinstance(data.get("rebuild_on"), list) and data["rebuild_on"]:
            rebuild_on[base] = [t for t in data["rebuild_on"] if isinstance(t, str) and t]
        if isinstance(data.get("lockstep"), str) and data["lockstep"]:
            lockstep.setdefault(data["lockstep"], []).append(base)
    return rebuild_on, lockstep


# --- Gate A: Dep & Shadow Closure -------------------------------------------

def gate_dep_closure(world: WorldView, *, retired_syms: set[str] | None = None) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    om = world.dbs["omarchy"]
    watch = world.om_provides | retired_syms if retired_syms else world.om_provides
    for name, (repo, pkg) in sorted(world.effective.items()):
        ver = pkg["version"]
        for dep in pkg["depends"]:
            dn, op, dv = split_dep(dep)
            if repo != "omarchy" and dn not in watch:
                continue
            ok = (dn in world.effective and satisfies(world.effective[dn][1]["version"], op, dv)) or any(
                pn != dn and satisfies(pv, op, dv) for pn, pv in world.provides.get(dn, ())
            )
            if not ok:
                if repo != "omarchy" and dn in om and packages_conflict(om[dn], pkg, include_replaces=True):
                    continue
                have = f"{world.effective[dn][0]}/{world.effective[dn][1]['version']}" if dn in world.effective else "MISSING"
                findings.append({
                    "gate": "dep-closure",
                    "kind": "forward-dep" if repo == "omarchy" else "shadowed-rdep",
                    "package": name if repo == "omarchy" else f"{repo}/{name}",
                    "version": ver,
                    "key": f"{repo}/{name}:{dep}",
                    "detail": f"{repo}/{name} {ver} requires '{dep}', but effective channel serves {dn}={have}",
                })
    return findings


# --- Gate B: Real libalpm INSTALL & UPGRADE ---------------------------------

def gate_alpm(
    after: WorldView, before: WorldView | None,
    after_dir: Path, before_dir: Path | None, scratch: Path, *, audit: bool,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    om_after = after.dbs["omarchy"]
    ref = before if before is not None else after

    changed: set[str] = set()
    if before is not None:
        for n, (r, p) in after.effective.items():
            b = before.effective.get(n)
            if b is None or b[0] != r or b[1]["version"] != p["version"]:
                changed.add(n)
        changed |= set(before.effective) - set(after.effective)
    else:
        changed = set(om_after)

    trigger_syms: set[str] = set()
    if before is not None and not audit:
        trigger_syms |= changed
        for w in (after, before):
            for n in changed:
                if n in w.effective:
                    pkg = w.effective[n][1]
                    trigger_syms |= {split_dep(p)[0] for p in pkg["provides"]}
                    trigger_syms |= {split_dep(c)[0] for c in pkg["conflicts"] + pkg["replaces"]}
    else:
        trigger_syms |= after.shadowed
        for n in after.shadowed:
            trigger_syms |= {split_dep(p)[0] for p in om_after[n]["provides"]}

    install_jobs: list[tuple[str, list[str]]] = []
    for n in sorted(om_after):
        if not n.endswith("-debug") and (audit or before is None or n in changed):
            install_jobs.append((n, [f"omarchy/{n}"]))

    upgrade_jobs: list[tuple[str, list[str]]] = []
    def spec_ok(w: WorldView, spec: str) -> bool:
        if "/" in spec:
            r, n = spec.split("/", 1)
            return r in w.dbs and n in w.dbs[r]
        return spec in w.effective

    for pname, specs in CANONICAL_PROFILES.get(after.arch, {}).items():
        present_after = [s for s in specs if spec_ok(after, s)]
        if len(present_after) >= 2:
            install_jobs.append((f"profile:{pname}", present_after))
        present_ref = [s for s in specs if spec_ok(ref, s)]
        if len(present_ref) >= 2:
            upgrade_jobs.append((f"profile:{pname}", present_ref))

    seen: set[str] = set()
    for r in ref.repos:
        for n, pkg in sorted(ref.dbs[r].items()):
            if n.endswith("-debug"):
                continue
            touches = (
                (before is not None and not audit and (
                    n in trigger_syms or any(split_dep(p)[0] in trigger_syms for p in pkg["provides"])
                ))
                or any(
                    split_dep(d)[0] in trigger_syms and ((before is not None and not audit) or split_dep(d)[1] is not None or r == "omarchy")
                    for d in pkg["depends"]
                )
                or any(split_dep(c)[0] in trigger_syms for c in pkg["conflicts"] + pkg["replaces"])
            )
            if touches:
                spec = f"{r}/{n}"
                if spec not in seen:
                    seen.add(spec)
                    upgrade_jobs.append((spec, [spec]))

    stats = {"installs_simulated": len(install_jobs), "upgrades_simulated": len(upgrade_jobs)}
    if not install_jobs and not upgrade_jobs:
        return [], stats

    replaces_targets = {
        split_dep(rep)[0]
        for rpkgs in after.dbs.values()
        for pkg in rpkgs.values()
        for rep in pkg["replaces"]
    }
    scratch.mkdir(parents=True, exist_ok=True)
    raw_fails = run_alpm_jobs(after.arch, after.repos, after_dir, before_dir, scratch, install_jobs, upgrade_jobs, replaces_targets)

    findings: list[dict[str, Any]] = []
    for op, label, reason, detail in raw_fails:
        gate = "alpm-install" if op == "INSTALL" else "alpm-upgrade"
        findings.append({
            "gate": gate, "kind": op.lower(), "package": label,
            "version": after.version(label.split("/", 1)[-1]) or "",
            "key": f"{gate}:{label}:{detail}",
            "detail": f"libalpm {op} [{label}] failed ({reason}): {detail}",
        })
    return findings, stats


# --- Gate C: rebuild_on + .BUILDINFO + PROFILE.json -------------------------

def _extract_abi_meta(raw: bytes, *, allow_truncated: bool) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    tar_bytes = decompress_bytes(raw, allow_truncated=allow_truncated)
    if not tar_bytes:
        return None, None
    installed: dict[str, str] | None = None
    profile: dict[str, Any] | None = None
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
                    installed = {}
                    for ln in data.decode("utf-8", "replace").splitlines():
                        if ln.startswith("installed = "):
                            p = ln[12:].rsplit("-", 3)
                            if len(p) == 4:
                                installed[p[0]] = f"{p[1]}-{p[2]}"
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


def _read_abi_meta(fn: str, sha: str, *, pkg_dir: Path | None, pkg_base_url: str | None, cache_dir: Path | None, need_profile: bool):
    if pkg_dir is not None and (pkg_dir / fn).is_file():
        inst, prof = _extract_abi_meta((pkg_dir / fn).read_bytes(), allow_truncated=False)
        return inst, prof, "local"
    cfile = (cache_dir / f"{sha}.json") if (cache_dir and sha) else None
    if cfile and cfile.is_file():
        try:
            c = json.loads(cfile.read_text(encoding="utf-8"))
            if not need_profile or c.get("profile_scanned"):
                return c.get("installed"), c.get("profile"), "cache"
        except (OSError, ValueError):
            pass
    if pkg_base_url:
        url = f"{pkg_base_url.rstrip('/')}/{fn}"
        for end_b in ((None,) if need_profile else (32767, 131071, 524287, None)):
            hdrs = {"User-Agent": "omarchy-world-sim/1.0", **({"Range": f"bytes=0-{end_b}"} if end_b else {})}
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=30) as r:
                    chunk = r.read()
            except urllib.error.URLError as exc:
                raise SimError(f"failed to fetch {url}: {exc}") from exc
            inst, prof = _extract_abi_meta(chunk, allow_truncated=(end_b is not None))
            if inst is not None and (not need_profile or prof is not None or end_b is None):
                if cfile is not None:
                    cfile.parent.mkdir(parents=True, exist_ok=True)
                    tmp = cfile.with_name(f"{cfile.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                    tmp.write_text(json.dumps({
                        "installed": inst, "profile": prof,
                        "profile_scanned": (end_b is None or prof is not None),
                    }), encoding="utf-8")
                    os.replace(tmp, cfile)
                return inst, prof, "http"
        return None, None, "buildinfo-not-found"
    return None, None, "no-source"


def _world_base_to_pkgs(world: WorldView) -> dict[str, list[str]]:
    by_base: dict[str, list[str]] = {}
    for n, (_, p) in sorted(world.effective.items()):
        if not n.endswith("-debug"):
            by_base.setdefault(p["base"], []).append(n)
    return by_base


def gate_rebuild_abi(
    world: WorldView, rebuild_on: dict[str, list[str]], profile_pkgs: set[str],
    *, pkg_dir: Path | None, pkg_base_url: str | None, cache_dir: Path | None,
    skip_rebuild_abi: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    if not rebuild_on or skip_rebuild_abi:
        return [], 0
    base_to_pkgs = _world_base_to_pkgs(world)
    targets, seen = [], set()
    for name, pkg in sorted(world.dbs["omarchy"].items()):
        if name.endswith("-debug") or pkg["base"] not in rebuild_on:
            continue
        need_prof = name in profile_pkgs or name == "cua-hyprland-plugin"
        if pkg["base"] not in seen or need_prof:
            seen.add(pkg["base"])
            targets.append((name, pkg["version"], pkg["filename"], pkg["sha256"], rebuild_on[pkg["base"]], need_prof))
    if not targets:
        return [], 0
    if pkg_dir is None and not pkg_base_url:
        sample = ", ".join(t[0] for t in targets[:5])
        more = f" (+{len(targets) - 5} more)" if len(targets) > 5 else ""
        raise SimError(
            f"rebuild_on packages present ({sample}{more}) but neither --pkg-dir nor --pkg-base-url was provided "
            "(pass --skip-rebuild-abi to skip)"
        )

    with ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(lambda t: (*t, *_read_abi_meta(t[2], t[3], pkg_dir=pkg_dir, pkg_base_url=pkg_base_url, cache_dir=cache_dir, need_profile=t[5])), targets))

    findings: list[dict[str, Any]] = []
    for name, ver, _, _, triggers, need_prof, inst, prof, src in results:
        if inst is None:
            findings.append({"gate": "rebuild-abi", "kind": "missing-buildinfo", "package": name, "version": ver, "key": f"rebuild-abi:{name}:missing-buildinfo", "detail": f"{name} {ver} declares rebuild_on={triggers} but .BUILDINFO could not be read ({src})"})
            continue
        for trig in triggers:
            if trig in world.effective and (trig in inst or trig not in base_to_pkgs):
                check_names = [trig]
            elif trig in base_to_pkgs:
                matched = [cn for cn in base_to_pkgs[trig] if cn in inst]
                check_names = matched if matched else [base_to_pkgs[trig][0]]
            else:
                check_names = [trig]
            for cn in check_names:
                bv, sv = inst.get(cn), world.version(cn)
                if bv is None or sv is None or bv != sv:
                    findings.append({"gate": "rebuild-abi", "kind": "buildinfo-mismatch", "package": name, "version": ver, "key": f"rebuild-abi:{name}:{cn}:{bv}->{sv}", "detail": f"{name} {ver} was built against {cn}={bv}, but channel serves {cn}={sv}"})
        if need_prof and prof is None:
            findings.append({"gate": "rebuild-abi", "kind": "missing-profile", "package": name, "version": ver, "key": f"rebuild-abi:{name}:missing-profile", "detail": f"{name} {ver} owns a PROFILE.json in *.files, but it could not be read ({src})"})
        elif isinstance(prof, dict):
            if "_error" in prof:
                findings.append({"gate": "rebuild-abi", "kind": "profile-error", "package": name, "version": ver, "key": f"rebuild-abi:{name}:profile-invalid", "detail": f"{name} {ver} has unreadable PROFILE.json"})
            else:
                pins = {k: v for k, v in (prof.get("runtime", {}).get("packages") or {}).items() if isinstance(k, str) and isinstance(v, str)}
                hv = (prof.get("hyprland") or {}).get("package_version")
                if isinstance(hv, str):
                    pins["hyprland"] = hv
                for dn, pv in sorted(pins.items()):
                    sv = world.version(dn)
                    if sv is None or pv != sv:
                        findings.append({"gate": "rebuild-abi", "kind": "profile-pin-mismatch", "package": name, "version": ver, "key": f"rebuild-abi:{name}:profile:{dn}:{pv}->{sv}", "detail": f"{name} {ver} PROFILE.json requires {dn}={pv}, but channel serves {dn}={sv}"})
    return findings, len(targets)


# --- Gate D: Lockstep -------------------------------------------------------

def gate_lockstep(world: WorldView, lockstep_groups: dict[str, list[str]]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    om = world.dbs["omarchy"]
    for group, bases in sorted(lockstep_groups.items()):
        bset = set(bases)
        anchors = {n for n, p in om.items() if not n.endswith("-debug") and p["base"] in bset and not n.startswith("linux-")}
        if not anchors:
            continue
        versions: dict[str, list[str]] = {}
        for n in sorted(anchors):
            v = om[n]["version"]
            versions.setdefault(upstream_pkgver(v), []).append(f"omarchy/{n}={v}")
        for n, (repo, pkg) in sorted(world.effective.items()):
            if n.endswith("-debug"):
                continue
            for dep in pkg["depends"]:
                dn, op, dv = split_dep(dep)
                if dn in anchors and op == "=" and dv:
                    if repo != "omarchy" and dn in om and packages_conflict(om[dn], pkg, include_replaces=True):
                        continue
                    versions.setdefault(upstream_pkgver(dv), []).append(f"{repo}/{n} pins {dep}")
        if len(versions) > 1:
            summary = "; ".join(f"{uv} ({', '.join(srcs)})" for uv, srcs in sorted(versions.items()))
            findings.append({"gate": "lockstep", "kind": "lockstep-split", "package": f"lockstep:{group}", "version": ",".join(sorted(versions)), "key": f"lockstep:{group}", "detail": f"lockstep group '{group}' is split across versions: {summary}"})
    return findings


def gate_split_pkg(world: WorldView) -> list[dict[str, Any]]:
    """Verify all non-debug split packages sharing a pkgbase have the same version in [omarchy]."""
    by_base: dict[str, list[tuple[str, str]]] = {}
    for name, pkg in sorted(world.dbs["omarchy"].items()):
        if name.endswith("-debug"):
            continue
        by_base.setdefault(pkg["base"], []).append((name, pkg["version"]))
    findings: list[dict[str, Any]] = []
    for base, members in sorted(by_base.items()):
        versions = {v for _, v in members}
        if len(versions) > 1:
            summary = ", ".join(f"{n}={v}" for n, v in members)
            findings.append({
                "gate": "split-pkg", "kind": "split_version_mismatch", "package": f"pkgbase:{base}",
                "version": ",".join(sorted(versions)), "key": f"split-pkg:{base}:{summary}",
                "detail": f"split pkgbase '{base}' has mismatched versions in [omarchy]: {summary}",
            })
    return findings


def gate_forward_only(before: WorldView, after: WorldView) -> list[dict[str, Any]]:
    """Reject any [omarchy] package whose version moves backwards under vercmp."""
    findings: list[dict[str, Any]] = []
    for name, apkg in sorted(after.dbs["omarchy"].items()):
        bpkg = before.dbs["omarchy"].get(name)
        if bpkg is not None and vercmp(apkg["version"], bpkg["version"]) < 0:
            findings.append({
                "gate": "version-downgrade", "kind": "downgrade", "package": f"omarchy/{name}",
                "version": apkg["version"], "key": f"version-downgrade:{name}:{bpkg['version']}->{apkg['version']}",
                "detail": f"omarchy/{name} downgraded from {bpkg['version']} to {apkg['version']} (breaks pacman -Syu)",
            })
    return findings


def _has_surviving_soname_prefix(so_path: str, surviving: set[str]) -> bool:
    base, ver = so_path.split(".so.", 1)
    parts = ver.split(".")
    for i in range(len(parts) - 1, 0, -1):
        if f"{base}.so.{'.'.join(parts[:i])}" in surviving:
            return True
    return False


def gate_dropped_sonames(
    before: WorldView, after: WorldView, changed: set[str],
    before_pub_so: dict[str, list[str]], after_pub_so: dict[str, list[str]],
) -> list[dict[str, Any]]:
    """Detect dropped public versioned SONAMEs in [omarchy] when reverse dependents are not rebuilt."""
    if not before_pub_so:
        return []
    all_after_so = {so for sos in after_pub_so.values() for so in sos}
    findings: list[dict[str, Any]] = []
    for pkg, old_sos in sorted(before_pub_so.items()):
        if pkg not in after.dbs["omarchy"]:
            continue
        dropped = sorted(
            so for so in set(old_sos) - all_after_so
            if not _has_surviving_soname_prefix(so, all_after_so)
        )
        if not dropped:
            continue
        apkg = after.dbs["omarchy"][pkg]
        syms = {pkg} | {split_dep(pr)[0] for pr in apkg["provides"]}
        untouched_rdeps: list[str] = []
        for dn, (dr, dpkg) in sorted(after.effective.items()):
            if dn == pkg or dn in changed or dn.endswith("-debug"):
                continue
            if any(split_dep(d)[0] in syms for d in dpkg["depends"]):
                untouched_rdeps.append(f"{dr}/{dn}")
        if untouched_rdeps:
            sample = ", ".join(untouched_rdeps[:5])
            more = f" (+{len(untouched_rdeps) - 5} more)" if len(untouched_rdeps) > 5 else ""
            findings.append({
                "gate": "soname-drop", "kind": "dropped_soname", "package": f"omarchy/{pkg}",
                "version": apkg["version"], "key": f"soname-drop:{pkg}:{','.join(dropped)}",
                "detail": f"omarchy/{pkg} {apkg['version']} dropped {', '.join(dropped)} without rebuilding dependent(s): {sample}{more}",
            })
    return findings


# --- Gate E: File Collisions + ELF/Python ABI -------------------------------

def filter_file_collisions(world: WorldView, raw_lines: list[str]) -> list[dict[str, Any]]:
    om = world.dbs["omarchy"]
    findings: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for line in raw_lines:
        parts = line.split("\t", 3)
        if len(parts) != 4:
            continue
        om_name, other_repo, other_name, fpath = parts
        if om_name not in om or other_name not in world.effective:
            continue
        if world.effective[other_name][0] != other_repo:
            continue
        pair = (om_name, other_name) if om_name < other_name else (other_name, om_name)
        if pair in seen_pairs or packages_conflict(om[om_name], world.effective[other_name][1]):
            continue
        seen_pairs.add(pair)
        findings.append({
            "gate": "file-collision", "kind": "file-collision", "package": om_name, "version": om[om_name]["version"],
            "key": f"file-collision:{pair[0]}:{pair[1]}",
            "detail": f"omarchy/{om_name} and {other_repo}/{other_name} both own '/{fpath}' without CONFLICTS",
        })
    return findings


def gate_elf_abi(world: WorldView, channel_libs: dict[str, set[str]], has_files: bool, inspect_pkgs: list[Path]) -> list[dict[str, Any]]:
    if not inspect_pkgs:
        return []
    glibc_v = upstream_pkgver(world.version("glibc") or "")
    openssl_v = upstream_pkgver(world.version("openssl") or "")
    qt6_v = upstream_pkgver(world.version("qt6-base") or "")
    qt6_mm = ".".join(qt6_v.split(".")[:2]) if qt6_v else ""
    py_v = upstream_pkgver(world.version("python") or "")
    py_mm = ".".join(py_v.split(".")[:2]) if py_v else ""

    findings: list[dict[str, Any]] = []
    for ppath in inspect_pkgs:
        if not ppath.is_file():
            raise SimError(f"missing --inspect-pkg archive: {ppath}")
        pkgname, pkgver = ppath.name, ""
        own_libs: dict[str, set[str]] = {"32": set(), "64": set()}
        elfs: list[tuple[str, str, bytes]] = []
        bad_pys: set[str] = set()
        with _open_tar_ro(ppath) as tf:
            for m in tf:
                if (m.isfile() or m.issym()) and ".so" in m.name:
                    abi = "32" if m.name.startswith(("usr/lib32/", "lib32/")) else "64"
                    own_libs[abi].add(m.name.rsplit("/", 1)[-1])
                if not m.isfile():
                    continue
                if m.name == ".PKGINFO":
                    fobj = tf.extractfile(m)
                    for ln in (fobj.read().decode("utf-8", "replace").splitlines() if fobj else ()):
                        if ln.startswith("pkgname = "): pkgname = ln[10:].strip()
                        elif ln.startswith("pkgver = "): pkgver = ln[9:].strip()
                    continue
                pm = PY_PATH_RE.match(m.name)
                if pm and py_mm and pm.group(1) != py_mm:
                    bad_pys.add(pm.group(1))
                fobj = tf.extractfile(m)
                if fobj:
                    hd = fobj.read(5)
                    if len(hd) == 5 and hd[:4] == b"\x7fELF":
                        elf_class = "32" if hd[4] == 1 else "64"
                        elfs.append((m.name, elf_class, hd + fobj.read()))
        for bp in sorted(bad_pys):
            findings.append({"gate": "elf-abi", "kind": "python-abi", "package": pkgname, "version": pkgver, "key": f"elf-abi:{pkgname}:python:{bp}", "detail": f"{pkgname} installs files under /usr/lib/python{bp}/, but channel serves python {py_v}"})
        if elfs:
            c_env = {**os.environ, "LC_ALL": "C"}
            with tempfile.TemporaryDirectory(prefix="elf-inspect-") as tmp:
                for idx, (rel, elf_class, blob) in enumerate(elfs):
                    ef = Path(tmp) / f"e{idx}"
                    ef.write_bytes(blob)
                    proc = subprocess.run(["readelf", "-d", "-V", str(ef)], capture_output=True, text=True, env=c_env)
                    if proc.returncode != 0:
                        findings.append({"gate": "elf-abi", "kind": "readelf-error", "package": pkgname, "version": pkgver, "key": f"elf-abi:{pkgname}:{rel}:readelf-error", "detail": f"readelf failed on {pkgname} (/{rel}): {proc.stderr.strip() or proc.returncode}"})
                        continue
                    if has_files:
                        for need in NEEDED_RE.findall(proc.stdout):
                            if need not in own_libs[elf_class] and need not in channel_libs.get(elf_class, ()):
                                findings.append({"gate": "elf-abi", "kind": "missing-soname", "package": pkgname, "version": pkgver, "key": f"elf-abi:{pkgname}:{rel}:needed:{need}", "detail": f"{pkgname} (/{rel}, ELF{elf_class}) needs '{need}', which no effective {elf_class}-bit package in channel provides"})
                    for sym in sorted(set(VERNEED_RE.findall(proc.stdout))):
                        gm = GLIBC_VER_RE.match(sym)
                        if gm and glibc_v and vercmp(gm.group(1), glibc_v) > 0:
                            findings.append({"gate": "elf-abi", "kind": "glibc-symver", "package": pkgname, "version": pkgver, "key": f"elf-abi:{pkgname}:{rel}:{sym}", "detail": f"{pkgname} (/{rel}) requires {sym}, newer than channel glibc {glibc_v}"})
                        om = OPENSSL_VER_RE.match(sym)
                        if om and openssl_v and vercmp(om.group(1), openssl_v) > 0:
                            findings.append({"gate": "elf-abi", "kind": "openssl-symver", "package": pkgname, "version": pkgver, "key": f"elf-abi:{pkgname}:{rel}:{sym}", "detail": f"{pkgname} (/{rel}) requires {sym}, newer than channel openssl {openssl_v}"})
                        qm = QT_PRIV_RE.match(sym)
                        if qm and qt6_mm and qm.group(1) != qt6_mm:
                            findings.append({"gate": "elf-abi", "kind": "qt-private-abi", "package": pkgname, "version": pkgver, "key": f"elf-abi:{pkgname}:{rel}:{sym}", "detail": f"{pkgname} (/{rel}) requires {sym}, but channel serves qt6-base {qt6_v}"})
    return findings


def fetch_live_channel(channel: str, arch: str, dest: Path, *, with_files: bool) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    exts = ("db", "files") if with_files else ("db",)
    tasks = [
        (f"https://pkgs.omarchy.org/{channel}/{arch}/omarchy.{ext}" if r == "omarchy" else CHANNEL_ARCH_MIRRORS[(arch, channel)].format(repo=r, ext=ext), dest / f"{r}.{ext}")
        for r in REPO_ORDER[arch] for ext in exts
    ]
    def dl(item):
        url, out = item
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "omarchy-world-sim/1.0"}), timeout=45) as resp:
            tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
            tmp.write_bytes(resp.read())
            os.replace(tmp, out)
    with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
        list(ex.map(dl, tasks))


def run_simulation(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    timings: dict[str, float] = {}
    rebuild_on, lockstep_groups = load_pkgbuild_metadata(
        Path(args.pkgbuilds_dir) if args.pkgbuilds_dir else (ROOT / "pkgbuilds"),
        explicit=bool(args.pkgbuilds_dir),
    )
    inspect_pkgs = [Path(p) for p in (args.inspect_pkg or [])]
    repos = REPO_ORDER[args.arch]

    tmp_live: tempfile.TemporaryDirectory | None = None
    try:
        if args.channel:
            t = time.monotonic()
            tmp_live = tempfile.TemporaryDirectory(prefix="world-sim-live-")
            after_dir = Path(tmp_live.name)
            fetch_live_channel(args.channel, args.arch, after_dir, with_files=not args.skip_files)
            timings["fetch_live_s"] = round(time.monotonic() - t, 3)
            pkg_base_url = args.pkg_base_url or f"https://pkgs.omarchy.org/{args.channel}/{args.arch}"
        else:
            after_dir = Path(args.after_dir)
            pkg_base_url = args.pkg_base_url
        before_dir = Path(args.before_dir) if args.before_dir else None

        if not args.skip_files:
            after_files_present = [r for r in repos if (after_dir / f"{r}.files").is_file()]
            if after_files_present and len(after_files_present) != len(repos):
                missing = [f"{r}.files" for r in repos if r not in after_files_present]
                raise SimError(f"partial *.files set in {after_dir}: missing {', '.join(missing)}")
            if before_dir is not None and not args.audit:
                before_files_present = [r for r in repos if (before_dir / f"{r}.files").is_file()]
                if before_files_present and len(before_files_present) != len(repos):
                    missing = [f"{r}.files" for r in repos if r not in before_files_present]
                    raise SimError(f"partial *.files set in {before_dir}: missing {', '.join(missing)}")

        with tempfile.TemporaryDirectory(prefix="world-sim-", dir=pick_scratch_base()) as scratch_s:
            scratch = Path(scratch_s)
            # Fork Gate E (*.files) child BEFORE load + Gates A/B/D so it overlaps them cleanly
            # with zero threads in the parent when gate_alpm() forks libalpm workers.
            files_pid: int | None = None
            files_rfd: int | None = None
            t_files_start = time.monotonic()
            try:
                if not args.skip_files and all((after_dir / f"{r}.files").is_file() for r in repos):
                    files_rfd, wfd = os.pipe()
                    sys.stdout.flush()
                    sys.stderr.flush()
                    files_pid = os.fork()
                    if files_pid == 0:
                        os.close(files_rfd)
                        code = 0
                        try:
                            ac, bc, profs, libs, a_so, b_so = scan_all_files(
                                repos, after_dir, None if args.audit else before_dir, want_sonames=bool(inspect_pkgs)
                            )
                            payload = json.dumps({
                                "ok": True, "after": ac, "before": bc,
                                "profiles": sorted(profs), "sonames": sorted(libs),
                                "after_pub_so": a_so, "before_pub_so": b_so,
                            }).encode()
                            with os.fdopen(wfd, "wb") as wf:
                                wf.write(payload)
                        except BaseException as exc:
                            try:
                                with os.fdopen(wfd, "wb") as wf:
                                    wf.write(json.dumps({"ok": False, "err": str(exc)}).encode())
                            except OSError:
                                code = 1
                        finally:
                            os._exit(code)
                    os.close(wfd)

                t = time.monotonic()
                after = load_world(args.arch, after_dir, scratch / "d_after")
                before = load_world(args.arch, before_dir, scratch / "d_before", reuse_from=(after_dir, after)) if before_dir else None
                timings["load_dbs_s"] = round(time.monotonic() - t, 3)

                all_findings: list[dict[str, Any]] = []

                t = time.monotonic()
                retired_syms = (before.om_provides - after.om_provides) if before is not None else None
                all_findings.extend(gate_dep_closure(after, retired_syms=retired_syms))
                timings["gate_a_dep_closure_s"] = round(time.monotonic() - t, 3)

                t = time.monotonic()
                alpm_f, alpm_stats = gate_alpm(after, before, after_dir, before_dir, scratch / "alpm", audit=args.audit)
                all_findings.extend(alpm_f)
                timings["gate_b_alpm_s"] = round(time.monotonic() - t, 3)

                t = time.monotonic()
                all_findings.extend(gate_lockstep(after, lockstep_groups))
                all_findings.extend(gate_split_pkg(after))
                if before is not None:
                    all_findings.extend(gate_forward_only(before, after))
                timings["gate_d_lockstep_s"] = round(time.monotonic() - t, 3)

                # Collect Gate E (*.files) child output
                t_ew = time.monotonic()
                has_files = False
                before_file_lines: list[str] = []
                after_pub_so: dict[str, list[str]] = {}
                before_pub_so: dict[str, list[str]] = {}
                profile_pkgs: set[str] = set()
                channel_libs: dict[str, set[str]] = {"32": set(), "64": set()}
                had_files_child = files_pid is not None
                if files_pid is not None and files_rfd is not None:
                    rfd_local, pid_local = files_rfd, files_pid
                    files_rfd, files_pid = None, None
                    with os.fdopen(rfd_local, "rb") as rf:
                        raw = rf.read()
                    _, st = os.waitpid(pid_local, 0)
                    if st != 0 or not raw:
                        raise SimError(f"files scanner child exited with status {st}")
                    fdata = json.loads(raw)
                    if not fdata.get("ok"):
                        raise SimError(f"files scanner failed: {fdata.get('err', 'unknown')}")
                    has_files = True
                    all_findings.extend(filter_file_collisions(after, fdata["after"]))
                    before_file_lines = fdata["before"]
                    after_pub_so = fdata.get("after_pub_so", {})
                    before_pub_so = fdata.get("before_pub_so", {})
                    profile_pkgs = set(fdata["profiles"])
                    for repo, pkg, abi, so in fdata["sonames"]:
                        eff = after.effective.get(pkg)
                        if eff is not None and eff[0] == repo:
                            channel_libs[abi].add(so)
                timings["gate_e_wait_s"] = round(time.monotonic() - t_ew, 3)
                timings["gate_e_files_s"] = round(time.monotonic() - t_files_start, 3) if had_files_child else 0.0
            finally:
                if files_rfd is not None:
                    try:
                        os.close(files_rfd)
                    except OSError:
                        pass
                if files_pid is not None:
                    try:
                        os.kill(files_pid, signal.SIGTERM)
                    except OSError:
                        pass
                    try:
                        os.waitpid(files_pid, 0)
                    except OSError:
                        pass

            pkg_dir = Path(args.pkg_dir) if args.pkg_dir else None
            cache_dir = Path(args.cache_dir) if args.cache_dir else None
            t = time.monotonic()
            abi_f, abi_checked = gate_rebuild_abi(
                after, rebuild_on, profile_pkgs,
                pkg_dir=pkg_dir, pkg_base_url=pkg_base_url, cache_dir=cache_dir,
                skip_rebuild_abi=args.skip_rebuild_abi,
            )
            all_findings.extend(abi_f)
            timings["gate_c_rebuild_abi_s"] = round(time.monotonic() - t, 3)

            t = time.monotonic()
            all_findings.extend(gate_elf_abi(after, channel_libs, has_files, inspect_pkgs))
            timings["gate_e_elf_s"] = round(time.monotonic() - t, 3)

            # Differential filtering: ignore untouched pre-existing baseline debt only.
            failures: list[dict[str, Any]] = []
            preexisting: list[dict[str, Any]] = []
            if before is not None and not args.audit:
                changed = {n for n, (r, p) in after.effective.items() if n not in before.effective or before.effective[n][0] != r or before.effective[n][1]["version"] != p["version"]}
                changed |= set(before.effective) - set(after.effective)
                if has_files:
                    all_findings.extend(gate_dropped_sonames(before, after, changed, before_pub_so, after_pub_so))
                changed_bases = {after.effective[n][1]["base"] for n in changed if n in after.effective}
                changed_bases |= {before.effective[n][1]["base"] for n in changed if n in before.effective}
                changed_lockstep = {g for g, bs in lockstep_groups.items() if set(bs) & changed_bases}
                changed_trig = changed | changed_bases
                changed_rebuild_pkgs = {
                    n for n, p in after.dbs["omarchy"].items()
                    if p["base"] in rebuild_on and (set(rebuild_on[p["base"]]) & changed_trig)
                }
                base_keys = (
                    {f["key"] for f in gate_dep_closure(before)}
                    | {f["key"] for f in gate_lockstep(before, lockstep_groups)}
                    | {f["key"] for f in gate_split_pkg(before)}
                )
                b_abi, _ = gate_rebuild_abi(
                    before, rebuild_on, profile_pkgs,
                    pkg_dir=pkg_dir, pkg_base_url=pkg_base_url, cache_dir=cache_dir,
                    skip_rebuild_abi=args.skip_rebuild_abi,
                )
                base_keys |= {f["key"] for f in b_abi}
                if has_files and before_file_lines:
                    base_keys |= {f["key"] for f in filter_file_collisions(before, before_file_lines)}

                # Only check baseline canonical profile installs if a profile install failed on `after`.
                failing_profiles = {
                    f["package"].split(":", 1)[1]
                    for f in all_findings
                    if f["gate"] == "alpm-install" and f["package"].startswith("profile:")
                }
                touched_profiles: set[str] = set()
                if failing_profiles and before_dir is not None:
                    base_prof_jobs: list[tuple[str, list[str]]] = []
                    for pname in sorted(failing_profiles):
                        specs = CANONICAL_PROFILES.get(args.arch, {}).get(pname, [])
                        if any(s.split("/", 1)[-1] in changed for s in specs):
                            touched_profiles.add(pname)
                            continue
                        present_b = [
                            s for s in specs
                            if ((s.split("/", 1)[0] in before.dbs and s.split("/", 1)[1] in before.dbs[s.split("/", 1)[0]]) if "/" in s else s in before.effective)
                        ]
                        if len(present_b) >= 2:
                            base_prof_jobs.append((f"profile:{pname}", present_b))
                    if base_prof_jobs:
                        for op, label, _, detail in run_alpm_jobs(args.arch, repos, before_dir, None, scratch / "alpm_base_prof", base_prof_jobs, [], set()):
                            if op == "INSTALL":
                                base_keys.add(f"alpm-install:{label}:{detail}")

                for f in all_findings:
                    pkg_short = f["package"].split("/", 1)[-1]
                    is_touched_lockstep = f["gate"] == "lockstep" and f["package"].split(":", 1)[-1] in changed_lockstep
                    is_touched_split = f["gate"] == "split-pkg" and f["package"].split(":", 1)[-1] in changed_bases
                    is_touched_rebuild = f["gate"] == "rebuild-abi" and pkg_short in changed_rebuild_pkgs
                    is_touched_profile = f["gate"] == "alpm-install" and f["package"].startswith("profile:") and f["package"].split(":", 1)[1] in touched_profiles
                    never_suppress = f["gate"] in ("alpm-upgrade", "version-downgrade", "soname-drop")
                    if not never_suppress and not is_touched_lockstep and not is_touched_split and not is_touched_rebuild and not is_touched_profile and f["key"] in base_keys and pkg_short not in changed:
                        preexisting.append(f)
                    else:
                        failures.append(f)
            else:
                failures = all_findings

        timings["total_s"] = round(time.monotonic() - t0, 3)
        report = {
            "ok": len(failures) == 0, "arch": args.arch, "channel": args.channel or "custom",
            "mode": "audit" if (args.audit or not before_dir) else "differential",
            "universe": {
                "total_packages": len(after.effective), "omarchy_packages": len(after.dbs["omarchy"]),
                "shadowed_packages": len(after.shadowed), "rebuild_abi_checked": abi_checked, **alpm_stats,
            },
            "timings": timings, "failures": failures, "preexisting": preexisting,
        }
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            u = report["universe"]
            print(f"[{'PASS' if report['ok'] else 'FAIL'}] world-sim ({report['channel']}/{args.arch}, {report['mode']}) in {timings['total_s']:.2f}s — {u['total_packages']} pkgs ({u['omarchy_packages']} omarchy, {u['shadowed_packages']} shadowed, {u['installs_simulated']} installs, {u['upgrades_simulated']} -Syu, {u['rebuild_abi_checked']} .BUILDINFO)")
            fstr = f"fetch={timings['fetch_live_s']:.2f}s " if "fetch_live_s" in timings else ""
            print(f"  timings: {fstr}load={timings['load_dbs_s']:.2f}s A={timings['gate_a_dep_closure_s']:.3f}s B={timings['gate_b_alpm_s']:.2f}s C={timings['gate_c_rebuild_abi_s']:.2f}s D={timings['gate_d_lockstep_s']:.3f}s E_wait={timings['gate_e_wait_s']:.2f}s")
            for f in failures:
                print(f"  FAIL [{f['gate']}] {f['detail']}")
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
    p.add_argument("--pkgbuilds-dir")
    p.add_argument("--pkg-dir")
    p.add_argument("--pkg-base-url")
    p.add_argument("--cache-dir")
    p.add_argument("--inspect-pkg", action="append")
    p.add_argument("--skip-files", action="store_true")
    p.add_argument("--skip-rebuild-abi", action="store_true")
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
