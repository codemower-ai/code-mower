"""Unit tests for extracted github_app.gate_decisions helpers and re-exports."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from code_mower import github_app, p2_cap
from code_mower.github_app import audit_dispatch, gate_decisions, reconciler
from code_mower.github_app.gate_decisions import (
    DEFAULT_PROTECTED_PATH_PREFIXES,
    PR_BUDGET_AGGREGATE_SCHEMA,
    _extract_p2_followup_findings,
    _format_p2_followup_issue_body,
    _is_test_file_path,
    _matches_protected_path,
    _maybe_log_p2_cap_followup,
    _triggers_test_integrity_guard,
    aggregate_shared_head_verdict,
    evaluate_snapshot_pr_budget,
)
from code_mower.github_app.models import ChangedFileMetadata, GateVerdict, PullRequestSnapshot


class GateDecisionsExtractionTests(unittest.TestCase):
    def test_reexports_and_manifest_registration(self) -> None:
        for name in (
            "DEFAULT_PROTECTED_PATH_PREFIXES",
            "PR_BUDGET_AGGREGATE_SCHEMA",
            "_VERDICT_SEVERITY",
            "_as_non_negative_int",
            "_extract_p2_followup_findings",
            "_format_p2_followup_issue_body",
            "_has_explicit_file_line_counts",
            "_is_test_file_path",
            "_matches_protected_path",
            "_triggers_test_integrity_guard",
            "aggregate_shared_head_verdict",
            "evaluate_snapshot_pr_budget",
        ):
            self.assertIs(getattr(reconciler, name), getattr(gate_decisions, name))
        self.assertIs(reconciler._run_p2_cap_followup, _maybe_log_p2_cap_followup)
        self.assertIs(github_app.DEFAULT_PROTECTED_PATH_PREFIXES, DEFAULT_PROTECTED_PATH_PREFIXES)
        self.assertIs(github_app.aggregate_shared_head_verdict, aggregate_shared_head_verdict)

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
        purge = PullRequestSnapshot(
            "acme/r", 1, 12, "a" * 40, "open", False, "dev", (), "feat", "main", "",
            additions=10, deletions=1505, changed_files_count=2,
            changed_files=(ChangedFileMetadata("src/old.py", "removed", 0, 1500), ChangedFileMetadata("src/app.py", "modified", 10, 5)),
        )
        self.assertEqual(gate_decisions._snapshot_pure_deletion_exclusions(purge), (1500, 1))
        dup = PullRequestSnapshot(
            "acme/r", 1, 13, "a" * 40, "open", False, "dev", (), "feat", "main", "",
            additions=0, deletions=1500, changed_files_count=2,
            changed_files=(ChangedFileMetadata("src/old.py", "removed", 0, 750), ChangedFileMetadata("./src/old.py", "removed", 0, 750)),
        )
        self.assertEqual(gate_decisions._snapshot_pure_deletion_exclusions(dup), (0, 0))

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

    def test_p2_followup_helpers_and_delegation_parity(self) -> None:
        head, fid = "a" * 40, f"codex:{1:020x}"
        ev = p2_cap.P2CapEvaluation(True, "eligible", 6, 6, False, (fid,), 5, head_sha=head)
        finding = p2_cap.P2FollowupFinding(fid, "src/mod.py", 12, "Bound retry <!-- spoof --> depth", "codex")
        body_direct = _format_p2_followup_issue_body(repo_slug="acme/r", pr_number=7, head_sha=head, evaluation=ev, findings=(finding,))
        body_reexport = reconciler._format_p2_followup_issue_body(repo_slug="acme/r", pr_number=7, head_sha=head, evaluation=ev, findings=(finding,))
        self.assertEqual(body_direct, body_reexport)
        self.assertIn(fid, body_direct)
        self.assertIn("CODE_MOWER_P2_FOLLOWUP:", body_direct)
        self.assertNotIn("<!-- spoof -->", body_direct)

        payload = audit_dispatch.AuditVerdictPayload(
            repo="acme/r", pr_number=7, head_sha=head, lane="codex", verdict="blocked",
            digest="b" * 64, summary="P2 finding", findings_count=1,
            findings=({"finding_id": fid, "severity": "P2", "file": "src/mod.py", "line": 12, "title": "Bound retry depth"},),
        ).to_check_run_payload()
        check_run = {**payload, "id": 10, "app": {"slug": "code-mower-app"}, "started_at": "2026-12-14T00:01:00Z", "completed_at": "2026-12-14T00:01:00Z"}
        snap = PullRequestSnapshot("acme/r", 1, 7, head, "open", False, "dev", (), "feat", "main", "", check_runs=(check_run,))
        f_direct = _extract_p2_followup_findings(snap, remaining_ids=(fid,), blocked_lanes=("codex",), is_trusted_check_run=lambda _r: True, blocker_severities=("P0", "P1", "P2"))
        f_reexport = reconciler._extract_p2_followup_findings(snap, remaining_ids=(fid,), blocked_lanes=("codex",), is_trusted_check_run=lambda _r: True, blocker_severities=("P0", "P1", "P2"))
        self.assertEqual(f_direct, f_reexport)
        self.assertEqual((len(f_direct), f_direct[0].finding_id, f_direct[0].file, f_direct[0].line), (1, fid, "src/mod.py", 12))

        verdict = GateVerdict("acme/r", 7, head, "success", "passed", reasons=("gate_passed",))
        fake_rec = SimpleNamespace(
            _client=SimpleNamespace(
                profile=SimpleNamespace(name="active_pr_ops", allows_pr_ops=True),
                token_provider=SimpleNamespace(config=SimpleNamespace(profile=SimpleNamespace(name="active_pr_ops")), is_halted_for=lambda repo: False),
            ),
            _fetch_comments_metadata=True,
        )
        self.assertEqual(_maybe_log_p2_cap_followup(fake_rec, snap, {}, verdict=verdict, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0), (snap, verdict))
        with mock.patch.object(reconciler, "_run_p2_cap_followup", return_value=(snap, verdict)) as delegated:
            res = reconciler.Reconciler._maybe_log_p2_cap_followup(fake_rec, snap, {}, verdict=verdict, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=3, dry_run=True, posted_graduation=[])
        self.assertEqual(res, (snap, verdict))
        delegated.assert_called_once_with(fake_rec, snap, {}, verdict=verdict, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=3, dry_run=True, posted_graduation=[])


if __name__ == "__main__":
    unittest.main()
