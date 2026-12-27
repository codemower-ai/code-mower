"""Unit tests for extracted github_app.gate_decisions helpers and re-exports."""

from __future__ import annotations

import unittest

from code_mower import github_app
from code_mower.github_app import gate_decisions, reconciler
from code_mower.github_app.gate_decisions import (
    DEFAULT_PROTECTED_PATH_PREFIXES,
    PR_BUDGET_AGGREGATE_SCHEMA,
    _is_test_file_path,
    _matches_protected_path,
    _triggers_test_integrity_guard,
    aggregate_shared_head_verdict,
    evaluate_snapshot_pr_budget,
)
from code_mower.github_app.models import ChangedFileMetadata, GateVerdict, PullRequestSnapshot
from code_mower.package_manifest import PACKAGE_FILES


class GateDecisionsExtractionTests(unittest.TestCase):
    def test_reexports_and_manifest_registration(self) -> None:
        for name in (
            "DEFAULT_PROTECTED_PATH_PREFIXES",
            "PR_BUDGET_AGGREGATE_SCHEMA",
            "_VERDICT_SEVERITY",
            "_as_non_negative_int",
            "_has_explicit_file_line_counts",
            "_is_test_file_path",
            "_matches_protected_path",
            "_triggers_test_integrity_guard",
            "aggregate_shared_head_verdict",
            "evaluate_snapshot_pr_budget",
        ):
            self.assertIs(getattr(reconciler, name), getattr(gate_decisions, name))
        self.assertIs(github_app.DEFAULT_PROTECTED_PATH_PREFIXES, DEFAULT_PROTECTED_PATH_PREFIXES)
        self.assertIs(github_app.aggregate_shared_head_verdict, aggregate_shared_head_verdict)
        self.assertIn("src/code_mower/github_app/gate_decisions.py", {t for _, t, _ in PACKAGE_FILES})

    def test_protected_path_and_test_integrity_guards(self) -> None:
        self.assertTrue(_matches_protected_path("./.github\\workflows/ci.yml", DEFAULT_PROTECTED_PATH_PREFIXES))
        self.assertFalse(_matches_protected_path("src/app.py", DEFAULT_PROTECTED_PATH_PREFIXES))
        self.assertTrue(_is_test_file_path("tests/test_gate.py"))
        self.assertTrue(_is_test_file_path("src/app.spec.ts"))
        self.assertFalse(_is_test_file_path("src/app.py"))
        self.assertTrue(_triggers_test_integrity_guard(ChangedFileMetadata("tests/test_a.py", "removed", 0, 10)))
        self.assertTrue(_triggers_test_integrity_guard(ChangedFileMetadata("src/moved.py", "renamed", 0, 0, "tests/test_a.py")))
        self.assertFalse(_triggers_test_integrity_guard(ChangedFileMetadata("tests/test_a.py", "modified", 4, 2)))

    def test_budget_evaluation_and_shared_head_aggregation(self) -> None:
        snap = PullRequestSnapshot("acme/r", 1, 7, "a" * 40, "open", False, "dev", (), "feat", "main", "", additions=10, deletions=4, changed_files_count=2)
        report = evaluate_snapshot_pr_budget(snap)
        self.assertIsNotNone(report)
        self.assertTrue(report.within_budget)
        incomplete = PullRequestSnapshot("acme/r", 1, 8, "a" * 40, "open", False, "dev", (), "feat", "main", "", changed_files=("src/a.py",))
        self.assertIsNone(evaluate_snapshot_pr_budget(incomplete))

        v_ok = GateVerdict("acme/r", 9, "a" * 40, "success", "all clear", reasons=("all_clear",), pr_budget=report.to_dict(), pr_budget_summary="ok", auto_approve_eligible=True)
        v_fail = GateVerdict("acme/r", 4, "a" * 40, "failure", "ci failed", reasons=("ci_failed",), auto_approve_eligible=False, auto_approve_demoted=True)
        agg = aggregate_shared_head_verdict([v_ok, v_fail])
        self.assertEqual((agg.pr_number, agg.state), (4, "failure"))
        self.assertIn("shared_head_aggregated", agg.reasons)
        self.assertEqual(agg.pr_budget["schema"], PR_BUDGET_AGGREGATE_SCHEMA)
        self.assertEqual(agg.pr_budget["unevaluated_prs"], [4])
        self.assertFalse(agg.auto_approve_eligible)
        self.assertTrue(agg.auto_approve_demoted)
        with self.assertRaises(ValueError):
            aggregate_shared_head_verdict([])


if __name__ == "__main__":
    unittest.main()
