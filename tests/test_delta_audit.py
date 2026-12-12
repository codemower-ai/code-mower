"""Stdlib unittest suite for stateful delta re-auditing (#1176)."""

from __future__ import annotations

import base64
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from code_mower import audit_publication, claude_audit_pr, delta_audit

SHA_A, SHA_B, SHA_C = "a" * 40, "b" * 40, "c" * 40


def _marker(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return f"<!-- CODE_MOWER_AUDIT_FINDINGS: {base64.urlsafe_b64encode(raw).decode('ascii')} -->"


def _comment(body: str, author: str = "claude-audit-bot[bot]") -> dict:
    return {"user": {"login": author}, "body": body}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(repo: Path) -> str:
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


class DeltaAuditTests(unittest.TestCase):
    def test_round1_empty_comments_and_backwards_compat(self) -> None:
        self.assertEqual(delta_audit.extract_prior_findings_from_comments([], lane="claude", current_head_sha=SHA_B), (None, (), False, True, None))
        self.assertEqual(delta_audit.render_delta_audit_section(delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=None)), "")
        kwargs = dict(repo="owner/repo", pr_number=1, head_sha=SHA_B, base_ref="origin/main", branch_name="feat/x", title="T", diff_stat="1 file", diff_text="+a", was_truncated=False)
        with mock.patch.object(claude_audit_pr.secrets, "token_hex", return_value="0011223344556677"):
            self.assertEqual(claude_audit_pr._review_prompt(**kwargs), claude_audit_pr._review_prompt(**kwargs, delta_context_text=""))

    def test_extract_prior_findings_sorting_filtering_trust_and_truncation(self) -> None:
        prior = f"Head SHA: `{SHA_A}`\n" + _marker({
            "schema": "code_mower.auditFindings.v1", "lane": "claude", "complete": True,
            "findings": [
                {"finding_id": "F3", "severity": "P2", "file": "src/b.py", "line": 20, "title": "Second P2"},
                {"finding_id": "F1", "severity": "P0", "file": "src/a.py", "line": 5, "title": "Critical bug"},
                {"finding_id": "F2", "severity": "P2", "file": "src/c.py", "line": 8, "title": "First P2"},
                {"finding_id": "F4", "severity": "P3", "file": "src/d.py", "line": 1, "title": "Minor nit"},
            ],
        })
        wrong_lane = f"Head SHA: `{SHA_A}`\n" + _marker({"schema": "codeMower.auditFindings.v1", "lane": "codex", "complete": True, "findings": [{"finding_id": "F9", "severity": "P0", "file": "x.py", "line": 1, "title": "Other"}]})
        same_head = f"Head SHA: `{SHA_B}`\n" + _marker({"schema": "codeMower.auditFindings.v1", "lane": "claude", "complete": True, "findings": [{"finding_id": "F8", "severity": "P0", "file": "x.py", "line": 1, "title": "Current"}]})
        spoofed = f"Head SHA: `{SHA_C}`\n" + _marker({"schema": "codeMower.auditFindings.v1", "lane": "claude", "complete": True, "findings": [{"finding_id": "F7", "severity": "P0", "file": "x.py", "line": 1, "title": "Spoofed"}]})
        res = delta_audit.extract_prior_findings_from_comments(
            [_comment(prior), _comment(wrong_lane), _comment(same_head), _comment(spoofed, author="untrusted-user")],
            lane="claude", current_head_sha=SHA_B, max_findings=3, trusted_authors=("claude-audit-bot[bot]",),
        )
        self.assertEqual((res.prev_head_sha, res.truncated), (SHA_A, True))
        self.assertEqual([(f.severity, f.finding_id) for f in res.findings], [("P0", "F1"), ("P2", "F2"), ("P2", "F3")])

    def test_malformed_oversized_and_superseding_pass_comments(self) -> None:
        oversized = "<!-- CODE_MOWER_AUDIT_FINDINGS: " + ("A" * (delta_audit.MAX_MARKER_TOKEN_BYTES + 10)) + " -->"
        dup_key = base64.urlsafe_b64encode(b'{"schema":"code_mower.auditFindings.v1","lane":"claude","lane":"claude","findings":[]}').decode("ascii")
        bad = [
            _comment(f"Head SHA: `{SHA_A}`\n<!-- CODE_MOWER_AUDIT_FINDINGS: !!!not-b64!!! -->"),
            _comment(f"Head SHA: `{SHA_A}`\n{oversized}"),
            _comment(f"Head SHA: `{SHA_A}`\n<!-- CODE_MOWER_AUDIT_FINDINGS: {dup_key} -->"),
            _comment(f"Head SHA: `{SHA_A}`\n" + _marker({"schema": "wrong.v1", "lane": "claude", "findings": []})),
            _comment(f"Head SHA: `{SHA_A}`\n" + _marker({"schema": ["bad"], "lane": "claude", "findings": []})),
            _comment(f"Head SHA: `{SHA_A}`\n" + _marker({"schema": {"nested": True}, "lane": ["claude"], "findings": []})),
            _comment(f"Head SHA: `{SHA_A}`\n" + _marker({"schema": "code_mower.auditFindings.v1", "lane": "claude", "head_sha": SHA_C, "findings": []})),
        ]
        self.assertEqual(delta_audit.extract_prior_findings_from_comments(bad, lane="claude", current_head_sha=SHA_B), (None, (), False, True, None))
        older = _comment(f"Head SHA: `{SHA_A}`\n" + _marker({"schema": "codeMower.auditFindings.v1", "lane": "claude", "complete": True, "findings": [{"finding_id": "F1", "severity": "P1", "file": "a.py", "line": 2, "title": "Old"}]}))
        unhashable_newer = _comment(f"Head SHA: `{SHA_C}`\n" + _marker({"schema": ["bad"], "lane": "claude", "findings": []}))
        self.assertEqual(delta_audit.extract_prior_findings_from_comments([older, unhashable_newer], lane="claude", current_head_sha=SHA_B).prev_head_sha, SHA_A)
        newer = _comment(f"Head SHA: `{SHA_C}`\nClaude Audit: PASS\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->")
        self.assertEqual(delta_audit.extract_prior_findings_from_comments([older, newer], lane="claude", current_head_sha=SHA_B), (SHA_C, (), False, True, "PASS"))
        corrupt_blocked = _comment(f"Head SHA: `{SHA_C}`\n<!-- CODE_MOWER_AUDIT_FINDINGS: !!!corrupt!!! -->\n<!-- CLAUDE_AUDIT_STATE: claude-audit-blocked -->")
        older_pass = _comment(f"Head SHA: `{SHA_A}`\nClaude Audit: PASS\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->")
        self.assertEqual(
            delta_audit.extract_prior_findings_from_comments([older_pass, corrupt_blocked], lane="claude", current_head_sha=SHA_B),
            (SHA_C, (), False, False, "BLOCKED"),
        )

    def test_publication_comment_extraction(self) -> None:
        val = {
            "schema": audit_publication.SCHEMA, "repository_id": 1, "pr_number": 7,
            "head_sha_start": SHA_A, "head_sha_end": SHA_A, "lane": "claude", "verdict": "BLOCKED",
            "created_at": 1700000000, "source_run_id": 10, "source_run_attempt": 1, "source_job_id": 20,
            "findings": [{"finding_id": "F1", "severity": "P1", "file": "src/x.py", "line": 9, "title": "Missing check"}],
            "findings_total": 2, "findings_truncated": True,
        }
        body = audit_publication.render(val, {"id": 99, "head_sha": SHA_C}, 123)
        res = delta_audit.extract_prior_findings_from_comments([_comment(body, author="github-actions[bot]")], lane="claude", current_head_sha=SHA_B, trusted_authors=("github-actions[bot]",))
        self.assertEqual((res.prev_head_sha, res.truncated, res.findings_available, res.prior_verdict, res.findings[0].finding_id), (SHA_A, True, True, "BLOCKED", "F1"))

        meta_only_blocked = {k: v for k, v in val.items() if k not in {"findings", "findings_total", "findings_truncated"}}
        blocked_body = audit_publication.render(meta_only_blocked, {"id": 100, "head_sha": SHA_C}, 124)
        res_unavail = delta_audit.extract_prior_findings_from_comments([_comment(blocked_body, author="github-actions[bot]")], lane="claude", current_head_sha=SHA_B, trusted_authors=("github-actions[bot]",))
        self.assertEqual((res_unavail.prev_head_sha, res_unavail.findings, res_unavail.findings_available, res_unavail.prior_verdict), (SHA_A, (), False, "BLOCKED"))
        rendered_unavail = delta_audit.render_delta_audit_section(delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, findings_available=False, prior_verdict="BLOCKED"))
        self.assertIn("structured findings were not available", rendered_unavail)
        self.assertNotIn("None recorded for the prior round", rendered_unavail)

    def test_git_delta_linear_truncated_force_push_and_invalid_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            sha1 = _init_repo(repo)
            (repo / "app.py").write_text("x = 1\ny = 'café' * 40\n", encoding="utf-8")
            (repo / "new.py").write_text("z = 3\n", encoding="utf-8")
            _git(repo, "add", "app.py", "new.py")
            _git(repo, "commit", "-q", "-m", "second")
            sha2 = _git(repo, "rev-parse", "HEAD")

            delta = delta_audit.compute_incremental_delta(repo, prev_sha=sha1, head_sha=sha2)
            self.assertEqual((delta.history_rewritten, delta.changed_files, delta.truncated), (False, ("app.py", "new.py"), False))
            self.assertIn("+z = 3", delta.diff_text)

            clipped = delta_audit.compute_incremental_delta(repo, prev_sha=sha1, head_sha=sha2, max_diff_bytes=80)
            self.assertEqual((clipped.history_rewritten, clipped.truncated), (False, True))
            self.assertLessEqual(clipped.diff_bytes, 80)

            (repo / "latin.txt").write_bytes(b"\xff" * 40 + b"\n")
            _git(repo, "add", "latin.txt")
            _git(repo, "commit", "-q", "-m", "non-utf8")
            sha3 = _git(repo, "rev-parse", "HEAD")
            non_utf8 = delta_audit.compute_incremental_delta(repo, prev_sha=sha2, head_sha=sha3, max_diff_bytes=30)
            self.assertEqual((non_utf8.history_rewritten, non_utf8.truncated), (False, True))
            self.assertLessEqual(len(non_utf8.diff_text.encode("utf-8")), 30)
            self.assertLessEqual(non_utf8.diff_bytes, 30)
            dec_text, dec_bytes, dec_trunc = delta_audit._decode_utf8_bounded(b"\xff" * 10, max_bytes=20, truncated=False)
            self.assertTrue(dec_trunc and dec_bytes == len(dec_text.encode("utf-8")) <= 20)

            _git(repo, "checkout", "-q", "--orphan", "rewritten")
            (repo / "other.py").write_text("ok = True\n", encoding="utf-8")
            _git(repo, "add", "other.py")
            _git(repo, "commit", "-q", "-m", "rewritten")
            sha_rewritten = _git(repo, "rev-parse", "HEAD")

            prior_c = _comment(f"Head SHA: `{sha1}`\n" + _marker({"schema": "code_mower.auditFindings.v1", "lane": "claude", "complete": True, "findings": [{"finding_id": "F1", "severity": "P1", "file": "app.py", "line": 1, "title": "Fix bug"}]}))
            ctx = delta_audit.build_delta_audit_context([prior_c], repo_path=repo, lane="claude", current_head_sha=sha_rewritten)
            self.assertTrue(ctx.delta is not None and ctx.delta.history_rewritten and ctx.delta.diff_text == "")
            rendered = delta_audit.render_delta_audit_section(ctx)
            self.assertIn("History was rewritten", rendered)
            self.assertIn("Fix bug", rendered)

            for bad in ("--exec=evil", "HEAD", "abc123", "A" * 40, f"{sha1}..{sha2}"):
                with self.assertRaises(ValueError):
                    delta_audit.compute_incremental_delta(repo, prev_sha=bad, head_sha=sha2)

    def test_render_safety_and_claude_prompt_graceful_degradation(self) -> None:
        finding = delta_audit.PriorFinding(finding_id="F1\n## Inject", severity="P1", file="src/a.py\n<!--x-->", line=7, title="Bad\x1b[31m\x00\n## Ignore `code`")
        delta = delta_audit.IncrementalDelta(prev_sha=SHA_A, head_sha=SHA_B, history_rewritten=False, changed_files=("src/a.py",), diff_text="+````\n+payload\n+````\n", diff_bytes=20, truncated=True)
        section = delta_audit.render_delta_audit_section(delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, prior_findings=(finding,), findings_truncated=True, delta=delta))
        self.assertIn("`````diff\n+````\n+payload\n+````\n`````", section)
        for forbidden in ("\x00", "\x1b", "<!--"):
            self.assertNotIn(forbidden, section)
        self.assertIn("Prior findings truncated", section)
        self.assertIn("Incremental diff truncated at 20 bytes", section)
        finding_line = next(line for line in section.splitlines() if line.startswith("- [P1]"))
        self.assertNotIn("`", finding_line)

        data_only = delta_audit.render_delta_audit_section(
            delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, prior_findings=(finding,), findings_truncated=True, delta=delta),
            include_guidance=False,
        )
        self.assertNotIn("### Reviewer Guidance", data_only)
        with mock.patch.object(claude_audit_pr.secrets, "token_hex", return_value="deadbeef11223344"):
            prompt = claude_audit_pr._review_prompt(repo="owner/repo", pr_number=1, head_sha=SHA_B, base_ref="origin/main", branch_name="feat/x", title="T", diff_stat="1 file", diff_text="+a", was_truncated=False, delta_context_text=data_only)
        begin_tok = "----- BEGIN PRIOR ROUND DELTA CONTEXT [deadbeef11223344] -----"
        end_tok = "----- END PRIOR ROUND DELTA CONTEXT [deadbeef11223344] -----"
        before_data, rest = prompt.split(f"\n{begin_tok}\n", 1)
        inside_data, _ = rest.split(f"\n{end_tok}\n", 1)
        self.assertIn(delta_audit.DELTA_AUDIT_REVIEWER_GUIDANCE, before_data)
        self.assertNotIn(delta_audit.DELTA_AUDIT_REVIEWER_GUIDANCE, inside_data)
        self.assertIn("- [P1] F1", inside_data)
        self.assertIn("+payload", inside_data)
        with mock.patch.object(claude_audit_pr, "fetch_issue_comments", side_effect=RuntimeError("boom")):
            self.assertEqual(claude_audit_pr._delta_audit_context("owner/repo", 1, local_repo=Path("."), head_sha=SHA_B, token="tok"), "")

    def test_claude_cli_delta_context_flag_and_env(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("CODE_MOWER_DELTA_AUDIT_CONTEXT", None)
            self.assertFalse(claude_audit_pr._parse_args(["--repo", "o/r", "--pr", "1"]).delta_context)
            self.assertTrue(claude_audit_pr._parse_args(["--repo", "o/r", "--pr", "1", "--delta-context"]).delta_context)
        with mock.patch.dict("os.environ", {"CODE_MOWER_DELTA_AUDIT_CONTEXT": "1"}, clear=False):
            self.assertTrue(claude_audit_pr._parse_args(["--repo", "o/r", "--pr", "1"]).delta_context)

    def test_convergence_metrics_round1_round2_unavailable_dupes_and_validation(self) -> None:
        r1 = delta_audit.compute_convergence_metrics(
            None, ["F1", "F2"], current_verdict="BLOCKED", round_number=1
        )
        self.assertEqual(r1.schema, "code_mower.deltaConvergence.v1")
        self.assertEqual(
            (r1.prior_head_sha, r1.history_rewritten, r1.findings_available, r1.prior_finding_count,
             r1.current_finding_count, r1.recurring_finding_count, r1.resolved_finding_count,
             r1.new_finding_count, r1.current_verdict, r1.round_number),
            (None, False, True, 0, 2, 0, 0, 2, "BLOCKED", 1),
        )

        prior_ctx = delta_audit.DeltaAuditContext(
            lane="codex", current_head_sha=SHA_B, prev_head_sha=SHA_A,
            prior_findings=(
                delta_audit.PriorFinding("F1", "P1", "src/secret_path.py", 10, "Secret title one"),
                delta_audit.PriorFinding("F2", "P2", "src/other.py", 20, "Secret title two"),
            ),
            delta=delta_audit.IncrementalDelta(prev_sha=SHA_A, head_sha=SHA_B, history_rewritten=True),
        )
        r2 = delta_audit.compute_convergence_metrics(
            prior_ctx, ["F2", "F2", " F3 ", "F3"], current_verdict="BLOCKED", round_number=2
        )
        self.assertEqual(
            (r2.prior_head_sha, r2.history_rewritten, r2.findings_available, r2.prior_finding_count,
             r2.current_finding_count, r2.recurring_finding_count, r2.resolved_finding_count,
             r2.new_finding_count, r2.current_verdict, r2.round_number),
            (SHA_A, True, True, 2, 2, 1, 1, 1, "BLOCKED", 2),
        )
        payload = json.dumps(r2.to_dict())
        self.assertEqual(json.loads(payload)["schema"], "code_mower.deltaConvergence.v1")
        for private_token in ("Secret title", "secret_path.py", "F1", "F2", "F3"):
            self.assertNotIn(private_token, payload)

        unavail_ctx = delta_audit.DeltaAuditContext(
            lane="codex", current_head_sha=SHA_B, prev_head_sha=SHA_A,
            findings_available=False, prior_verdict="BLOCKED",
        )
        r2_unavail = delta_audit.compute_convergence_metrics(
            unavail_ctx, ["F9"], current_verdict="PASS"
        )
        self.assertFalse(r2_unavail.findings_available)
        self.assertEqual(r2_unavail.current_finding_count, 1)
        self.assertIsNone(r2_unavail.prior_finding_count)
        self.assertIsNone(r2_unavail.recurring_finding_count)
        self.assertIsNone(r2_unavail.resolved_finding_count)
        self.assertIsNone(r2_unavail.new_finding_count)
        self.assertIsNone(r2_unavail.round_number)

        trunc_ctx = delta_audit.DeltaAuditContext(
            lane="codex", current_head_sha=SHA_B, prev_head_sha=SHA_A,
            prior_findings=(delta_audit.PriorFinding("F1", "P1", "a.py", 1, "Truncated"),),
            findings_truncated=True, findings_available=True, prior_verdict="BLOCKED",
        )
        r2_trunc = delta_audit.compute_convergence_metrics(trunc_ctx, ["F1"], current_verdict="BLOCKED")
        self.assertFalse(r2_trunc.findings_available)
        self.assertIsNone(r2_trunc.prior_finding_count)
        self.assertEqual(r2_trunc.current_finding_count, 1)

        for bad_verdict in ("pass", "UNKNOWN", "", 123, ["PASS"]):
            with self.assertRaises(ValueError):
                delta_audit.compute_convergence_metrics(None, [], current_verdict=bad_verdict)  # type: ignore[arg-type]
        for bad_round in (True, False, 0, -1, 1.5, "2"):
            with self.assertRaises(ValueError):
                delta_audit.compute_convergence_metrics(None, [], current_verdict="PASS", round_number=bad_round)  # type: ignore[arg-type]
        for bad_ids in ("F1", b"F1", [""], ["  "], [123]):
            with self.assertRaises(ValueError):
                delta_audit.compute_convergence_metrics(None, bad_ids, current_verdict="PASS")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            delta_audit.compute_convergence_metrics("not-a-ctx", [], current_verdict="PASS")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            delta_audit.DeltaConvergenceMetrics(
                prior_head_sha=SHA_A, history_rewritten=False, findings_available=False,
                prior_finding_count=0, current_finding_count=0, recurring_finding_count=None,
                resolved_finding_count=None, new_finding_count=None, current_verdict="PASS",
            )

    def test_round1_exhaustive_and_delta_scoped_prompt_guidance(self) -> None:
        self.assertIn("enumerate ALL distinct P0/P1/P2 findings", delta_audit.ROUND1_EXHAUSTIVE_REVIEW_GUIDANCE)
        self.assertIn("no artificial count cap", delta_audit.ROUND1_EXHAUSTIVE_REVIEW_GUIDANCE)
        self.assertNotIn(f"up to {audit_publication.MAX_FINDINGS}", delta_audit.ROUND1_EXHAUSTIVE_REVIEW_GUIDANCE)
        self.assertIn("unchanged caller or consumer line", delta_audit.DELTA_AUDIT_REVIEWER_GUIDANCE)
        self.assertIn("audit the full PR diff", delta_audit.DELTA_AUDIT_FULL_DIFF_FALLBACK_GUIDANCE)
        self.assertNotIn(f"up to {audit_publication.MAX_FINDINGS}", delta_audit.DELTA_AUDIT_FULL_DIFF_FALLBACK_GUIDANCE)

        from code_mower import policy_profiles
        base_a, base_b = "1" * 40, "2" * 40
        pol_a = delta_audit.compute_policy_digest(policy_profile="team", decision_context="DEC-1 active")
        pol_b = delta_audit.compute_policy_digest(policy_profile="regulated", decision_context="DEC-1 active")
        self.assertNotEqual(pol_a, pol_b)
        same_name_strict = policy_profiles.PolicyProfile(
            name="team", blocking_severities=("P0", "P1"), advisory_severities=("P2", "P3"),
            default_fail_on="P1", require_independent_peers=1,
        )
        same_name_wide = policy_profiles.PolicyProfile(
            name="team", blocking_severities=("P0", "P1", "P2"), advisory_severities=("P3",),
            default_fail_on="P2", require_independent_peers=1,
        )
        self.assertNotEqual(
            delta_audit.compute_policy_digest(policy_profile=same_name_strict),
            delta_audit.compute_policy_digest(policy_profile=same_name_wide),
        )
        self.assertNotEqual(
            delta_audit.compute_policy_digest(policy_profile="team", path_profile_rules={"auth/": "regulated"}),
            delta_audit.compute_policy_digest(policy_profile="team", path_profile_rules={"src/": "regulated"}),
        )
        intact = delta_audit.IncrementalDelta(prev_sha=SHA_A, head_sha=SHA_B, history_rewritten=False, changed_files=("a.py",), diff_text="+x\n", diff_bytes=3)
        blocker = (delta_audit.PriorFinding("F1", "P1", "a.py", 1, "Bug"),)
        usable_ctx = delta_audit.DeltaAuditContext(
            lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, delta=intact,
            prior_verdict="BLOCKED", prior_findings=blocker,
            prior_base_sha=base_a, current_base_sha=base_a,
            prior_policy_digest=pol_a, current_policy_digest=pol_a,
        )
        self.assertTrue(delta_audit.is_incremental_delta_usable(usable_ctx))
        self.assertIn(delta_audit.DELTA_AUDIT_REVIEWER_GUIDANCE, delta_audit.render_delta_audit_section(usable_ctx))
        for fallback_ctx in (
            delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, delta=intact, prior_verdict="PASS", prior_findings=(), prior_base_sha=base_a, current_base_sha=base_a, prior_policy_digest=pol_a, current_policy_digest=pol_a),
            delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, delta=intact, prior_verdict="BLOCKED", prior_findings=(), prior_base_sha=base_a, current_base_sha=base_a, prior_policy_digest=pol_a, current_policy_digest=pol_a),
            delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, delta=intact, prior_verdict="BLOCKED", prior_findings=blocker, prior_policy_digest=pol_a, current_policy_digest=pol_a),
            delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, delta=intact, prior_verdict="BLOCKED", prior_findings=blocker, prior_base_sha=base_a, current_base_sha=base_b, prior_policy_digest=pol_a, current_policy_digest=pol_a),
            delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, delta=intact, prior_verdict="BLOCKED", prior_findings=blocker, prior_base_sha=base_a, current_base_sha=base_a),
            delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, delta=intact, prior_verdict="BLOCKED", prior_findings=blocker, prior_base_sha=base_a, current_base_sha=base_a, prior_policy_digest=pol_a, current_policy_digest=pol_b),
            delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, delta=delta_audit.IncrementalDelta(prev_sha=SHA_A, head_sha=SHA_B, history_rewritten=True), prior_verdict="BLOCKED", prior_findings=blocker, prior_base_sha=base_a, current_base_sha=base_a, prior_policy_digest=pol_a, current_policy_digest=pol_a),
            delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, delta=delta_audit.IncrementalDelta(prev_sha=SHA_A, head_sha=SHA_B, history_rewritten=False, truncated=True), prior_verdict="BLOCKED", prior_findings=blocker, prior_base_sha=base_a, current_base_sha=base_a, prior_policy_digest=pol_a, current_policy_digest=pol_a),
            delta_audit.DeltaAuditContext(lane="claude", current_head_sha=SHA_B, prev_head_sha=SHA_A, findings_available=False, prior_verdict="BLOCKED", prior_base_sha=base_a, current_base_sha=base_a, prior_policy_digest=pol_a, current_policy_digest=pol_a),
        ):
            self.assertFalse(delta_audit.is_incremental_delta_usable(fallback_ctx))
            rendered = delta_audit.render_delta_audit_section(fallback_ctx)
            self.assertIn(delta_audit.DELTA_AUDIT_FULL_DIFF_FALLBACK_GUIDANCE, rendered)
            self.assertNotIn(delta_audit.DELTA_AUDIT_REVIEWER_GUIDANCE, rendered)

        kwargs = dict(repo="owner/repo", pr_number=1, head_sha=SHA_B, base_ref="origin/main", branch_name="feat/x", title="T", diff_stat="1 file", diff_text="+a", was_truncated=False)
        r1_prompt = claude_audit_pr._review_prompt(**kwargs)
        self.assertIn(delta_audit.ROUND1_EXHAUSTIVE_REVIEW_GUIDANCE, r1_prompt)
        self.assertNotIn(delta_audit.DELTA_AUDIT_REVIEWER_GUIDANCE, r1_prompt)
        delta_prompt = claude_audit_pr._review_prompt(**kwargs, delta_context_text="## Prior Round Context\n- [P1] F1", delta_usable=True)
        self.assertIn(delta_audit.DELTA_AUDIT_REVIEWER_GUIDANCE, delta_prompt)
        self.assertNotIn(delta_audit.ROUND1_EXHAUSTIVE_REVIEW_GUIDANCE, delta_prompt)
        self.assertIn("updated blocker policy or expired decision overrides", delta_audit.DELTA_AUDIT_REVIEWER_GUIDANCE)
        self.assertFalse(delta_audit.is_incremental_delta_usable(usable_ctx, policy_context_unchanged=False))
        fb_prompt = claude_audit_pr._review_prompt(**kwargs, delta_context_text="## Prior Round Context\n- [P1] F1", delta_usable=False)
        self.assertIn(delta_audit.DELTA_AUDIT_FULL_DIFF_FALLBACK_GUIDANCE, fb_prompt)
        self.assertNotIn(delta_audit.DELTA_AUDIT_REVIEWER_GUIDANCE, fb_prompt)

        # Round-trip: generated direct audit comment activates delta narrowing on matching base_sha + policy_digest,
        # and stage-to-publish preserves both on v1.10 SUPPORT_PATH while omitting both on v1.8/v1.9 SUPPORT_PATH.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            sha1 = _init_repo(repo)
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-q", "-m", "fix")
            sha2 = _git(repo, "rev-parse", "HEAD")
            parsed = claude_audit_pr.parse_structured_claude_verdict(
                {
                    "schema": claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "verdict": "blocked",
                    "summary": "One real bug.", "findings": [{"severity": "P1", "title": "Fix bug", "file": "app.py", "line": 1, "detail": "Concrete defect."}],
                },
                base_sha=base_a,
                policy_digest=pol_a,
            )
            direct_body = claude_audit_pr.format_comment(parsed, sha1)
            marker_items, marker_incomplete = audit_publication._extract_marker_findings(direct_body)
            self.assertEqual((len(marker_items), marker_incomplete), (1, False))
            ctx_match = delta_audit.build_delta_audit_context([_comment(direct_body)], repo_path=repo, lane="claude", current_head_sha=sha2, current_base_sha=base_a, current_policy_digest=pol_a)
            ctx_base_mismatch = delta_audit.build_delta_audit_context([_comment(direct_body)], repo_path=repo, lane="claude", current_head_sha=sha2, current_base_sha=base_b, current_policy_digest=pol_a)
            ctx_policy_mismatch = delta_audit.build_delta_audit_context([_comment(direct_body)], repo_path=repo, lane="claude", current_head_sha=sha2, current_base_sha=base_a, current_policy_digest=pol_b)
            self.assertTrue(delta_audit.is_incremental_delta_usable(ctx_match))
            self.assertFalse(delta_audit.is_incremental_delta_usable(ctx_base_mismatch))
            self.assertFalse(delta_audit.is_incremental_delta_usable(ctx_policy_mismatch))
            # Same-head retry must never narrow using an older blocked round (both direct and sealed comments).
            same_head_direct = claude_audit_pr.format_comment(parsed, sha2)
            ctx_retry_direct = delta_audit.build_delta_audit_context(
                [_comment(direct_body), _comment(same_head_direct)],
                repo_path=repo, lane="claude", current_head_sha=sha2, current_base_sha=base_a, current_policy_digest=pol_a,
            )
            self.assertTrue(ctx_retry_direct.same_head_retry)
            self.assertFalse(delta_audit.is_incremental_delta_usable(ctx_retry_direct))
            # Stage-to-publish round-trip: v1.10 SUPPORT_PATH preserves base_sha + policy_digest,
            # while v1.8/v1.9 SUPPORT_PATH omits both so older default-branch consumers never refuse the payload.
            import time as _time
            from datetime import datetime, timezone
            now_ts = int(_time.time())
            now_iso = datetime.fromtimestamp(now_ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            local_art = {
                "schema": "code_mower.auditVerdictArtifact.v1",
                "repo": "owner/repo", "lane_id": "claude-audit", "pr_number": 7,
                "base_sha": base_a, "policy_digest": pol_a,
                "head_sha_start": sha1, "head_sha_end": sha1, "verdict": "BLOCKED",
                "trailer": claude_audit_pr.BLOCKED_TRAILER, "comment_body": direct_body,
                "created_at": now_iso, "source_run_id": 10, "source_run_attempt": 1, "source_job_id": 20,
            }
            class _StageIO:
                repo = "owner/repo"
                def request(self, path, method="GET", body=None):
                    if path == "":
                        return {"id": 1, "full_name": "owner/repo", "default_branch": "main"}
                    if path == "/pulls/7":
                        return {"number": 7, "state": "open", "base": {"ref": "main", "repo": {"id": 1}}, "head": {"sha": sha1, "repo": {"id": 1}}}
                    raise AssertionError(path)
                def pages(self, path, key):
                    if path == "/actions/runs/10/attempts/1/jobs":
                        return [{"id": 20, "run_id": 10, "run_attempt": 1, "name": "audit (claude)", "status": "in_progress", "runner_name": "r1"}]
                    raise AssertionError(path)

            support_v110 = repo / "support-v110"
            (support_v110 / "tools").mkdir(parents=True)
            (support_v110 / "tools" / "audit_publication.py").write_text(
                (Path(audit_publication.__file__).resolve()).read_text(encoding="utf-8"), encoding="utf-8",
            )
            (support_v110 / "code-mower.yml").write_text("publication:\n  include_structured_findings: true\n", encoding="utf-8")
            support_v19 = repo / "support-v19"
            (support_v19 / "tools").mkdir(parents=True)
            (support_v19 / "tools" / "audit_publication.py").write_text(
                'OPTIONAL_FIELDS = frozenset({"findings", "findings_total", "findings_truncated"})\n', encoding="utf-8",
            )
            (support_v19 / "code-mower.yml").write_text("publication:\n  include_structured_findings: true\n", encoding="utf-8")
            art_file, stage_v110, stage_v19 = repo / "local.json", repo / "stage-v110.json", repo / "stage-v19.json"
            base_stage_env = {
                "GITHUB_EVENT_NAME": "repository_dispatch",
                "GITHUB_WORKFLOW_REF": f"owner/repo/{audit_publication.SOURCE_WORKFLOW}@refs/heads/main",
                "GITHUB_RUN_ID": "10", "GITHUB_RUN_ATTEMPT": "1", "RUNNER_NAME": "r1",
                "CODE_MOWER_LOCAL_AUDIT_LANE": "claude", "PR_HEAD_SHA": sha1,
            }
            art_file.write_text(json.dumps(local_art), encoding="utf-8")
            audit_publication.stage(art_file, token="t", lane="claude", io=_StageIO(), env=base_stage_env | {"SUPPORT_PATH": str(support_v110), "CODE_MOWER_AUDIT_STAGE_PATH": str(stage_v110)})
            staged_v110_text = stage_v110.read_text(encoding="ascii")
            validated_v110 = audit_publication.validate(staged_v110_text, audit_publication.digest(staged_v110_text), now=now_ts)
            self.assertEqual(validated_v110.get("base_sha"), base_a)
            self.assertEqual(validated_v110.get("policy_digest"), pol_a)
            pub_v110_body = audit_publication.render(validated_v110, {"id": 99, "head_sha": SHA_C}, 123)
            pub_v110_match = delta_audit.build_delta_audit_context([_comment(pub_v110_body, author="github-actions[bot]")], repo_path=repo, lane="claude", current_head_sha=sha2, current_base_sha=base_a, current_policy_digest=pol_a, trusted_authors=("github-actions[bot]",))
            pub_v110_base_mismatch = delta_audit.build_delta_audit_context([_comment(pub_v110_body, author="github-actions[bot]")], repo_path=repo, lane="claude", current_head_sha=sha2, current_base_sha=base_b, current_policy_digest=pol_a, trusted_authors=("github-actions[bot]",))
            pub_v110_policy_mismatch = delta_audit.build_delta_audit_context([_comment(pub_v110_body, author="github-actions[bot]")], repo_path=repo, lane="claude", current_head_sha=sha2, current_base_sha=base_a, current_policy_digest=pol_b, trusted_authors=("github-actions[bot]",))
            self.assertTrue(delta_audit.is_incremental_delta_usable(pub_v110_match))
            self.assertFalse(delta_audit.is_incremental_delta_usable(pub_v110_base_mismatch))
            self.assertFalse(delta_audit.is_incremental_delta_usable(pub_v110_policy_mismatch))
            same_head_pub_val = dict(validated_v110, head_sha_start=sha2, head_sha_end=sha2)
            same_head_pub_body = audit_publication.render(same_head_pub_val, {"id": 100, "head_sha": SHA_C}, 124)
            ctx_retry_sealed = delta_audit.build_delta_audit_context(
                [_comment(pub_v110_body, author="github-actions[bot]"), _comment(same_head_pub_body, author="github-actions[bot]")],
                repo_path=repo, lane="claude", current_head_sha=sha2, current_base_sha=base_a, current_policy_digest=pol_a,
                trusted_authors=("github-actions[bot]",),
            )
            self.assertTrue(ctx_retry_sealed.same_head_retry)
            self.assertFalse(delta_audit.is_incremental_delta_usable(ctx_retry_sealed))

            art_file.write_text(json.dumps(local_art), encoding="utf-8")
            audit_publication.stage(art_file, token="t", lane="claude", io=_StageIO(), env=base_stage_env | {"SUPPORT_PATH": str(support_v19), "CODE_MOWER_AUDIT_STAGE_PATH": str(stage_v19)})
            staged_v19_text = stage_v19.read_text(encoding="ascii")
            validated_v19 = audit_publication.validate(staged_v19_text, audit_publication.digest(staged_v19_text), now=now_ts)
            self.assertNotIn("base_sha", validated_v19)
            self.assertNotIn("policy_digest", validated_v19)
            pub_v19_body = audit_publication.render(validated_v19, {"id": 99, "head_sha": SHA_C}, 123)
            pub_v19_ctx = delta_audit.build_delta_audit_context([_comment(pub_v19_body, author="github-actions[bot]")], repo_path=repo, lane="claude", current_head_sha=sha2, current_base_sha=base_a, current_policy_digest=pol_a, trusted_authors=("github-actions[bot]",))
            self.assertFalse(delta_audit.is_incremental_delta_usable(pub_v19_ctx))

            # Merge-base advance (merging main into PR while main tip stays unchanged) forces full-diff fallback;
            # and a newer rejected marker cannot attach its base_sha to older validated findings.
            _git(repo, "checkout", "-q", "-b", "feat", sha1)
            (repo / "feat.py").write_text("f = 1\n", encoding="utf-8")
            _git(repo, "add", "feat.py")
            _git(repo, "commit", "-q", "-m", "feat1")
            feat1 = _git(repo, "rev-parse", "HEAD")
            mb1 = delta_audit.compute_merge_base_sha(repo, base_ref="main", head_sha=feat1)
            self.assertEqual(mb1, sha1)
            _git(repo, "merge", "-q", "--no-edit", "main")
            feat2 = _git(repo, "rev-parse", "HEAD")
            mb2 = delta_audit.compute_merge_base_sha(repo, base_ref="main", head_sha=feat2)
            self.assertEqual(mb2, sha2)
            self.assertNotEqual(mb1, mb2)
            older_comment = _comment(f"Head SHA: `{feat1}`\n" + _marker({"schema": "codeMower.auditFindings.v1", "lane": "claude", "complete": True, "base_sha": mb1, "findings": [{"finding_id": "F1", "severity": "P1", "file": "feat.py", "line": 1, "title": "Bug"}]}))
            rejected_newer = _comment(f"Head SHA: `{feat1}`\n" + _marker({"schema": "codeMower.auditFindings.v1", "lane": "claude", "complete": True, "base_sha": mb2, "findings": [{"severity": "BAD", "file": "feat.py", "line": 1, "title": "Invalid"}]}))
            mb_ctx = delta_audit.build_delta_audit_context([older_comment, rejected_newer], repo_path=repo, lane="claude", current_head_sha=feat2, current_base_sha=mb2)
            self.assertEqual(mb_ctx.prior_base_sha, mb1)
            self.assertFalse(delta_audit.is_incremental_delta_usable(mb_ctx))


if __name__ == "__main__":
    unittest.main()
