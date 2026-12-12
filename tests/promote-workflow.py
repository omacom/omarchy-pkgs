#!/usr/bin/env python3
"""Verify promote.yml dry_run skips Check links without weakening live promotion checks."""

import subprocess
import tempfile
import unittest
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github/workflows/promote.yml"


def load_workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def promote_step_script(wf):
    for step in wf["jobs"]["promote"]["steps"]:
        if step.get("name") == "Promote":
            return step["run"]
    raise AssertionError("Promote step not found in promote.yml")


def run_promote_guard(script, *, plan_result, check_result, proof_run, dry_run):
    """Execute the real pre-publish guard prefix of the Promote step in bash."""
    marker = "# bsdtar, rclone, python3 and vercmp"
    idx = script.find(marker)
    assert idx != -1, f"Expected marker {marker!r} in Promote step"
    guard_script = script[:idx] + "\necho REACHED_PUBLISH\n"
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp) / "promote"
        plan_dir.mkdir()
        (plan_dir / "plan.jsonl").write_text("{\"type\":\"plan\",\"action\":\"promote\"}\n", encoding="utf-8")
        env = {
            "PATH": "/usr/bin:/bin",
            "RUNNER_TEMP": tmp,
            "PLAN_RESULT": plan_result,
            "CHECK_RESULT": check_result,
            "PROOF_RUN": proof_run,
            "DRY_RUN": dry_run,
        }
        proc = subprocess.run(
            ["bash", "-c", guard_script],
            env=env,
            capture_output=True,
            text=True,
        )
        record = (plan_dir / "record.jsonl").read_text(encoding="utf-8")
        return proc.returncode, proc.stdout, proc.stderr, record


class PromoteWorkflowTest(unittest.TestCase):
    def test_check_job_skips_dry_run(self):
        wf = load_workflow()
        check_if = str(wf["jobs"]["check"].get("if", "")).strip()
        self.assertEqual(
            check_if,
            "${{ needs.plan.result == 'success' && needs.plan.outputs.proof_run != 'true' && github.event.inputs.dry_run != 'true' }}",
        )

    def test_dry_run_still_fails_when_plan_fails(self):
        script = promote_step_script(load_workflow())
        rc, out, _err, record = run_promote_guard(
            script,
            plan_result="failure",
            check_result="skipped",
            proof_run="false",
            dry_run="true",
        )
        self.assertEqual(rc, 1)
        self.assertNotIn("REACHED_PUBLISH", out)
        self.assertIn("\"type\":\"plan\"", record)

    def test_download_links_skips_when_check_skipped(self):
        wf = load_workflow()
        steps = {s.get("name"): s for s in wf["jobs"]["promote"]["steps"]}
        dl_if = str(steps["Download link check results"].get("if", ""))
        self.assertIn("needs.check.result != 'skipped'", dl_if)

    def test_dry_run_skips_publish_and_records_plan(self):
        script = promote_step_script(load_workflow())
        rc, out, _err, record = run_promote_guard(
            script,
            plan_result="success",
            check_result="skipped",
            proof_run="false",
            dry_run="true",
        )
        self.assertEqual(rc, 0)
        self.assertNotIn("REACHED_PUBLISH", out)
        self.assertIn("\"type\":\"plan\"", record)

    def test_live_promotion_refuses_skipped_or_failed_check(self):
        script = promote_step_script(load_workflow())
        for check_result in ("skipped", "failure", "cancelled"):
            rc, out, _err, record = run_promote_guard(
                script,
                plan_result="success",
                check_result=check_result,
                proof_run="false",
                dry_run="false",
            )
            self.assertEqual(rc, 1, f"live promotion must fail when check={check_result}")
            self.assertNotIn("REACHED_PUBLISH", out)
            self.assertIn("\"type\":\"plan\"", record)

    def test_live_promotion_proceeds_when_check_succeeds_or_proof_run(self):
        script = promote_step_script(load_workflow())
        for check_result, proof_run in (("success", "false"), ("skipped", "true")):
            rc, out, _err, _record = run_promote_guard(
                script,
                plan_result="success",
                check_result=check_result,
                proof_run=proof_run,
                dry_run="false",
            )
            self.assertEqual(rc, 0, f"expected publish guard pass for check={check_result}, proof={proof_run}")
            self.assertIn("REACHED_PUBLISH", out)

    def test_dry_run_never_appends_publish_log_or_notifies(self):
        wf = load_workflow()
        steps = {s.get("name"): s for s in wf["jobs"]["promote"]["steps"]}
        for name in ("Append to the publish log in the bucket", "Notify omarchy-mac-installer (release)"):
            self.assertIn("github.event.inputs.dry_run != 'true'", str(steps[name].get("if", "")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
