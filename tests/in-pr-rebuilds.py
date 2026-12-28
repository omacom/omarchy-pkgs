#!/usr/bin/env python3
"""Verify rebuild_in_pr packages stay aligned with their local trigger recipes."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_sync_rebuilds():
    loader = importlib.machinery.SourceFileLoader("sync_rebuilds_mod", str(ROOT / "bin" / "sync-rebuilds"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    loader.exec_module(mod)
    return mod


MOD = _load_sync_rebuilds()


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-c", "safe.directory=*", *args], cwd=repo, capture_output=True, text=True, check=False)


def _git_pkgbuild_version(repo: Path, rev: str, pkg: str, arch: str) -> str | None:
    rel = f"pkgbuilds/{pkg}/PKGBUILD"
    probe = _git(repo, "ls-tree", "--name-only", rev, "--", rel)
    if probe.returncode != 0:
        raise RuntimeError(f"git ls-tree failed for {rev}:{rel}: {probe.stderr.strip()}")
    if not probe.stdout.strip():
        return None
    proc = _git(repo, "show", f"{rev}:{rel}")
    if proc.returncode != 0:
        raise RuntimeError(f"git show failed for {rev}:{rel}: {proc.stderr.strip()}")
    with tempfile.TemporaryDirectory(prefix="in-pr-base-") as td:
        pdir = Path(td) / pkg
        pdir.mkdir()
        (pdir / "PKGBUILD").write_text(proc.stdout, encoding="utf-8")
        fields = MOD.read_pkgbuild_fields(pdir, arch)
        return MOD.format_carried_version(fields) if fields else None


def check_in_pr_rebuilds(root: Path, *, base_rev: str = "") -> list[str]:
    pkgbuilds_dir = root / "pkgbuilds"
    if not pkgbuilds_dir.is_dir():
        return [f"missing pkgbuilds directory: {pkgbuilds_dir}"]
    if base_rev:
        chk = _git(root, "rev-parse", "--verify", f"{base_rev}^{{commit}}")
        if chk.returncode != 0:
            return [f"cannot resolve BASE revision {base_rev!r}: {chk.stderr.strip()}"]

    errors: list[str] = []
    for meta_path in sorted(pkgbuilds_dir.glob("*/.omarchy/package.json")):
        pkg_dir = meta_path.parent.parent
        pkg = pkg_dir.name
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"{pkg}: unreadable metadata: {exc}")
            continue
        if not isinstance(meta, dict) or meta.get("rebuild_in_pr") is not True:
            continue

        triggers = [t for t in (meta.get("rebuild_on") or []) if isinstance(t, str) and t]
        if not triggers:
            errors.append(f"{pkg}: rebuild_in_pr requires non-empty rebuild_on")
            continue
        arches = [a for a in MOD.VALID_ARCHES if MOD.package_supports_arch(pkg_dir, a)]
        if not arches:
            errors.append(f"{pkg}: no supported architectures in CI_ARCHES")
            continue
        recorded = MOD.normalize_recorded(meta.get("rebuilt_against"))

        for arch in arches:
            arch_rec = recorded.get(arch, {})
            trigger_moved = False
            for trig in triggers:
                if not (pkgbuilds_dir / trig / "PKGBUILD").is_file():
                    errors.append(f"{pkg} ({arch}): rebuild_in_pr trigger {trig!r} is not a local recipe under pkgbuilds/")
                    continue
                is_carried, carried_ver = MOD.resolve_carried_trigger(pkgbuilds_dir, arch, trig)
                if not is_carried or not carried_ver:
                    errors.append(f"{pkg} ({arch}): could not resolve local version for trigger {trig!r}")
                    continue
                if arch_rec.get(trig) != carried_ver:
                    errors.append(f"{pkg} ({arch}): rebuilt_against.{arch}.{trig} is {arch_rec.get(trig)!r}, expected {carried_ver!r}. Run: bin/sync-rebuilds --in-pr")
                if base_rev:
                    base_trig = _git_pkgbuild_version(root, base_rev, trig, arch)
                    if base_trig is not None and MOD.vercmp(carried_ver, base_trig) != 0:
                        trigger_moved = True
            if base_rev and trigger_moved:
                cur_fields = MOD.read_pkgbuild_fields(pkg_dir, arch)
                cur_ver = MOD.format_carried_version(cur_fields) if cur_fields else None
                base_ver = _git_pkgbuild_version(root, base_rev, pkg, arch)
                if not cur_ver or (base_ver is not None and MOD.vercmp(cur_ver, base_ver) <= 0):
                    errors.append(f"{pkg} ({arch}): upstream trigger moved vs {base_rev}, but {pkg} version did not advance ({base_ver!r} -> {cur_ver!r}). Run: bin/sync-rebuilds --in-pr")
    return errors


def _write_pkg(repo: Path, name: str, pkgbuild: str, meta: dict) -> None:
    d = repo / "pkgbuilds" / name
    (d / ".omarchy").mkdir(parents=True, exist_ok=True)
    (d / "PKGBUILD").write_text(pkgbuild, encoding="utf-8")
    (d / ".omarchy" / "package.json").write_text(json.dumps(meta) + "\n", encoding="utf-8")


class InPrRebuildsTests(unittest.TestCase):
    def test_real_repo_in_pr_rebuilds(self) -> None:
        dtbs_meta = json.loads((ROOT / "pkgbuilds/linux-omarchy-dtbs/.omarchy/package.json").read_text(encoding="utf-8"))
        efi_meta = json.loads((ROOT / "pkgbuilds/linux-omarchy-efi-signed/.omarchy/package.json").read_text(encoding="utf-8"))
        self.assertIs(dtbs_meta.get("rebuild_in_pr"), True)
        self.assertIs(efi_meta.get("rebuild_in_pr"), True)
        self.assertNotIn("review", efi_meta)
        errors = check_in_pr_rebuilds(ROOT, base_rev=os.environ.get("BASE", ""))
        self.assertEqual(errors, [], "\n".join(errors))

    def test_detects_stale_rebuilt_against_and_unbumped_pkgrel_vs_base(self) -> None:
        with tempfile.TemporaryDirectory(prefix="in-pr-test-") as td:
            repo = Path(td)
            env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
            _write_pkg(repo, "kern", "pkgbase=kern\npkgname=(kern)\npkgver=7.3.8\npkgrel=18\narch=(aarch64)\n", {"source": "local"})
            _write_pkg(repo, "efi", "pkgname=efi\npkgver=7.3\npkgrel=24\narch=(aarch64)\n",
                       {"source": "local", "rebuild_on": ["kern"], "rebuild_in_pr": True, "rebuilt_against": {"aarch64": {"kern": "7.3.8-18"}}})
            for cmd in (["git", "init", "-q", "-b", "master"], ["git", "add", "."], ["git", "commit", "-qm", "base"]):
                subprocess.run(cmd, cwd=repo, env=env, check=True)
            base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
            self.assertEqual(check_in_pr_rebuilds(repo, base_rev=base_sha), [])

            _write_pkg(repo, "kern", "pkgbase=kern\npkgname=(kern)\npkgver=7.3.8\npkgrel=19\narch=(aarch64)\n", {"source": "local"})
            errs = check_in_pr_rebuilds(repo, base_rev=base_sha)
            self.assertTrue(any("rebuilt_against.aarch64.kern" in e for e in errs), errs)
            self.assertTrue(any("did not advance" in e for e in errs), errs)

            _write_pkg(repo, "efi", "pkgname=efi\npkgver=7.3\npkgrel=24\narch=(aarch64)\n",
                       {"source": "local", "rebuild_on": ["kern"], "rebuild_in_pr": True, "rebuilt_against": {"aarch64": {"kern": "7.3.8-19"}}})
            errs2 = check_in_pr_rebuilds(repo, base_rev=base_sha)
            self.assertEqual(len(errs2), 1, errs2)
            self.assertIn("did not advance", errs2[0])

            _write_pkg(repo, "efi", "pkgname=efi\npkgver=7.3\npkgrel=25\narch=(aarch64)\n",
                       {"source": "local", "rebuild_on": ["kern"], "rebuild_in_pr": True, "rebuilt_against": {"aarch64": {"kern": "7.3.8-19"}}})
            _write_pkg(repo, "brand-new", "pkgname=brand-new\npkgver=1.0\npkgrel=1\narch=(aarch64)\n",
                       {"source": "local", "rebuild_on": ["kern"], "rebuild_in_pr": True, "rebuilt_against": {"aarch64": {"kern": "7.3.8-19"}}})
            self.assertEqual(check_in_pr_rebuilds(repo, base_rev=base_sha), [])

            _write_pkg(repo, "efi", "pkgname=efi\npkgver=7.3\npkgrel=25\narch=(aarch64)\n",
                       {"source": "local", "rebuild_on": ["qt6-base"], "rebuild_in_pr": True, "rebuilt_against": {"aarch64": {"qt6-base": "6.9.0-1"}}})
            self.assertTrue(any("not a local recipe" in e for e in check_in_pr_rebuilds(repo)))


if __name__ == "__main__":
    unittest.main()
