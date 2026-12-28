#!/usr/bin/env python3
"""Tests for the single-source signing target definition in helpers/signing-targets.json."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parent.parent
TARGETS_PATH = ROOT / "helpers" / "signing-targets.json"
sys.path.insert(0, str(ROOT / "helpers"))


def load_script_module(name: str, rel_path: str):
    path = ROOT / rel_path
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class SigningTargetsTest(unittest.TestCase):
    def test_signing_targets_json_matches_owners(self) -> None:
        self.assertTrue(TARGETS_PATH.is_file(), f"missing {TARGETS_PATH}")
        data = json.loads(TARGETS_PATH.read_text(encoding="utf-8"))
        owners = {
            e["dir"]: set(e.get("arches", []))
            for e in json.loads((ROOT / "release" / "owners.json").read_text(encoding="utf-8"))["dirs"]
        }
        for entry in data["efi"]:
            pkg, arch = entry["package"], entry["arch"]
            self.assertIn(pkg, owners, f"EFI package {pkg!r} missing from release/owners.json")
            self.assertIn(arch, owners[pkg], f"EFI package {pkg!r} lacks arch {arch!r} in release/owners.json")
        for pkg in data["aarch64_efi_chain"]:
            self.assertIn(pkg, owners, f"aarch64_efi_chain package {pkg!r} missing from release/owners.json")
            self.assertIn("aarch64", owners[pkg], f"aarch64_efi_chain package {pkg!r} lacks aarch64 in release/owners.json")
        for entry in data["modules"]:
            pkg, arch, kdir = entry["package"], entry["arch"], entry["kernel_dir"]
            self.assertIn(pkg, owners, f"module package {pkg!r} missing from release/owners.json")
            self.assertIn(arch, owners[pkg], f"module package {pkg!r} lacks arch {arch!r} in release/owners.json")
            self.assertIn(kdir, owners, f"kernel_dir {kdir!r} missing from release/owners.json")
            self.assertIn(arch, owners[kdir], f"kernel_dir {kdir!r} lacks arch {arch!r} in release/owners.json")

    def test_python_consumers_match_single_source(self) -> None:
        import pkg_sign_common

        efi_targets, module_targets = pkg_sign_common.load_signing_targets()
        efi_mod = load_script_module("efi_sign_pkg_parity", "bin/efi-sign-pkg")
        mod_mod = load_script_module("module_sign_pkg_parity", "bin/module-sign-pkg")
        shadow_mod = load_script_module("shadow_release_parity", "bin/shadow-release")

        self.assertEqual(
            {k: pat.pattern for k, pat in efi_mod.EFI_SIGN_TARGETS.items()},
            {k: pat.pattern for k, pat in efi_targets.items()},
        )
        self.assertEqual(efi_mod.SUPPORTED_PACKAGES, frozenset(p for p, _ in efi_targets))
        self.assertEqual(mod_mod.MODULE_SIGN_TARGETS, module_targets)
        self.assertEqual(shadow_mod.EFI_TARGETS, frozenset(efi_targets))
        self.assertEqual(shadow_mod.MODULE_TARGETS, frozenset(module_targets))

    def test_loader_rejects_invalid_input(self) -> None:
        import pkg_sign_common

        valid = json.loads(TARGETS_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="signing-targets-") as td:
            root = Path(td)
            with self.assertRaisesRegex(pkg_sign_common.VerifyError, "failed to load signing targets"):
                pkg_sign_common.load_signing_targets(root / "missing.json")

            bad_json = root / "bad.json"
            bad_json.write_text("{not json", encoding="utf-8")
            with self.assertRaisesRegex(pkg_sign_common.VerifyError, "failed to load signing targets"):
                pkg_sign_common.load_signing_targets(bad_json)

            cases = [
                {**valid, "efi": []},
                {**valid, "efi": [valid["efi"][0], valid["efi"][0]]},
                {**valid, "efi": [{**valid["efi"][0], "path_re": "[unclosed"}]},
                {**valid, "efi": [{"package": "x", "arch": "x86_64"}]},
                {**valid, "aarch64_efi_chain": []},
                {**valid, "aarch64_efi_chain": ["a", "a"]},
                {**valid, "modules": []},
                {**valid, "modules": [valid["modules"][0], valid["modules"][0]]},
                {**valid, "modules": [{"package": "x", "arch": "x86_64", "kernel_dir": "k"}]},
            ]
            for idx, payload in enumerate(cases):
                p = root / f"case-{idx}.json"
                p.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(pkg_sign_common.VerifyError, msg=f"case {idx} should fail"):
                    pkg_sign_common.load_signing_targets(p)

    def test_publish_static_uploads_match_signing_targets(self) -> None:
        raw = json.loads(TARGETS_PATH.read_text(encoding="utf-8"))
        pub = yaml.safe_load((ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8"))
        pub_steps = pub["jobs"]["publish"]["steps"]
        efi_uploads = {
            (s["with"]["dir"], s["with"]["arch"])
            for s in pub_steps
            if str(s.get("name", "")).startswith("Upload EFI-signed ")
        }
        mod_uploads = {
            (s["with"]["dir"], s["with"]["arch"])
            for s in pub_steps
            if str(s.get("name", "")).startswith("Upload module-signed ")
        }
        self.assertEqual(efi_uploads, {(e["package"], e["arch"]) for e in raw["efi"]})
        self.assertEqual(mod_uploads, {(e["package"], e["arch"]) for e in raw["modules"]})

    def test_publish_changes_computes_has_efi_and_has_modules(self) -> None:
        pub = yaml.safe_load((ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8"))
        list_script = next(s["run"] for s in pub["jobs"]["changes"]["steps"] if s.get("id") == "list")

        with tempfile.TemporaryDirectory(prefix="pub-changes-") as td:
            repo = Path(td) / "repo"
            (repo / "bin").mkdir(parents=True)
            (repo / "helpers").mkdir(parents=True)
            shutil.copy2(TARGETS_PATH, repo / "helpers" / "signing-targets.json")

            for pkg in ("linux-omarchy", "fwupd-efi-omarchy-signed", "linux-omarchy-eevdf-modules", "zed"):
                (repo / "pkgbuilds" / pkg).mkdir(parents=True)
                (repo / "pkgbuilds" / pkg / "PKGBUILD").write_text(f"pkgname={pkg}\npkgver=1\npkgrel=1\n")

            git_env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@t",
            }
            subprocess.run(["git", "init", "-q", "-b", "master"], cwd=repo, env=git_env, check=True)
            subprocess.run(["git", "add", "."], cwd=repo, env=git_env, check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=git_env, check=True)
            sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            (repo / "bin" / "build-matrix").write_text(
                "#!/bin/bash\nset -euo pipefail\nread -r pkg\n"
                "jq -nc --arg p \"$pkg\" '{include:[{package:$p, arch:\"x86_64\", channels:\"edge\", publish_arches:\"x86_64\", runner:\"[\\\"ubuntu-latest\\\"]\"}]}'\n"
            )
            (repo / "bin" / "build-matrix").chmod(0o755)
            (repo / "bin" / "build").write_text("#!/bin/bash\necho \"==> Plan complete: Packages that would build: pkg\"\n")
            (repo / "bin" / "build").chmod(0o755)
            (repo / "bin" / "shadow-release").write_text("#!/bin/bash\nexit 0\n")
            (repo / "bin" / "shadow-release").chmod(0o755)
            (repo / "helpers" / "find-package-artifact").write_text("#!/bin/bash\nexit 0\n")
            (repo / "helpers" / "find-package-artifact").chmod(0o755)

            stubs = Path(td) / "stubs"
            stubs.mkdir()
            (stubs / "curl").write_text("#!/bin/bash\nprintf '{\"artifacts\":[]}'\n")
            (stubs / "curl").chmod(0o755)

            def run_case(name: str, pkg: str, event: str = "push") -> tuple[int, dict[str, str], str]:
                gh_out = Path(td) / f"out-{name}"
                gh_sum = Path(td) / f"sum-{name}"
                gh_out.write_text("")
                gh_sum.write_text("")
                env = {
                    **os.environ,
                    "PATH": f"{stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "GH_TOKEN": "tok",
                    "GITHUB_EVENT_NAME": event,
                    "GITHUB_REPOSITORY": "omacom/omarchy-pkgs",
                    "GITHUB_SHA": sha,
                    "GITHUB_RUN_ID": "99",
                    "GITHUB_OUTPUT": str(gh_out),
                    "GITHUB_STEP_SUMMARY": str(gh_sum),
                    "INPUT_PACKAGES": pkg,
                    "BEFORE_SHA": sha,
                }
                proc = subprocess.run(["bash", "-c", list_script], cwd=repo, env=env, text=True, capture_output=True)
                parsed = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines() if "=" in line)
                return proc.returncode, parsed, proc.stderr

            rc, out, err = run_case("efi_push", "linux-omarchy", "push")
            self.assertEqual(rc, 0, err)
            self.assertEqual((out.get("has_efi"), out.get("has_modules"), out.get("efi_count"), out.get("rebuild_count")), ("true", "false", "1", "0"))

            rc, out, err = run_case("efi_dispatch", "fwupd-efi-omarchy-signed", "workflow_dispatch")
            self.assertEqual(rc, 0, err)
            self.assertEqual((out.get("has_efi"), out.get("has_modules"), out.get("efi_count")), ("true", "false", "0"))

            rc, out, err = run_case("mod_push", "linux-omarchy-eevdf-modules", "push")
            self.assertEqual(rc, 0, err)
            self.assertEqual((out.get("has_efi"), out.get("has_modules"), out.get("module_count"), out.get("rebuild_count")), ("false", "true", "1", "0"))

            rc, out, err = run_case("normal_push", "zed", "push")
            self.assertEqual(rc, 0, err)
            self.assertEqual((out.get("has_efi"), out.get("has_modules"), out.get("rebuild_count")), ("false", "false", "1"))

            (repo / "helpers" / "signing-targets.json").unlink()
            rc, out, err = run_case("missing_targets", "zed", "push")
            self.assertNotEqual(rc, 0)
            self.assertIn("signing-targets.json", err)
            self.assertNotIn("has_efi", out)
            self.assertNotIn("has_modules", out)
            self.assertNotIn("rebuild", out)

    def test_build_pr_merges_base_and_head_signing_targets_additively(self) -> None:
        bpr = yaml.safe_load((ROOT / ".github" / "workflows" / "build-pr.yml").read_text(encoding="utf-8"))
        list_script = next(s["run"] for s in bpr["jobs"]["changes"]["steps"] if s.get("id") == "list")
        marker = "signing_targets=$(jq -nc --argjson base \"$base_targets\" --argjson head \"$head_targets\" '"
        self.assertIn(marker, list_script)
        jq_expr = list_script.split(marker, 1)[1].split("')", 1)[0]

        base = {
            "efi": [{"package": "linux-omarchy", "arch": "x86_64", "path_re": "^a$"}],
            "modules": [{"package": "linux-omarchy-modules", "arch": "x86_64", "kernel_dir": "linux-omarchy"}],
        }
        head = {
            "efi": [{"package": "linux-omarchy", "arch": "x86_64", "path_re": "^tampered$"}],
            "modules": [
                {"package": "linux-omarchy-new-modules", "arch": "x86_64", "kernel_dir": "linux-omarchy-new"},
            ],
        }
        proc = subprocess.run(
            ["jq", "-nc", "--argjson", "base", json.dumps(base), "--argjson", "head", json.dumps(head), jq_expr],
            text=True,
            capture_output=True,
            check=True,
        )
        merged = json.loads(proc.stdout)
        self.assertEqual(merged["efi"], base["efi"])
        self.assertEqual(
            [(m["package"], m["kernel_dir"]) for m in merged["modules"]],
            [("linux-omarchy-modules", "linux-omarchy"), ("linux-omarchy-new-modules", "linux-omarchy-new")],
        )
        self.assertIn("git cat-file -e \"$PR_HEAD_SHA:helpers/signing-targets.json\"", list_script)

        bm_overlay = next(
            s["run"]
            for s in bpr["jobs"]["build-modules"]["steps"]
            if s.get("name") == "Overlay the PR's package directories onto base tooling"
        )
        bm_marker = "jq -n --argjson base \"$base_targets\" --argjson head \"$head_targets\" '"
        self.assertIn(bm_marker, bm_overlay)
        bm_jq = bm_overlay.split(bm_marker, 1)[1].split("' > helpers/signing-targets.json.tmp", 1)[0]
        full_base = json.loads(TARGETS_PATH.read_text(encoding="utf-8"))
        full_head = {
            **full_base,
            "modules": full_base["modules"] + [{
                "package": "linux-omarchy-new-modules",
                "arch": "x86_64",
                "kernel_dir": "linux-omarchy-new",
                "kernel_pkg": "linux-omarchy-new",
                "headers_pkg": "linux-omarchy-new-headers",
            }],
        }
        bm_proc = subprocess.run(
            ["jq", "-n", "--argjson", "base", json.dumps(full_base), "--argjson", "head", json.dumps(full_head), bm_jq],
            text=True,
            capture_output=True,
            check=True,
        )
        import pkg_sign_common
        with tempfile.TemporaryDirectory(prefix="bm-merge-") as td:
            merged_path = Path(td) / "signing-targets.json"
            merged_path.write_text(bm_proc.stdout, encoding="utf-8")
            _, merged_mods = pkg_sign_common.load_signing_targets(merged_path)
            self.assertIn(("linux-omarchy-new-modules", "x86_64"), merged_mods)
            self.assertEqual(merged_mods[("linux-omarchy-new-modules", "x86_64")]["headers_pkg"], "linux-omarchy-new-headers")


if __name__ == "__main__":
    unittest.main()
