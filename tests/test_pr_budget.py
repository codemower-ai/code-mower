from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from code_mower import cli, doctor, pr_budget, preflight
from code_mower.doctor_checks import audit_limits as doctor_audit_limits
from code_mower.github_app import cli as gate_cli
from code_mower.github_app import reconciler as gate_reconciler


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _make_repo(base_dir: Path, *, extra_lines: int = 10) -> Path:
    repo = base_dir / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.invalid")
    _git(repo, "config", "user.name", "Test Dev")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "feat/budget")
    (repo / "app.py").write_text("".join(f"v{i} = {i}\n" for i in range(extra_lines)), encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "feat: update app")
    return repo


class PrBudgetTests(unittest.TestCase):
    def test_within_budget_diff_and_exact_boundaries(self) -> None:
        diff = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1,2 +1,3 @@\n keep\n-old\n+new1\n+new2 café\n"
        added, deleted, files, nbytes = pr_budget.compute_diff_budget_metrics(diff)
        self.assertEqual((added, deleted, files, nbytes), (2, 1, 1, len(diff.encode("utf-8"))))
        self.assertGreater(nbytes, len(diff))

        report = pr_budget.evaluate_pr_budget(added_lines=added, deleted_lines=deleted, changed_files=files, diff_bytes=nbytes)
        self.assertTrue(report.within_budget)
        self.assertEqual((report.changed_loc, report.breaches, report.recommendations), (3, (), ()))
        self.assertEqual(pr_budget.PrBudgetReport.from_dict(json.loads(json.dumps(report.to_dict()))), report)
        summary = pr_budget.format_pr_budget_summary(report)
        self.assertIn("WITHIN BUDGET", summary)
        self.assertNotIn("Breaches:", summary)

        at_edge = pr_budget.evaluate_pr_budget(added_lines=400, deleted_lines=200, changed_files=15, diff_bytes=180_000)
        self.assertTrue(at_edge.within_budget)
        self.assertEqual(at_edge.breaches, ())

    def test_breaches_individual_and_combined_emit_stacked_pr_guidance(self) -> None:
        loc_only = pr_budget.evaluate_pr_budget(added_lines=450, deleted_lines=200, changed_files=4, diff_bytes=20_000)
        self.assertFalse(loc_only.within_budget)
        self.assertEqual(len(loc_only.breaches), 1)
        self.assertIn("changed LOC (650)", loc_only.breaches[0])
        self.assertIn("stacked PRs", loc_only.recommendations[0])

        files_only = pr_budget.evaluate_pr_budget(added_lines=10, deleted_lines=5, changed_files=16, diff_bytes=2_000)
        self.assertFalse(files_only.within_budget)
        self.assertEqual(len(files_only.breaches), 1)
        self.assertIn("changed files (16)", files_only.breaches[0])
        self.assertIn("vertically", files_only.recommendations[0])

        bytes_only = pr_budget.evaluate_pr_budget(added_lines=5, deleted_lines=0, changed_files=1, diff_bytes=200_000)
        self.assertFalse(bytes_only.within_budget)
        self.assertEqual(len(bytes_only.breaches), 1)
        self.assertIn("diff size (200000 bytes)", bytes_only.breaches[0])
        self.assertIn("stacked PRs", bytes_only.recommendations[0])

        custom = pr_budget.PrBudgetThresholds(max_loc=50, max_files=2, max_diff_bytes=1_000)
        all_three = pr_budget.evaluate_pr_budget(added_lines=40, deleted_lines=20, changed_files=5, diff_bytes=5_000, thresholds=custom)
        self.assertFalse(all_three.within_budget)
        self.assertEqual((len(all_three.breaches), len(all_three.recommendations)), (3, 3))
        summary = pr_budget.format_pr_budget_summary(all_three)
        self.assertIn("EXCEEDED", summary)
        self.assertIn("Breaches:", summary)
        self.assertIn("Recommendations:", summary)

    def test_binary_non_utf8_renames_and_special_hunk_lines(self) -> None:
        raw_diff = (
            b"diff --git a/old_name.py b/new_name.py\nsimilarity index 100%\nrename from old_name.py\nrename to new_name.py\n"
            b"diff --git a/moved.py b/moved_edited.py\nsimilarity index 80%\nrename from moved.py\nrename to moved_edited.py\n"
            b"--- a/moved.py\n+++ b/moved_edited.py\n@@ -1,2 +1,2 @@\n--- old rule\n-caf\xe9\n+++added_counter\n+caf\xe9_v2\n\\ No newline at end of file\n"
            b"diff --git a/logo and mark.png b/logo and mark.png\nBinary files a/logo and mark.png and b/logo and mark.png differ\n"
            b"diff --git a/blob.bin b/blob.bin\nGIT binary patch\nliteral 12\n+not_a_text_add\n-not_a_text_del\n"
            b"diff --git a/removed.py b/removed.py\ndeleted file mode 100644\n--- a/removed.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(raw_diff), (2, 3, 5, len(raw_diff)))
        self.assertEqual(pr_budget.compute_diff_budget_metrics(raw_diff, diff_bytes=9999)[3], 9999)
        self.assertEqual(pr_budget.compute_diff_budget_metrics(""), (0, 0, 0, 0))

    def test_rename_target_prefixes_and_filename_whitespace_stay_distinct(self) -> None:
        ab_renames = (
            "diff --git a/old1.py b/a/config.py\nsimilarity index 100%\nrename from old1.py\nrename to a/config.py\n"
            "diff --git a/old2.py b/b/config.py\nsimilarity index 100%\nrename from old2.py\nrename to b/config.py\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(ab_renames)[:3], (0, 0, 2))

        ws_files = (
            "diff --git a/config.py b/config.py\n--- a/config.py\n+++ b/config.py\n@@ -1 +1 @@\n-x=1\n+x=2\n"
            "diff --git a/config.py  b/config.py \n--- a/config.py \t\n+++ b/config.py \t\n@@ -1 +1 @@\n-y=1\n+y=2\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(ws_files)[:3], (2, 2, 2))

    def test_c_quoted_escapes_and_no_prefix_diffs_stay_distinct(self) -> None:
        escaped_files = (
            'diff --git "a/a\\tb.py" "b/a\\tb.py"\n--- "a/a\\tb.py"\n+++ "b/a\\tb.py"\n@@ -1 +1 @@\n-1\n+1b\n'
            'diff --git "a/a\\\\tb.py" "b/a\\\\tb.py"\n--- "a/a\\\\tb.py"\n+++ "b/a\\\\tb.py"\n@@ -1 +1 @@\n-2\n+2b\n'
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(escaped_files)[:3], (2, 2, 2))

        no_prefix_git = (
            "diff --git config.py config.py\n--- config.py\n+++ config.py\n@@ -1 +1 @@\n-x=1\n+x=2\n"
            "diff --git b/config.py b/config.py\n--- b/config.py\n+++ b/config.py\n@@ -1 +1 @@\n-y=1\n+y=2\n"
            "diff --git b/new.py b/new.py\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+z=1\n"
            "diff --git new.py new.py\n--- /dev/null\n+++ new.py\n@@ -0,0 +1 @@\n+w=1\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(no_prefix_git)[:3], (4, 2, 4))

        no_prefix_plain = (
            "--- config.py\n+++ config.py\n@@ -1 +1 @@\n-1\n+2\n"
            "--- b/config.py\n+++ b/config.py\n@@ -1 +1 @@\n-3\n+4\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(no_prefix_plain)[:3], (2, 2, 2))

        no_prefix_binary = (
            "diff --git logo and mark.png logo and mark.png\n"
            "Binary files logo and mark.png and logo and mark.png differ\n"
            "diff --git mark.png mark.png\n"
            "Binary files mark.png and mark.png differ\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(no_prefix_binary)[:3], (0, 0, 2))

        headerless_prefixed_add = (
            "--- a/b/foo\n+++ b/b/foo\n@@ -1 +1 @@\n-old\n+new\n"
            "--- /dev/null\n+++ b/foo\n@@ -0,0 +1 @@\n+added\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(headerless_prefixed_add)[:3], (2, 1, 2))

        mnemonic_mode_changes = (
            "diff --git i/first mark.png w/first mark.png\nold mode 100644\nnew mode 100755\n"
            "diff --git i/second mark.png w/second mark.png\nold mode 100644\nnew mode 100755\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(mnemonic_mode_changes)[:3], (0, 0, 2))

        headerless_binary_adds = (
            "Binary files /dev/null and logo and mark.png differ\n"
            "Binary files /dev/null and mark.png differ\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(headerless_binary_adds)[:3], (0, 0, 2))

        custom_prefix_diff = (
            "diff --git old/foo new/foo\n--- old/foo\n+++ new/foo\n@@ -1 +1 @@\n-1\n+2\n"
            "diff --git old/bar new/new/foo\nsimilarity index 100%\nrename from bar\nrename to new/foo\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(custom_prefix_diff)[:3], (1, 1, 2))

        multi_component_prefix_diff = (
            "diff --git old/tree/foo new/tree/foo\n--- old/tree/foo\n+++ new/tree/foo\n@@ -1 +1 @@\n-1\n+2\n"
            "diff --git old/tree/bar new/tree/tree/foo\nsimilarity index 100%\nrename from bar\nrename to tree/foo\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(multi_component_prefix_diff)[:3], (1, 1, 2))

        format_patch = (
            "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n-- \n2.45.0\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(format_patch)[:3], (1, 1, 1))

        surrogate_raw = b"diff --git a/x.bin b/x.bin\n--- a/x.bin\n+++ b/x.bin\n@@ -1 +1 @@\n-\xff\n+\xfe\n"
        surrogate_str = surrogate_raw.decode("utf-8", errors="surrogateescape")
        self.assertEqual(pr_budget.compute_diff_budget_metrics(surrogate_str), (1, 1, 1, len(surrogate_raw)))
        self.assertEqual(pr_budget.compute_diff_budget_metrics(surrogate_str, diff_bytes=123), (1, 1, 1, 123))

        ambiguous_renames = (
            "diff --git a/foo b/bar b/baz\nsimilarity index 100%\nrename from foo\nrename to bar b/baz\n"
            "diff --git a/foo b/bar b/baz\nsimilarity index 100%\nrename from foo b/bar\nrename to baz\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(ambiguous_renames)[:3], (0, 0, 2))

        nested_binary = (
            "Binary files old/tree/foo and bar.png and new/foo and bar.png differ\n"
            "Binary files old/tree/baz and bar.png and new/baz and bar.png differ\n"
        )
        self.assertEqual(pr_budget.compute_diff_budget_metrics(nested_binary)[:3], (0, 0, 2))

    def test_threshold_and_input_validation_rejects_invalid_values(self) -> None:
        for bad in (0, -1, True, False, 1.5, "600", None):
            for field_name in ("max_loc", "max_files", "max_diff_bytes"):
                with self.assertRaises(ValueError):
                    pr_budget.PrBudgetThresholds(**{field_name: bad})  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            pr_budget.evaluate_pr_budget(added_lines=-1, deleted_lines=0, changed_files=1, diff_bytes=10)
        with self.assertRaises(ValueError):
            pr_budget.evaluate_pr_budget(added_lines=True, deleted_lines=0, changed_files=1, diff_bytes=10)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            pr_budget.PrBudgetReport(changed_loc=1, added_lines=1, deleted_lines=0, changed_files=1, diff_bytes=10, within_budget=True, breaches=("x",))
        with self.assertRaises(ValueError):
            pr_budget.PrBudgetReport(changed_loc=700, added_lines=700, deleted_lines=0, changed_files=1, diff_bytes=10, within_budget=True, breaches=())
        with self.assertRaises(ValueError):
            pr_budget.PrBudgetReport(changed_loc=700, added_lines=700, deleted_lines=0, changed_files=1, diff_bytes=None, within_budget=True, breaches=())
        meta_only = pr_budget.evaluate_pr_budget(added_lines=10, deleted_lines=5, changed_files=2, diff_bytes=None)
        self.assertTrue(meta_only.within_budget)
        self.assertIsNone(meta_only.diff_bytes)
        self.assertIs(meta_only.to_dict()["diff_bytes_evaluated"], False)
        self.assertIn("diff bytes not evaluated", pr_budget.format_pr_budget_summary(meta_only))
        with self.assertRaises(TypeError):
            pr_budget.compute_diff_budget_metrics(123)  # type: ignore[arg-type]

    def test_preflight_cli_integration_advisory_json_text_and_validation(self) -> None:
        help_out = StringIO()
        with self.assertRaises(SystemExit) as help_exc, redirect_stdout(help_out):
            cli.main(["preflight", "--help"])
        self.assertEqual(help_exc.exception.code, 0)
        self.assertIn("--max-loc", help_out.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_repo(Path(tmp), extra_lines=10)

            def pass_runner(_req: preflight.PreflightLaneRequest) -> dict:
                return {"verdict": "pass", "findings": []}

            out_json, err_json = StringIO(), StringIO()
            with redirect_stdout(out_json), redirect_stderr(err_json):
                rc = preflight.main(
                    ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--max-loc", "5", "--allow-oversized-pr", "--json"],
                    runner=pass_runner, env={},
                )
            self.assertEqual(rc, 0)
            payload = json.loads(out_json.getvalue())
            self.assertEqual(payload["verdict"], "pass")
            self.assertEqual(payload["pr_budget"]["schema"], pr_budget.PR_BUDGET_SCHEMA)
            self.assertIs(payload["pr_budget"]["advisory"], True)
            self.assertIs(payload["pr_budget"]["within_budget"], False)
            self.assertEqual(payload["pr_budget"]["changed_loc"], 11)
            self.assertTrue(payload["pr_budget"]["recommendations"])

            out_txt, err_txt = StringIO(), StringIO()
            with redirect_stdout(out_txt), redirect_stderr(err_txt):
                rc_txt = preflight.main(
                    ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--max-loc", "5", "--allow-oversized-pr"],
                    runner=pass_runner, env={},
                )
            self.assertEqual(rc_txt, 0)
            self.assertIn("PR budget (advisory): EXCEEDED", out_txt.getvalue())
            self.assertIn("stacked PRs", out_txt.getvalue())

            out_bad, err_bad = StringIO(), StringIO()
            with redirect_stdout(out_bad), redirect_stderr(err_bad):
                rc_bad = preflight.main(
                    ["--repo-root", str(repo), "--base", "main", "--builder", "codex", "--max-loc", "0", "--json"],
                    runner=pass_runner, env={},
                )
            self.assertEqual(rc_bad, 2)
            self.assertEqual(json.loads(out_bad.getvalue())["error_code"], "INVALID_BUDGET")

    def test_doctor_pr_budget_advisory_pass_warn_skip_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Non-git directory and invalid base ref return SKIP (never FAIL).
            skip_nogit = doctor_audit_limits.check_local_pr_budget(tmp_path, base_ref="main")
            self.assertEqual(skip_nogit.status, doctor.STATUS_SKIP)
            repo = _make_repo(tmp_path, extra_lines=10)
            skip_badref = doctor_audit_limits.check_local_pr_budget(repo, base_ref="--exec=evil")
            self.assertEqual(skip_badref.status, doctor.STATUS_SKIP)
            skip_empty = doctor_audit_limits.check_local_pr_budget(repo, base_ref="HEAD")
            self.assertEqual(skip_empty.status, doctor.STATUS_SKIP)

            # Within budget -> PASS; exceeded -> WARN with stacked-PR remediation (never FAIL).
            ok_chk = doctor_audit_limits.check_local_pr_budget(repo, base_ref="main")
            self.assertEqual(ok_chk.status, doctor.STATUS_PASS)
            self.assertIn("WITHIN BUDGET", ok_chk.message)
            warn_chk = doctor_audit_limits.check_local_pr_budget(
                repo, base_ref="main", thresholds=pr_budget.PrBudgetThresholds(max_loc=5),
            )
            self.assertEqual(warn_chk.status, doctor.STATUS_WARN)
            self.assertIn("EXCEEDED", warn_chk.message)
            self.assertIn("stacked PRs", warn_chk.remediation or "")

            # End-to-end `doctor --easy --pr-budget --json` stays advisory (exit 0 on WARN).
            old_cwd = os.getcwd()
            try:
                os.chdir(repo)
                out_doc, err_doc = StringIO(), StringIO()
                with redirect_stdout(out_doc), redirect_stderr(err_doc):
                    rc_doc = doctor.main(["--easy", "--pr-budget", "--base", "main", "--max-loc", "5", "--json"])
            finally:
                os.chdir(old_cwd)
            self.assertEqual(rc_doc, 0)
            doc_payload = json.loads(out_doc.getvalue())
            budget_checks = [c for c in doc_payload["checks"] if c["name"] == "runtime.pr_budget"]
            self.assertEqual(len(budget_checks), 1)
            self.assertEqual(budget_checks[0]["status"], doctor.STATUS_WARN)
            self.assertIs(budget_checks[0]["detail"]["pr_budget"]["within_budget"], False)

    def test_gate_evaluator_attaches_advisory_pr_budget_without_changing_verdict(self) -> None:
        head_sha = "a" * 40
        base_snap = gate_reconciler.PullRequestSnapshot(
            repo="owner/repo",
            repo_id=1,
            pr_number=42,
            head_sha=head_sha,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:antigravity",),
            head_ref="feat/big",
            base_ref="main",
            updated_at="2026-01-01T00:00:00Z",
            changed_files=(
                gate_reconciler.ChangedFileMetadata(filename="src/core.py", status="modified", additions=450, deletions=250),
            ),
            check_runs=(
                {"name": "ci", "status": "completed", "conclusion": "success", "head_sha": head_sha},
                {"name": "code-mower/audit/codex", "status": "completed", "conclusion": "success", "head_sha": head_sha, "app": {"slug": "code-mower-app"}},
                {"name": "code-mower/audit/claude", "status": "completed", "conclusion": "success", "head_sha": head_sha, "app": {"slug": "code-mower-app"}},
            ),
            additions=450,
            deletions=250,
            changed_files_count=1,
        )
        verdict = gate_reconciler.default_metadata_gate_evaluator(base_snap, trusted_audit_app_slugs=("code-mower-app",))
        self.assertEqual(verdict.state, "success")
        self.assertIsNotNone(verdict.pr_budget)
        assert verdict.pr_budget is not None
        self.assertIs(verdict.pr_budget["within_budget"], False)
        self.assertIsNone(verdict.pr_budget["diff_bytes"])
        self.assertIs(verdict.pr_budget["diff_bytes_evaluated"], False)
        self.assertEqual(verdict.pr_budget["changed_loc"], 700)
        self.assertIn("EXCEEDED", verdict.pr_budget_summary or "")
        self.assertIn("diff bytes not evaluated", verdict.pr_budget_summary or "")
        self.assertIn("stacked PRs", verdict.pr_budget_summary or "")
        as_json = verdict.to_dict()
        self.assertEqual(as_json["state"], "success")
        self.assertIs(as_json["pr_budget"]["advisory"], True)

        # Shared-HEAD aggregation preserves over-budget warning from secondary PR even when primary PR is small.
        small_snap = gate_reconciler.PullRequestSnapshot(
            repo="owner/repo", repo_id=1, pr_number=10, head_sha=head_sha, state="open", draft=False,
            author="dev", labels=("builder:antigravity",), head_ref="feat/small", base_ref="release",
            updated_at="2026-01-01T00:00:00Z",
            changed_files=(gate_reconciler.ChangedFileMetadata(filename="src/core.py", status="modified", additions=5, deletions=2),),
            check_runs=base_snap.check_runs, additions=5, deletions=2, changed_files_count=1,
        )
        small_verdict = gate_reconciler.default_metadata_gate_evaluator(small_snap, trusted_audit_app_slugs=("code-mower-app",))
        self.assertIs(small_verdict.pr_budget["within_budget"], True)  # type: ignore[index]
        agg = gate_reconciler.aggregate_shared_head_verdict([small_verdict, verdict])
        self.assertEqual(agg.state, "success")
        self.assertIsNotNone(agg.pr_budget)
        assert agg.pr_budget is not None
        self.assertEqual(agg.pr_budget["schema"], gate_reconciler.PR_BUDGET_AGGREGATE_SCHEMA)
        self.assertIs(agg.pr_budget["within_budget"], False)
        self.assertEqual(agg.pr_budget["by_pr"]["10"]["schema"], pr_budget.PR_BUDGET_SCHEMA)
        self.assertEqual(agg.pr_budget["by_pr"]["42"]["schema"], pr_budget.PR_BUDGET_SCHEMA)
        self.assertIn("PR #42", agg.pr_budget_summary or "")
        self.assertIn("EXCEEDED", agg.pr_budget_summary or "")

        # Filename-only changed_files without explicit line counts must not fabricate 0 LOC -> WITHIN BUDGET.
        names_only_snap = gate_reconciler.PullRequestSnapshot(
            repo="owner/repo", repo_id=1, pr_number=99, head_sha=head_sha, state="open", draft=False,
            author="dev", labels=("builder:antigravity",), head_ref="feat/names", base_ref="main",
            updated_at="2026-01-01T00:00:00Z", changed_files=("a.py",), check_runs=base_snap.check_runs,
        )
        names_only_verdict = gate_reconciler.default_metadata_gate_evaluator(
            names_only_snap, trusted_audit_app_slugs=("code-mower-app",),
        )
        self.assertEqual(names_only_verdict.state, "success")
        self.assertIsNone(names_only_verdict.pr_budget)

        # Negative ChangedFileMetadata counts must degrade to pr_budget=None without crashing gate evaluation.
        neg_snap = gate_reconciler.PullRequestSnapshot(
            repo="owner/repo", repo_id=1, pr_number=100, head_sha=head_sha, state="open", draft=False,
            author="dev", labels=("builder:antigravity",), head_ref="feat/neg", base_ref="main",
            updated_at="2026-01-01T00:00:00Z",
            changed_files=(gate_reconciler.ChangedFileMetadata(filename="a.py", status="modified", additions=-1, deletions=0),),
            check_runs=base_snap.check_runs,
        )
        neg_verdict = gate_reconciler.default_metadata_gate_evaluator(
            neg_snap, trusted_audit_app_slugs=("code-mower-app",),
        )
        self.assertEqual(neg_verdict.state, "success")
        self.assertIsNone(neg_verdict.pr_budget)

        # Shared-HEAD aggregate with one passing PR and one unevaluated PR must not claim unconditional within_budget=True.
        partial_agg = gate_reconciler.aggregate_shared_head_verdict([small_verdict, names_only_verdict])
        self.assertIsNotNone(partial_agg.pr_budget)
        assert partial_agg.pr_budget is not None
        self.assertIsNone(partial_agg.pr_budget["within_budget"])
        self.assertIs(partial_agg.pr_budget["complete"], False)
        self.assertEqual(partial_agg.pr_budget["unevaluated_prs"], [99])
        self.assertIn("incomplete (PR #99 unevaluated)", partial_agg.pr_budget_summary or "")

        # _build_snapshot() must preserve missing per-file counts via has_line_counts=False so budget is omitted.
        class _StubClient:
            actions_read_enabled = False
            def list_check_runs(self, _slug: str, _sha: str):
                return list(base_snap.check_runs)
            def list_commit_statuses(self, _slug: str, _sha: str):
                return []
            def list_pull_files_metadata(self, _slug: str, _pr: int):
                return [{"filename": "src/a.py", "status": "modified"}]
            def list_issue_comments(self, _slug: str, _pr: int):
                return []

        reconciler = gate_reconciler.Reconciler(client=_StubClient())  # type: ignore[arg-type]
        built = reconciler._build_snapshot(
            "owner/repo",
            {
                "number": 101, "state": "open", "draft": False, "user": {"login": "dev"},
                "labels": [{"name": "builder:antigravity"}], "changed_files": 1,
                "head": {"sha": head_sha, "ref": "feat/x"},
                "base": {"ref": "main", "repo": {"id": 1, "default_branch": "main", "private": False}},
            },
        )
        self.assertIsNotNone(built.changed_files)
        assert built.changed_files is not None
        self.assertIs(built.changed_files[0].has_line_counts, False)  # type: ignore[union-attr]
        built_verdict = gate_reconciler.default_metadata_gate_evaluator(
            built, trusted_audit_app_slugs=("code-mower-app",),
        )
        self.assertEqual(built_verdict.state, "success")
        self.assertIsNone(built_verdict.pr_budget)

        # Direct ChangedFileMetadata(filename=...) without counts sets has_line_counts=False; explicit 0/0 sets True.
        omitted_entry = gate_reconciler.ChangedFileMetadata(filename="app.py")
        explicit_zero = gate_reconciler.ChangedFileMetadata(filename="app.py", additions=0, deletions=0)
        self.assertIs(omitted_entry.has_line_counts, False)
        self.assertEqual((omitted_entry.additions, omitted_entry.deletions), (0, 0))
        self.assertIs(explicit_zero.has_line_counts, True)
        omitted_snap = gate_reconciler.PullRequestSnapshot(
            repo="owner/repo", repo_id=1, pr_number=102, head_sha=head_sha, state="open", draft=False,
            author="dev", labels=("builder:antigravity",), head_ref="feat/omitted", base_ref="main",
            updated_at="2026-01-01T00:00:00Z", changed_files=(omitted_entry,), check_runs=base_snap.check_runs,
        )
        self.assertIsNone(
            gate_reconciler.default_metadata_gate_evaluator(omitted_snap, trusted_audit_app_slugs=("code-mower-app",)).pr_budget
        )

        # Custom budget_thresholds wire through Reconciler + github-app CLI env/flags and reconcile --once text output.
        custom_thresholds = gate_cli.resolve_pr_budget_thresholds(
            env={"CODE_MOWER_PR_BUDGET_MAX_FILES": "2"}, max_loc=5, max_files=None,
        )
        self.assertEqual(custom_thresholds, pr_budget.PrBudgetThresholds(max_loc=5, max_files=2))
        custom_reconciler = gate_reconciler.Reconciler(
            client=_StubClient(),  # type: ignore[arg-type]
            trusted_audit_app_slugs=("code-mower-app",),
            budget_thresholds=custom_thresholds,
        )
        custom_verdict = custom_reconciler._evaluator(small_snap)
        self.assertEqual(custom_verdict.state, "success")
        self.assertIsNotNone(custom_verdict.pr_budget)
        assert custom_verdict.pr_budget is not None
        self.assertIs(custom_verdict.pr_budget["within_budget"], False)

        class _StubPollReconciler:
            def poll_once(self, *, repos=None, force=False):
                return gate_reconciler.PollSweepReport(
                    schema="code_mower.githubAppPollSweep.v1",
                    profile="shadow",
                    observed_at="2026-01-01T00:00:00Z",
                    halted=False,
                    repositories=(
                        gate_reconciler.RepoPollResult(
                            repo="owner/repo", status="reconciled", not_modified=False, etag=None, open_pr_count=1,
                            pr_results=(
                                gate_reconciler.PrReconcileResult(
                                    repo="owner/repo", pr_number=10, head_sha=head_sha, source="poll",
                                    profile="shadow", status="shadow_observed", verdict=custom_verdict,
                                ),
                            ),
                        ),
                    ),
                )

        out_rec, err_rec = StringIO(), StringIO()
        with redirect_stdout(out_rec), redirect_stderr(err_rec):
            rc_rec = gate_cli.main(["reconcile", "--once"], reconciler=_StubPollReconciler())  # type: ignore[arg-type]
        self.assertEqual(rc_rec, 0)
        self.assertIn("advisory: owner/repo#10: PR budget (advisory): EXCEEDED", out_rec.getvalue())
        self.assertIn("stacked PRs", out_rec.getvalue())


if __name__ == "__main__":
    unittest.main()
