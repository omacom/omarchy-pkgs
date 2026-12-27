#!/usr/bin/env python3
"""Verify build-pr.yml and publish.yml do not reuse artifacts near expiry.

Reproduces the PR #2960 failure where changes selected a 7-day-old artifact
12 seconds before expires_at and simulate failed with HTTP 410 Gone.
"""
import datetime as dt
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def iso_utc(delta_seconds: int) -> str:
    ts = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=delta_seconds)
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def step_run(workflow: str, job: str, step_id: str) -> str:
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))
    for step in doc["jobs"][job]["steps"]:
        if step.get("id") == step_id:
            return step["run"]
    raise AssertionError(f"Missing step {step_id!r} in {workflow}:{job}")


class ArtifactReuseExpiryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="artifact-reuse-expiry-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "t@e",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "t@e",
        }
        subprocess.run(["git", "init", "-q"], cwd=self.repo, env=self.git_env, check=True)
        (self.repo / "helpers").mkdir()
        shutil.copy2(ROOT / "helpers" / "signing-targets.json", self.repo / "helpers" / "signing-targets.json")
        shutil.copy2(ROOT / "helpers" / "pr-build-groups.py", self.repo / "helpers" / "pr-build-groups.py")
        (self.repo / "bin").mkdir()
        (self.repo / "pkgbuilds" / "triforce-lv2" / ".omarchy").mkdir(parents=True)
        (self.repo / "pkgbuilds" / "triforce-lv2" / "PKGBUILD").write_text("pkgver=0.3.2\npkgrel=2\n")
        (self.repo / "pkgbuilds" / "triforce-lv2" / ".omarchy" / "package.json").write_text('{"source":"local"}\n')
        (self.repo / "pkgbuilds" / "linux-omarchy-efi-signed" / ".omarchy").mkdir(parents=True)
        (self.repo / "pkgbuilds" / "linux-omarchy-efi-signed" / "PKGBUILD").write_text("pkgver=7.3.1\npkgrel=1\n")
        (self.repo / "pkgbuilds" / "linux-omarchy-efi-signed" / ".omarchy" / "package.json").write_text('{"source":"local"}\n')
        subprocess.run(["git", "add", "."], cwd=self.repo, env=self.git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=self.repo, env=self.git_env, check=True)
        self.base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        (self.repo / "pkgbuilds" / "triforce-lv2" / "PKGBUILD").write_text("pkgver=0.4.0\npkgrel=1\n")
        (self.repo / "pkgbuilds" / "linux-omarchy-efi-signed" / "PKGBUILD").write_text("pkgver=7.3.2\npkgrel=1\n")
        subprocess.run(["git", "add", "."], cwd=self.repo, env=self.git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "bump"], cwd=self.repo, env=self.git_env, check=True)
        self.head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        self.bb = self.repo / "bin" / "build"
        self.bb.write_text('#!/bin/bash\necho "==> Plan complete. Packages that would build: ${@: -1}"\n')
        self.bb.chmod(0o755)
        self.bm = self.repo / "bin" / "build-matrix"
        self.stubs = self.tmp / "stubs"
        self.stubs.mkdir()

    def _run_build_pr_changes(self, pkg: str, arch: str, art_expires: str, idx_expires: str | None = None) -> tuple[str, str]:
        self.bm.write_text(
            "#!/bin/bash\ncat >/dev/null\n"
            f"""echo '{{"include":[{{"package":"{pkg}","arch":"{arch}","channels":"edge","publish_arches":"{arch}","runner":"[\\"ubuntu-24.04-arm\\"]","builder_arch":"{arch}"}}]}}'\n"""
        )
        self.bm.chmod(0o755)
        gh = self.stubs / "gh"
        gh.write_text(f"#!/bin/bash\necho pkgbuilds/{pkg}/PKGBUILD\n")
        gh.chmod(0o755)
        idx_exp = idx_expires or art_expires
        curl = self.stubs / "curl"
        curl.write_text(
            "#!/bin/bash\n"
            'url="${@: -1}"\n'
            'if [[ "$url" == *"/actions/runs/7001/artifacts"* ]]; then\n'
            '  idx="${url#*name=}"; idx="${idx%%&*}"\n'
            f"""  printf '{{"artifacts":[{{"name":"%s","expired":false,"expires_at":"{idx_exp}"}}]}}' "$idx"\n"""
            'elif [[ "$url" == *"/actions/runs/7001" ]]; then\n'
            """  printf '{"status":"completed","conclusion":"success","event":"pull_request","path":".github/workflows/build-pr.yml"}'\n"""
            "else\n"
            f"""  printf '{{"artifacts":[{{"expired":false,"created_at":"2026-12-19T06:28:07Z","expires_at":"{art_expires}","archive_download_url":"https://example.invalid/art.zip","workflow_run":{{"id":7001,"head_sha":"%s"}}}}]}}' "$PR_HEAD_SHA"\n"""
            "fi\n"
        )
        curl.chmod(0o755)
        gh_out = self.tmp / f"bpr-out-{pkg}-{abs(hash((art_expires, idx_expires)))}"
        gh_sum = self.tmp / f"bpr-sum-{pkg}-{abs(hash((art_expires, idx_expires)))}"
        gh_out.write_text("")
        gh_sum.write_text("")
        env = {
            **os.environ,
            "PATH": f"{self.stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REPOSITORY": "omacom/omarchy-pkgs",
            "GITHUB_RUN_ID": "9999",
            "GITHUB_OUTPUT": str(gh_out),
            "GITHUB_STEP_SUMMARY": str(gh_sum),
            "GH_TOKEN": "test-token",
            "INPUT_PACKAGES": "",
            "PR_NUMBER": "2960",
            "PR_BASE_SHA": self.base_sha,
            "PR_HEAD_SHA": self.head_sha,
        }
        r = subprocess.run(["bash", "-c", step_run("build-pr.yml", "changes", "list")], cwd=self.repo, env=env, text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, f"stderr:\n{r.stderr}\nstdout:\n{r.stdout}")
        return gh_out.read_text(), gh_sum.read_text()

    def _run_publish_changes(self, pkg: str, art_expires: str, *, event: str = "workflow_dispatch", already_on_edge: bool = False) -> tuple[str, str]:
        self.bm.write_text(
            "#!/bin/bash\ncat >/dev/null\n"
            f"""echo '{{"include":[{{"package":"{pkg}","arch":"aarch64","channels":"edge","publish_arches":"aarch64","runner":"[\\"ubuntu-24.04-arm\\"]","builder_arch":"aarch64"}}]}}'\n"""
        )
        self.bm.chmod(0o755)
        if already_on_edge:
            self.bb.write_text('#!/bin/bash\necho "==> Plan complete. Packages that would build: "\n')
        else:
            self.bb.write_text('#!/bin/bash\necho "==> Plan complete. Packages that would build: ${@: -1}"\n')
        self.bb.chmod(0o755)
        curl = self.stubs / "curl"
        curl.write_text(
            "#!/bin/bash\n"
            f"""printf '{{"artifacts":[{{"expired":false,"created_at":"2026-12-19T06:28:07Z","expires_at":"{art_expires}","workflow_run":{{"id":7001}}}}]}}'\n"""
        )
        curl.chmod(0o755)
        gh_out = self.tmp / f"pub-out-{pkg}-{abs(hash((art_expires, event, already_on_edge)))}"
        gh_sum = self.tmp / f"pub-sum-{pkg}-{abs(hash((art_expires, event, already_on_edge)))}"
        gh_out.write_text("")
        gh_sum.write_text("")
        env = {
            **os.environ,
            "PATH": f"{self.stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "GITHUB_EVENT_NAME": event,
            "GITHUB_REPOSITORY": "omacom/omarchy-pkgs",
            "GITHUB_SHA": self.head_sha,
            "GITHUB_OUTPUT": str(gh_out),
            "GITHUB_STEP_SUMMARY": str(gh_sum),
            "GH_TOKEN": "test-token",
            "INPUT_PACKAGES": pkg,
            "BEFORE_SHA": self.base_sha,
        }
        r = subprocess.run(["bash", "-c", step_run("publish.yml", "changes", "list")], cwd=self.repo, env=env, text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, f"stderr:\n{r.stderr}\nstdout:\n{r.stdout}")
        return gh_out.read_text(), gh_sum.read_text()

    def test_build_pr_rejects_near_expiry_regular_artifact(self) -> None:
        out_soon, sum_soon = self._run_build_pr_changes("triforce-lv2", "aarch64", iso_utc(12))
        self.assertIn("planned=1", out_soon)
        self.assertNotIn("Reused existing build artifacts", sum_soon)
        self.assertNotIn("download_url", out_soon)

        out_fresh, sum_fresh = self._run_build_pr_changes("triforce-lv2", "aarch64", iso_utc(24 * 3600))
        self.assertIn("planned=0", out_fresh)
        self.assertIn("Reused existing build artifacts", sum_fresh)
        self.assertIn("download_url", out_fresh)

    def test_build_pr_rejects_near_expiry_strict_artifact_or_index(self) -> None:
        out_art, _ = self._run_build_pr_changes("linux-omarchy-efi-signed", "aarch64", iso_utc(12), iso_utc(24 * 3600))
        self.assertIn("planned=1", out_art)

        out_idx, _ = self._run_build_pr_changes("linux-omarchy-efi-signed", "aarch64", iso_utc(24 * 3600), iso_utc(12))
        self.assertIn("planned=1", out_idx)

        out_ok, sum_ok = self._run_build_pr_changes("linux-omarchy-efi-signed", "aarch64", iso_utc(24 * 3600), iso_utc(24 * 3600))
        self.assertIn("planned=0", out_ok)
        self.assertIn("Reused existing build artifacts", sum_ok)

    def test_publish_rejects_near_expiry_artifact_for_reuse(self) -> None:
        out_soon, sum_soon = self._run_publish_changes("triforce-lv2", iso_utc(12))
        self.assertIn("rebuild_count=1", out_soon)
        self.assertIn("no build artifact: rebuild", sum_soon)

        out_fresh, sum_fresh = self._run_publish_changes("triforce-lv2", iso_utc(24 * 3600))
        self.assertIn("rebuild_count=0", out_fresh)
        self.assertIn("reuse the build artifact", sum_fresh)

    def test_publish_keeps_efi_target_when_artifact_unexpired_under_margin(self) -> None:
        out_efi, sum_efi = self._run_publish_changes(
            "linux-omarchy-efi-signed", iso_utc(3600), event="push", already_on_edge=True
        )
        self.assertIn("efi_count=1", out_efi)
        self.assertIn("reuse the build artifact", sum_efi)


if __name__ == "__main__":
    unittest.main()
