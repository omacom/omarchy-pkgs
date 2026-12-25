#!/usr/bin/env python3
"""Unit tests for helpers/pr-build-groups.py (plan + stage)."""

from __future__ import annotations

import json
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

HELPER = Path(__file__).resolve().parent.parent / "helpers" / "pr-build-groups.py"
NS_RUNNER = '["namespace-profile-arm64-linux-apple-12x32"]'
UB_RUNNER = '["ubuntu-24.04-arm"]'


def _write_pkg(root: Path, pkg: str, meta: dict) -> None:
    d = root / "pkgbuilds" / pkg
    (d / ".omarchy").mkdir(parents=True, exist_ok=True)
    (d / "PKGBUILD").write_text(f"pkgname={pkg}\npkgver=1.0\npkgrel=1\narch=(aarch64)\n", encoding="utf-8")
    (d / ".omarchy" / "package.json").write_text(json.dumps(meta) + "\n", encoding="utf-8")


def _entry(pkg: str, runner: str = NS_RUNNER, builder_arch: str = "aarch64", channels: str = "edge") -> dict:
    return {"package": pkg, "arch": "aarch64", "channels": channels, "publish_arches": "aarch64", "runner": runner, "builder_arch": builder_arch}


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(HELPER), *args], capture_output=True, text=True, check=False)


class PrBuildGroupsTests(unittest.TestCase):
    def test_plan_groups_chain_selects_dedicated_runner_and_invalidates_partial_reuse(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pr-groups-plan-") as td:
            repo = Path(td)
            _write_pkg(repo, "linux-omarchy-aarch64", {"source": "local"})
            _write_pkg(repo, "systemd-stub-omarchy", {"source": "local"})
            _write_pkg(repo, "linux-omarchy-dtbs", {"source": "local", "rebuild_on": ["linux-omarchy-aarch64"], "rebuild_in_pr": True})
            _write_pkg(repo, "linux-omarchy-efi-signed", {"source": "local", "rebuild_on": ["linux-omarchy-aarch64", "linux-omarchy-dtbs", "systemd-stub-omarchy"], "rebuild_in_pr": True})
            _write_pkg(repo, "unrelated", {"source": "local"})

            matrix = {"include": [
                _entry("linux-omarchy-efi-signed"), _entry("systemd-stub-omarchy", UB_RUNNER),
                _entry("linux-omarchy-dtbs"), _entry("linux-omarchy-aarch64"), _entry("unrelated", UB_RUNNER),
            ]}
            reused = {"linux-omarchy-dtbs:aarch64": "https://example.invalid/dtbs.zip", "unrelated:aarch64": "https://example.invalid/u.zip"}
            proc = _run("plan", "--pkgbuilds", str(repo / "pkgbuilds"), "--matrix-json", json.dumps(matrix), "--reused-json", json.dumps(reused))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)

            self.assertEqual(len(out["build_matrix"]["include"]), 1)
            grp = out["build_matrix"]["include"][0]
            self.assertEqual(grp["packages"], "linux-omarchy-aarch64 linux-omarchy-dtbs linux-omarchy-efi-signed systemd-stub-omarchy")
            self.assertEqual(grp["runner"], NS_RUNNER)
            self.assertEqual(out["reused"], ["unrelated:aarch64"])
            sim_by_pkg = {e["package"]: e for e in out["sim_matrix"]["include"]}
            self.assertEqual(sim_by_pkg["unrelated"].get("download_url"), "https://example.invalid/u.zip")
            for p in ("linux-omarchy-aarch64", "linux-omarchy-dtbs", "linux-omarchy-efi-signed", "systemd-stub-omarchy"):
                self.assertNotIn("download_url", sim_by_pkg[p])

            reused_all = {f"{e['package']}:aarch64": f"https://example.invalid/{e['package']}.zip" for e in matrix["include"]}
            proc2 = _run("plan", "--pkgbuilds", str(repo / "pkgbuilds"), "--matrix-json", json.dumps(matrix), "--reused-json", json.dumps(reused_all))
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            out2 = json.loads(proc2.stdout)
            self.assertEqual(out2["build_matrix"]["include"], [])
            self.assertEqual(len(out2["reused"]), 5)
            for e in out2["sim_matrix"]["include"]:
                self.assertEqual(e.get("download_url"), f"https://example.invalid/{e['package']}.zip")

    def test_plan_fails_on_mismatch_or_gt4(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pr-groups-err-") as td:
            repo = Path(td)
            _write_pkg(repo, "a", {"source": "local"})
            _write_pkg(repo, "b", {"source": "local", "rebuild_on": ["a"], "rebuild_in_pr": True})
            r1 = _run("plan", "--pkgbuilds", str(repo / "pkgbuilds"), "--matrix-json", json.dumps({"include": [_entry("a"), _entry("b", builder_arch="x86_64")]}))
            self.assertNotEqual(r1.returncode, 0)
            self.assertIn("builder_arch", r1.stderr)
            r2 = _run("plan", "--pkgbuilds", str(repo / "pkgbuilds"), "--matrix-json", json.dumps({"include": [_entry("a"), _entry("b", channels="edge stable")]}))
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("channels", r2.stderr)
            for name, prev in [("c", "b"), ("d", "c"), ("e", "d")]:
                _write_pkg(repo, name, {"source": "local", "rebuild_on": [prev], "rebuild_in_pr": True})
            r3 = _run("plan", "--pkgbuilds", str(repo / "pkgbuilds"), "--matrix-json", json.dumps({"include": [_entry(p) for p in "abcde"]}))
            self.assertNotEqual(r3.returncode, 0)
            self.assertIn("max 4", r3.stderr)

    def test_stage_reads_by_package_manifests_and_handles_partial_skip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pr-groups-stage-") as td:
            repo = Path(td)
            for p in ("kern", "dtbs", "efi"):
                _write_pkg(repo, p, {"source": "local"})
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-qm", "init"], cwd=repo, check=True)

            out_dir, by_pkg = repo / "build-output/edge/aarch64", repo / "build-result/by-package"
            out_dir.mkdir(parents=True)
            by_pkg.mkdir(parents=True)
            files = {
                "kern": ["linux-omarchy-7.3.8-19-aarch64.pkg.tar.zst", "linux-omarchy-headers-7.3.8-19-aarch64.pkg.tar.zst"],
                "dtbs": ["linux-omarchy-dtbs-7.3-177-aarch64.pkg.tar.zst"],
                "efi": ["linux-omarchy-efi-signed-7.3-25-aarch64.pkg.tar.zst"],
            }
            for pkg, names in files.items():
                (by_pkg / pkg).write_text("\n".join(names) + "\n", encoding="utf-8")
                for n in names:
                    (out_dir / n).write_bytes(b"zst-" + n.encode())

            gh_out, stage_dir = repo / "gh_out.txt", repo / "staged"
            proc = _run("stage", "--repo", str(repo), "--arch", "aarch64", "--packages", "kern dtbs efi",
                        "--output-dir", str(out_dir), "--result-dir", str(repo / "build-result"),
                        "--stage-dir", str(stage_dir), "--github-output", str(gh_out))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            kv = dict(l.split("=", 1) for l in gh_out.read_text(encoding="utf-8").splitlines())
            self.assertEqual((kv["count"], kv["p1_dir"], kv["p2_dir"], kv["p3_dir"]), ("3", "kern", "dtbs", "efi"))
            self.assertEqual(sorted(p.name for p in Path(kv["p1_path"]).iterdir()), files["kern"])
            with tarfile.open(kv["p3_tar"], "r") as tf:
                self.assertEqual(tf.getnames(), files["efi"])

            (by_pkg / "kern").unlink()
            gh_out2 = repo / "gh_out2.txt"
            proc2 = _run("stage", "--repo", str(repo), "--arch", "aarch64", "--packages", "kern dtbs efi",
                         "--output-dir", str(out_dir), "--result-dir", str(repo / "build-result"),
                         "--stage-dir", str(stage_dir), "--github-output", str(gh_out2))
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            kv2 = dict(l.split("=", 1) for l in gh_out2.read_text(encoding="utf-8").splitlines())
            self.assertEqual((kv2["count"], kv2["p1_dir"], kv2["p2_dir"]), ("2", "dtbs", "efi"))

            (out_dir / files["efi"][0]).unlink()
            proc3 = _run("stage", "--repo", str(repo), "--arch", "aarch64", "--packages", "kern dtbs efi",
                         "--output-dir", str(out_dir), "--result-dir", str(repo / "build-result"), "--stage-dir", str(stage_dir))
            self.assertNotEqual(proc3.returncode, 0)
            self.assertIn("missing file", proc3.stderr)


if __name__ == "__main__":
    unittest.main()
