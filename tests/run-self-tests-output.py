#!/usr/bin/env python3
"""Unit tests for tests/run-self-tests.py output formatting, folding, and summary."""
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("run_self_tests", ROOT / "tests/run-self-tests.py")
assert SPEC and SPEC.loader
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class RunSelfTestsOutputTests(unittest.TestCase):
    def test_use_color_respects_no_color_gha_and_tty(self):
        self.assertFalse(MOD.use_color({}, isatty=False))
        self.assertTrue(MOD.use_color({}, isatty=True))
        self.assertTrue(MOD.use_color({"GITHUB_ACTIONS": "true"}, isatty=False))
        self.assertTrue(MOD.use_color({"GITHUB_ACTIONS": "true", "NO_COLOR": ""}, isatty=False))
        self.assertFalse(MOD.use_color({"GITHUB_ACTIONS": "true", "NO_COLOR": "1"}, isatty=True))

    def test_count_skips_counts_real_skip_markers_only(self):
        out = (
            "ok - a\n"
            "# SKIP real image integration: missing dtc\n"
            "ok - qcom firmware # SKIP missing fixture\n"
            "SKIP: kernel not installed\n"
            "  # skip lowercase comment\n"
            "PASS: skipped nothing\n"
        )
        self.assertEqual(MOD.count_skips(out), 3)
        self.assertEqual(MOD.count_skips("PASS: all good\n"), 0)

    def test_passing_test_folds_in_github_actions_and_highlights_skips(self):
        rendered = MOD.format_result(
            "demo", 0, 1.25, "PASS: ok\n# SKIP missing tool\n", color=True, gha=True
        )
        self.assertTrue(rendered.startswith("::group::"))
        self.assertIn("\033[32mPASS\033[0m", rendered)
        self.assertIn("\033[33m1 skipped\033[0m", rendered)
        self.assertIn("PASS: ok\n", rendered)
        self.assertTrue(rendered.endswith("::endgroup::\n"))

    def test_failing_test_stays_expanded_and_emits_escaped_gha_error(self):
        out = "setup ok\n\033[0;31m✗\033[0m 100% broken\nsecond line\n"
        rendered = MOD.format_result("nvidia-open-lockstep", 1, 0.12, out, color=True, gha=True)
        self.assertNotIn("::group::", rendered)
        self.assertIn("\033[1;31mFAIL (rc=1)\033[0m", rendered)
        self.assertIn("::error title=nvidia-open-lockstep::✗ 100%25 broken\n", rendered)

    def test_failing_test_reports_skips_handles_empty_output_and_avoids_duplicate_gha_error(self):
        empty = MOD.format_result("silent-crash", 2, 0.01, "", color=False, gha=True)
        self.assertIn("::error title=silent-crash::exited non-zero\n", empty)

        partial = MOD.format_result(
            "googlebook-boot", 1, 0.25, "FAIL: bad dtb\n# SKIP missing mkimage\n", color=False, gha=False
        )
        self.assertIn("✗ googlebook-boot [FAIL (rc=1), 1 skipped, 0.25s]", partial)

        annotated = MOD.format_result(
            "release-owners", 1, 0.10, "::error file=a::bad owner\n", color=False, gha=True
        )
        self.assertEqual(annotated.count("::error"), 1)

    def test_summary_recaps_failures_with_stop_commands_and_counts_all_skips(self):
        results = [
            ("slow-pass", 0, 12.5, "PASS: slow\n", 0),
            ("skip-pass", 0, 0.2, "# SKIP missing dtc\n", 1),
            ("broken-check", 2, 0.04, "::error::bad patch\n# SKIP missing tool\n", 1),
        ]
        summary = MOD.format_summary(results, total_wall=15.0, workers=4, color=False, gha=True)
        self.assertIn("Failed tests (1):", summary)
        self.assertIn("broken-check (rc=2, 0.04s)", summary)
        self.assertIn("  | ::error::bad patch", summary)
        self.assertIn("2/3 passed, 1 failed, 2 skipped in 15.00s (workers=4)", summary)
        self.assertLess(summary.index("  | ::error::bad patch"), summary.index("Slowest 10:"))
        stop_lines = [l for l in summary.splitlines() if l.startswith("::stop-commands::")]
        self.assertEqual(len(stop_lines), 1)
        token = stop_lines[0].removeprefix("::stop-commands::")
        self.assertLess(summary.index(stop_lines[0]), summary.index("  | ::error::bad patch"))
        self.assertLess(summary.index("  | ::error::bad patch"), summary.index(f"::{token}::"))


if __name__ == "__main__":
    unittest.main()
