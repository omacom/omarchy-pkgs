#!/usr/bin/env python3
"""Run the shadow-check scope step against disposable PR merge histories."""

import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/check-shadowed.yml").read_text())
SCRIPT = next(step["run"] for step in WORKFLOW["jobs"]["check"]["steps"] if step.get("id") == "scope")
INPUTS = (
    "bin/check-shadowed",
    "release/shadowed-packages.txt",
    "helpers/message-helpers.sh",
    "helpers/paths.sh",
    "helpers/package-metadata.sh",
    ".github/workflows/check-shadowed.yml",
)


class ShadowScopeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="shadow-workflow-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.output = self.root / "output"
        self.git_bin = shutil.which("git")
        self.bash = shutil.which("bash")
        self.env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.root),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "TMPDIR": str(self.runtime),
        }
        self.git("-c", "init.templateDir=", "init", "-q", "-b", "master")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "gc.auto", "0")
        self.write({**dict.fromkeys(INPUTS, "original\n"), **{
            f"pkgbuilds/{name}/PKGBUILD": "pkgver=1\n"
            for name in ("surface-firmware", "mesa", "mesa-alt")
        }})
        self.base = self.commit()

    def git(self, *args, input=None):
        return subprocess.run(
            [self.git_bin, *args], cwd=self.repo, env=self.env, input=input,
            text=True, capture_output=True, check=True, timeout=10,
        ).stdout.strip()

    def write(self, changes):
        for name, content in changes.items():
            path = self.repo / name
            if content is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def merge(self, changes, master_changes=None):
        self.git("checkout", "-qB", "topic", self.base)
        self.write(changes)
        self.head = self.commit()
        self.git("checkout", "-qB", "master", self.base)
        if master_changes:
            self.write(master_changes)
            self.commit()
        self.git("merge", "--no-ff", "-qm", "test merge", "topic")
        self.checkout = self.git("rev-parse", "HEAD")

    def scope(self, *, extra=None, fail_git=None, partial=False):
        self.output.unlink(missing_ok=True)
        env = self.env | {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_SHA": self.checkout,
            "PR_HEAD_SHA": self.head,
            "BASE_SHA": self.base,
            "GITHUB_OUTPUT": str(self.output),
        } | (extra or {})
        if fail_git:
            stub = self.root / "stubs"
            stub.mkdir(exist_ok=True)
            script = "#!/bin/bash\n"
            script += f'if [[ $1 == {shlex.quote(fail_git)} ]]; then\n'
            if partial:
                script += "  printf 'pkgbuilds/surface-firmware/PKGBUILD\\0'\n"
            script += "  exit 128\nfi\n"
            script += f'export PATH={shlex.quote(self.env["PATH"])}\n'
            script += f'exec {shlex.quote(self.git_bin)} "$@"\n'
            (stub / "git").write_text(script)
            (stub / "git").chmod(0o700)
            env["PATH"] = f"{stub}:{env['PATH']}"
        result = subprocess.run(
            [self.bash, "--noprofile", "--norc", "-c", SCRIPT], cwd=self.repo,
            env=env, text=True, capture_output=True, timeout=10,
        )
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines()) if self.output.exists() else {}
        self.assertEqual(list(self.runtime.iterdir()), [], "scope leaked its temporary diff")
        return result, outputs

    def expect(self, expected, **kwargs):
        result, outputs = self.scope(**kwargs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outputs, expected, result.stdout)

    def test_stale_event_base_ignores_master_helpers_and_unrelated_mesa(self):
        self.merge({"pkgbuilds/surface-firmware/PKGBUILD": "pkgver=2\n"}, {
            "helpers/package-metadata.sh": "new master helper\n",
            "pkgbuilds/mesa/PKGBUILD": "pkgver=2\n",
            "pkgbuilds/mesa-alt/PKGBUILD": "pkgver=2\n",
        })
        self.expect({"packages": "surface-firmware"})

    def test_package_selection_deduplicates_and_keeps_filenames_literal(self):
        self.merge({
            "pkgbuilds/surface-firmware/PKGBUILD": "pkgver=2\n",
            "pkgbuilds/surface-firmware/space tab\tnewline\nquote\"*.patch": "patch\n",
            "pkgbuilds/@other+pkg/file": "file\n",
        })
        self.expect({"packages": "@other+pkg surface-firmware"})

    def test_docs_and_top_level_pkgbuilds_files_skip(self):
        self.merge({"docs/note.md": "note\n", "pkgbuilds/README.md": "note\n"})
        self.expect({"skip": "true"})

    def test_each_checker_input_keeps_whole_tree(self):
        for name in INPUTS:
            with self.subTest(path=name):
                self.merge({name: "changed\n", "pkgbuilds/surface-firmware/PKGBUILD": "pkgver=2\n"})
                self.expect({"packages": ""})

    def test_rename_and_deletion_select_both_recipe_directories(self):
        self.git("config", "diff.renames", "true")
        self.merge({"pkgbuilds/surface-firmware/PKGBUILD": None, "pkgbuilds/new-firmware/PKGBUILD": "pkgver=1\n"})
        self.expect({"packages": "new-firmware surface-firmware"})
        self.merge({"pkgbuilds/surface-firmware/PKGBUILD": None})
        self.expect({"packages": "surface-firmware"})

    def test_scheduled_manual_and_other_events_keep_whole_tree(self):
        self.merge({"docs/note.md": "note\n"})
        for event in ("schedule", "workflow_dispatch", "pull_request_target", ""):
            with self.subTest(event=event):
                self.expect({"packages": ""}, extra={"GITHUB_EVENT_NAME": event})

    def test_missing_or_mismatched_event_identity_keeps_whole_tree(self):
        self.merge({"docs/note.md": "note\n"})
        for key in ("GITHUB_SHA", "PR_HEAD_SHA"):
            for value in ("", self.base, "not-a-commit"):
                with self.subTest(key=key, value=value):
                    self.expect({"packages": ""}, extra={key: value})

    def test_nonmerge_root_and_octopus_checkouts_keep_whole_tree(self):
        self.merge({"docs/note.md": "note\n"})
        for checkout in (self.base, self.head):
            with self.subTest(checkout=checkout):
                self.git("checkout", "-q", "--detach", checkout)
                self.expect({"packages": ""}, extra={"GITHUB_SHA": checkout})
        tree = self.git("rev-parse", f"{self.checkout}^{{tree}}")
        octopus = self.git("commit-tree", tree, "-p", self.base, "-p", self.head, "-p", self.checkout, input="octopus\n")
        self.git("checkout", "-q", "--detach", octopus)
        self.expect({"packages": ""}, extra={"GITHUB_SHA": octopus})

    def test_missing_parent_or_tree_object_keeps_whole_tree(self):
        self.merge({"pkgbuilds/surface-firmware/PKGBUILD": "pkgver=2\n"})
        for rev in ("HEAD^1", "HEAD^2", "HEAD^{tree}"):
            with self.subTest(object=rev):
                oid = self.git("rev-parse", rev)
                path = self.repo / ".git/objects" / oid[:2] / oid[2:]
                data = path.read_bytes()
                path.unlink()
                try:
                    self.expect({"packages": ""})
                finally:
                    path.write_bytes(data)

    def test_git_failures_and_partial_diff_never_skip_or_narrow(self):
        self.merge({"docs/note.md": "note\n"})
        for command in ("rev-list", "cat-file", "diff"):
            for partial in (False, True):
                with self.subTest(command=command, partial=partial):
                    self.expect({"packages": ""}, fail_git=command, partial=partial)

    def test_invalid_package_directory_is_rejected(self):
        for name in ("bad name", "bad\nname", "-bad", "bad$(touch injected)"):
            with self.subTest(package=name):
                self.merge({f"pkgbuilds/{name}/PKGBUILD": "pkgver=1\n"})
                result, outputs = self.scope()
                self.assertEqual(result.returncode, 1)
                self.assertEqual(outputs, {})
                self.assertEqual(result.stdout, "::error::Not a package directory name\n")
                self.assertFalse((self.repo / "injected").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
