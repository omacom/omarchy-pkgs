#!/usr/bin/env python3
"""Unit tests for helpers/find-package-artifact and find_package_artifact."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "helpers" / "find-package-artifact"


class FakeGitHub:
    def __init__(self) -> None:
        self.artifacts: list[dict] = []
        self.runs: dict[int, dict] = {}
        self.pulls: dict[str, list[dict]] = {}
        self.compare: dict[tuple[str, str], str] = {}

    def start(self) -> tuple[ThreadingHTTPServer, str]:
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                path = parsed.path

                if path == "/repos/omacom/omarchy-pkgs/actions/artifacts":
                    name = (qs.get("name") or [""])[0]
                    arts = [a for a in state.artifacts if not name or a["name"] == name]
                    self._send(200, {"artifacts": arts})
                    return

                if path.startswith("/repos/omacom/omarchy-pkgs/actions/runs/"):
                    run_id = int(path.split("/")[-1])
                    if run_id in state.runs:
                        self._send(200, state.runs[run_id])
                    else:
                        self._send(404, {"message": "Not Found"})
                    return

                if path == "/repos/omacom/omarchy-pkgs/pulls":
                    head = (qs.get("head") or [""])[0]
                    self._send(200, state.pulls.get(head, []))
                    return

                if path.startswith("/repos/omacom/omarchy-pkgs/compare/"):
                    spec = path.split("/compare/", 1)[1]
                    base, head = spec.split("...", 1)
                    st = state.compare.get((base, head))
                    if st is None:
                        self._send(404, {"message": "Not Found"})
                    else:
                        self._send(200, {"status": st})
                    return

                self._send(404, {"message": f"unhandled {self.path}"})

            def _send(self, code: int, obj: object) -> None:
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        host, port = srv.server_address
        return srv, f"http://{host}:{port}"


class FindPackageArtifactTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gh = FakeGitHub()
        self.srv, self.api = self.gh.start()
        self.label = "foo-x86_64-aaaa1111"
        self.master_sha = "1" * 40
        self.merge_sha = "2" * 40
        self.pr_head_sha = "3" * 40
        self.other_sha = "4" * 40

        # Valid merged build-pr.yml run (older)
        self.gh.runs[100] = {
            "id": 100,
            "status": "completed",
            "conclusion": "success",
            "path": ".github/workflows/build-pr.yml",
            "event": "pull_request",
            "head_sha": self.pr_head_sha,
            "head_branch": "feat-foo",
            "head_repository": {"id": 55, "owner": {"login": "alice"}, "full_name": "alice/omarchy-pkgs"},
        }
        self.gh.pulls["alice:feat-foo"] = [
            {
                "base": {"ref": "master"},
                "merged_at": "2026-12-24T00:00:00Z",
                "merge_commit_sha": self.merge_sha,
                "head": {"sha": self.pr_head_sha, "repo": {"id": 55}},
            }
        ]
        self.gh.compare[(self.merge_sha, self.master_sha)] = "ahead"

        # Newer artifact from another workflow (test.yml) on an unmerged PR
        self.gh.runs[200] = {
            "id": 200,
            "status": "completed",
            "conclusion": "success",
            "path": ".github/workflows/test.yml",
            "event": "pull_request",
            "head_sha": self.other_sha,
            "head_branch": "throwaway",
            "head_repository": {"id": 99, "owner": {"login": "bob"}, "full_name": "bob/omarchy-pkgs"},
        }
        # Newer artifact from build-pr.yml on an unmerged PR
        self.gh.runs[201] = {
            "id": 201,
            "status": "completed",
            "conclusion": "success",
            "path": ".github/workflows/build-pr.yml",
            "event": "pull_request",
            "head_sha": self.other_sha,
            "head_branch": "unmerged",
            "head_repository": {"id": 99, "owner": {"login": "bob"}, "full_name": "bob/omarchy-pkgs"},
        }
        self.gh.pulls["bob:unmerged"] = [
            {
                "base": {"ref": "master"},
                "merged_at": None,
                "merge_commit_sha": None,
                "head": {"sha": self.other_sha, "repo": {"id": 99}},
            }
        ]
        # Failed build-pr.yml run
        self.gh.runs[202] = {
            "id": 202,
            "status": "completed",
            "conclusion": "failure",
            "path": ".github/workflows/build-pr.yml",
            "event": "pull_request",
            "head_sha": self.pr_head_sha,
            "head_branch": "feat-foo",
            "head_repository": {"id": 55, "owner": {"login": "alice"}, "full_name": "alice/omarchy-pkgs"},
        }

        self.gh.artifacts = [
            {
                "id": 1001,
                "name": self.label,
                "expired": False,
                "created_at": "2026-12-24T01:00:00Z",
                "expires_at": "2026-12-31T01:00:00Z",
                "archive_download_url": f"{self.api}/dl/1001",
                "workflow_run": {"id": 100},
            },
            {
                "id": 2001,
                "name": self.label,
                "expired": False,
                "created_at": "2026-12-24T02:00:00Z",
                "expires_at": "2026-12-31T02:00:00Z",
                "archive_download_url": f"{self.api}/dl/2001",
                "workflow_run": {"id": 200},
            },
            {
                "id": 2002,
                "name": self.label,
                "expired": False,
                "created_at": "2026-12-24T03:00:00Z",
                "expires_at": "2026-12-31T03:00:00Z",
                "archive_download_url": f"{self.api}/dl/2002",
                "workflow_run": {"id": 201},
            },
            {
                "id": 2003,
                "name": self.label,
                "expired": False,
                "created_at": "2026-12-24T04:00:00Z",
                "expires_at": "2026-12-31T04:00:00Z",
                "archive_download_url": f"{self.api}/dl/2003",
                "workflow_run": {"id": 202},
            },
        ]

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "GH_TOKEN": "test-token",
            "GITHUB_REPOSITORY": "omacom/omarchy-pkgs",
            "GITHUB_API_URL": self.api,
        }
        return subprocess.run([sys.executable, str(CLI), *args], env=env, text=True, capture_output=True, check=False)

    def test_publish_skips_unmerged_and_other_workflow_artifacts(self) -> None:
        res = self.run_cli("--mode", "publish", "--label", self.label, "--sha", self.master_sha, "--current-run-id", "999", "--format", "download")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), f"{self.api}/dl/1001\t100")

    def test_publish_accepts_current_run_artifact(self) -> None:
        self.gh.artifacts.append(
            {
                "id": 3001,
                "name": self.label,
                "expired": False,
                "created_at": "2026-12-24T05:00:00Z",
                "expires_at": "2026-12-31T05:00:00Z",
                "archive_download_url": f"{self.api}/dl/3001",
                "workflow_run": {"id": 999},
            }
        )
        res = self.run_cli("--mode", "publish", "--label", self.label, "--sha", self.master_sha, "--current-run-id", "999", "--format", "download")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), f"{self.api}/dl/3001\t999")

    def test_publish_returns_empty_when_only_unmerged_artifacts_exist(self) -> None:
        self.gh.artifacts = [a for a in self.gh.artifacts if a["id"] != 1001]
        res = self.run_cli("--mode", "publish", "--label", self.label, "--sha", self.master_sha, "--current-run-id", "999", "--format", "summary")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "")

    def test_pr_mode_requires_matching_head_or_merged_ancestor(self) -> None:
        self.gh.artifacts = [a for a in self.gh.artifacts if a["id"] in (2001, 2002)]
        # Different head SHA must not reuse unmerged PR artifact
        res = self.run_cli("--mode", "pr", "--label", self.label, "--head-sha", "9" * 40, "--sha", self.master_sha, "--current-run-id", "888", "--format", "download")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "")
        # Matching head SHA from build-pr.yml is reused (still skips test.yml 2001)
        res2 = self.run_cli("--mode", "pr", "--label", self.label, "--head-sha", self.other_sha, "--sha", self.master_sha, "--current-run-id", "888", "--format", "download")
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertEqual(res2.stdout.strip(), f"{self.api}/dl/2002\t201")


    def test_publish_accepts_master_publish_run_and_rejects_fork_publish_run(self) -> None:
        master_run_sha = "5" * 40
        fork_run_sha = "6" * 40
        self.gh.runs[300] = {
            "id": 300,
            "status": "completed",
            "conclusion": "success",
            "path": ".github/workflows/publish.yml",
            "event": "push",
            "head_branch": "master",
            "head_sha": master_run_sha,
            "head_repository": {"full_name": "omacom/omarchy-pkgs"},
        }
        self.gh.runs[301] = {
            "id": 301,
            "status": "completed",
            "conclusion": "success",
            "path": ".github/workflows/publish.yml",
            "event": "push",
            "head_branch": "master",
            "head_sha": fork_run_sha,
            "head_repository": {"full_name": "bob/omarchy-pkgs"},
        }
        self.gh.compare[(master_run_sha, self.master_sha)] = "ahead"
        self.gh.compare[(fork_run_sha, self.master_sha)] = "ahead"
        self.gh.artifacts = [
            {
                "id": 3000,
                "name": self.label,
                "expired": False,
                "created_at": "2026-12-24T05:00:00Z",
                "expires_at": "2026-12-31T05:00:00Z",
                "archive_download_url": f"{self.api}/dl/3000",
                "workflow_run": {"id": 300},
            },
            {
                "id": 3001,
                "name": self.label,
                "expired": False,
                "created_at": "2026-12-24T06:00:00Z",
                "expires_at": "2026-12-31T06:00:00Z",
                "archive_download_url": f"{self.api}/dl/3001",
                "workflow_run": {"id": 301},
            },
        ]
        res = self.run_cli("--mode", "publish", "--label", self.label, "--sha", self.master_sha, "--current-run-id", "999", "--format", "download")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), f"{self.api}/dl/3000\t300")

    def test_pr_mode_reuses_merged_ancestor_artifact(self) -> None:
        res = self.run_cli("--mode", "pr", "--label", self.label, "--head-sha", "9" * 40, "--sha", self.master_sha, "--current-run-id", "888", "--format", "download")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), f"{self.api}/dl/1001\t100")


    def test_in_repo_bot_branch_reuses_across_force_push_and_rejects_fork(self) -> None:
        old_bot_sha = "7" * 40
        new_bot_sha = "8" * 40
        bot_merge_sha = "a" * 40
        self.gh.runs[400] = {
            "id": 400,
            "status": "completed",
            "conclusion": "success",
            "path": ".github/workflows/build-pr.yml",
            "event": "pull_request",
            "created_at": "2026-12-24T07:00:00Z",
            "head_sha": old_bot_sha,
            "head_branch": "auto/sync-hourly",
            "head_repository": {"id": 1, "owner": {"login": "omacom"}, "full_name": "omacom/omarchy-pkgs"},
        }
        self.gh.runs[402] = {
            "id": 402,
            "status": "completed",
            "conclusion": "success",
            "path": ".github/workflows/build-pr.yml",
            "event": "pull_request",
            "created_at": "2026-12-24T09:00:00Z",
            "head_sha": "b" * 40,
            "head_branch": "auto/sync-hourly",
            "head_repository": {"id": 1, "owner": {"login": "omacom"}, "full_name": "omacom/omarchy-pkgs"},
        }
        self.gh.runs[401] = {
            "id": 401,
            "status": "completed",
            "conclusion": "success",
            "path": ".github/workflows/build-pr.yml",
            "event": "pull_request",
            "head_sha": old_bot_sha,
            "head_branch": "auto/sync-hourly",
            "head_repository": {"id": 99, "owner": {"login": "bob"}, "full_name": "bob/omarchy-pkgs"},
        }
        self.gh.pulls["omacom:auto/sync-hourly"] = [
            {
                "base": {"ref": "master"},
                "created_at": "2026-12-24T06:00:00Z",
                "merged_at": "2026-12-24T08:00:00Z",
                "merge_commit_sha": bot_merge_sha,
                "head": {"sha": new_bot_sha, "ref": "auto/sync-hourly", "repo": {"id": 1}},
            }
        ]
        self.gh.pulls["bob:auto/sync-hourly"] = [
            {
                "base": {"ref": "master"},
                "merged_at": None,
                "merge_commit_sha": None,
                "head": {"sha": old_bot_sha, "ref": "auto/sync-hourly", "repo": {"id": 99}},
            }
        ]
        self.gh.compare[(bot_merge_sha, self.master_sha)] = "ahead"
        self.gh.artifacts = [
            {
                "id": 4000,
                "name": self.label,
                "expired": False,
                "created_at": "2026-12-24T07:00:00Z",
                "expires_at": "2026-12-31T07:00:00Z",
                "archive_download_url": f"{self.api}/dl/4000",
                "workflow_run": {"id": 400},
            },
            {
                "id": 4001,
                "name": self.label,
                "expired": False,
                "created_at": "2026-12-24T08:00:00Z",
                "expires_at": "2026-12-31T08:00:00Z",
                "archive_download_url": f"{self.api}/dl/4001",
                "workflow_run": {"id": 401},
            },
        ]
        # In-repo bot PR reuses its prior head artifact and skips fork artifact 4001
        res_pr = self.run_cli(
            "--mode", "pr", "--label", self.label,
            "--head-sha", new_bot_sha, "--pr-branch", "auto/sync-hourly", "--pr-repo", "omacom/omarchy-pkgs",
            "--sha", self.master_sha, "--current-run-id", "888", "--format", "download",
        )
        self.assertEqual(res_pr.returncode, 0, res_pr.stderr)
        self.assertEqual(res_pr.stdout.strip(), f"{self.api}/dl/4000\t400")

        # Fork PR with same branch name must NOT reuse fork artifact 4001
        self.gh.artifacts = [self.gh.artifacts[1]]
        res_fork = self.run_cli(
            "--mode", "pr", "--label", self.label,
            "--head-sha", new_bot_sha, "--pr-branch", "auto/sync-hourly", "--pr-repo", "bob/omarchy-pkgs",
            "--sha", self.master_sha, "--current-run-id", "888", "--format", "download",
        )
        self.assertEqual(res_fork.returncode, 0, res_fork.stderr)
        self.assertEqual(res_fork.stdout.strip(), "")

        # Publish rejects a newer open-PR run (402, created after merged_at) and selects 400
        self.gh.artifacts = [
            {
                "id": 4000,
                "name": self.label,
                "expired": False,
                "created_at": "2026-12-24T07:00:00Z",
                "expires_at": "2026-12-31T07:00:00Z",
                "archive_download_url": f"{self.api}/dl/4000",
                "workflow_run": {"id": 400},
            },
            {
                "id": 4002,
                "name": self.label,
                "expired": False,
                "created_at": "2026-12-24T09:00:00Z",
                "expires_at": "2026-12-31T09:00:00Z",
                "archive_download_url": f"{self.api}/dl/4002",
                "workflow_run": {"id": 402},
            },
        ]
        res_pub = self.run_cli(
            "--mode", "publish", "--label", self.label,
            "--sha", self.master_sha, "--current-run-id", "999", "--format", "download",
        )
        self.assertEqual(res_pub.returncode, 0, res_pub.stderr)
        self.assertEqual(res_pub.stdout.strip(), f"{self.api}/dl/4000\t400")


if __name__ == "__main__":
    unittest.main()
