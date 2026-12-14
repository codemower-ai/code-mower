"""End-to-end mocked live runner tests for sound delta-only fix-round audits (#1250 Part 3)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from code_mower import audit_labeler_lib as labeler_lib, audit_publication as pub, claude_audit_pr, codex_audit_pr, delta_envelope as de, delta_prompt as dp
from lineage_consumer_fixtures import complete_pr

REPO, RUN_SHA = "owner/repo", "a" * 40


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args], cwd=str(repo), check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _payload(schema: str, verdict: str, findings: list[dict[str, object]], *, summary: str = "Reviewed pull request diff thoroughly and recorded structured findings.") -> dict[str, object]:
    return {"schema": schema, "verdict": verdict, "summary": summary, "findings": findings}


def _blocker() -> dict[str, object]:
    return {"severity": "P1", "title": "Validate user input", "file": "src/app.py", "line": 2, "detail": "Missing input validation allows invalid state transitions."}


class DeltaLiveWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        self.base_sha = _commit(self.repo, {"src/app.py": "def run(x):\n    return x\n", "src/untouched.py": "VAL = 1\n"}, "base")
        self.head1 = _commit(self.repo, {"src/app.py": "def run(x):\n    return x + 1\n", "src/untouched.py": "VAL = 'ROUND1_FULL_ONLY_SENTINEL'\n"}, "round 1")
        self.head2 = _commit(self.repo, {"src/app.py": "def run(x):\n    if x is None:\n        raise ValueError('bad')\n    return x + 1\n"}, "round 2 fix")
        _git(self.repo, "checkout", "-b", "base2", self.base_sha)
        self.base_sha2 = _commit(self.repo, {"README.md": "rebased base\n"}, "base2")
        _git(self.repo, "checkout", "-b", "rewritten", self.base_sha)
        self.head_fp = _commit(self.repo, {"src/app.py": "def run(x):\n    return x + 99\n"}, "force push")
        _git(self.repo, "checkout", "main")
        (self.repo / "src/blob.bin").write_bytes(b"\x00\x01\x02\xffbinary")
        _git(self.repo, "add", "src/blob.bin")
        _git(self.repo, "commit", "-m", "add binary")
        self.head_bin = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", self.head2)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(
        self, lane: str, head_sha: str, comments: list[dict[str, object]], verdict_payload: dict[str, object], *,
        base_sha: str | None = None, publication: str = "direct", policy_profile: str | None = None,
        comments_exc: Exception | None = None, stale_end_sha: str | None = None, dry_run: bool = False,
        env_extra: dict[str, str] | None = None, diff_truncated: bool = False, review_stderr: str = "",
        changed_files: tuple[str, ...] = ("src/app.py", "src/untouched.py"), hard_limit_bytes: int = 120_000,
        include_delta_context: bool = True, private_evidence: str = "", review_prose: str | None = None,
        claude_ro_worktree: bool = True, wt_side_effect: object = None,
    ) -> tuple[object, list[str]]:
        b_sha, branch = base_sha or self.base_sha, ("codex/fix" if lane == "claude" else "claude/fix")
        pr_s, pr_e = complete_pr({"head": {"sha": head_sha, "ref": branch}, "title": "Fix"}, number=42, base_sha=b_sha), complete_pr({"head": {"sha": stale_end_sha or head_sha, "ref": branch}, "title": "Fix"}, number=42, base_sha=b_sha)
        env, seen = {"PYTEST_CURRENT_TEST": "delta-live-test", "CODE_MOWER_VERDICT_ARTIFACT_DIR": str(self.root / "artifacts"), "GITHUB_RUN_ID": "", **(env_extra or {})}, []
        def fake_comments(*_a: object, **kw: object) -> list[dict[str, object]]:
            if comments_exc is not None and "page_cap" in kw:
                raise comments_exc
            return comments
        if lane == "claude":
            diff_ctx = claude_audit_pr.DiffContext("2 files", "+VAL = 'ROUND1_FULL_ONLY_SENTINEL'\n+return x + 1\n", changed_files, diff_truncated, min(60_000, hard_limit_bytes), hard_limit_bytes, 200_000 if diff_truncated else 64, 64, fetched_base_ref=b_sha)
            parsed = claude_audit_pr.parse_structured_claude_verdict(verdict_payload, policy_profile=policy_profile)
            cfg = claude_audit_pr.ClaudeAuditConfig("tok", {REPO: self.repo}, dry_run=dry_run, publication=publication, include_plan_context=False, include_decision_context=False, include_delta_context=include_delta_context, policy_profile=policy_profile)
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(claude_audit_pr, "fetch_pull_request", side_effect=[pr_s, pr_e]), mock.patch.object(claude_audit_pr, "fetch_issue_comments", side_effect=fake_comments), mock.patch.object(claude_audit_pr, "_build_diff_context", return_value=diff_ctx), mock.patch.object(claude_audit_pr, "_claude_supports_readonly_worktree", return_value=claude_ro_worktree), mock.patch.object(claude_audit_pr, "_create_temp_worktree", return_value=self.repo, side_effect=wt_side_effect), mock.patch.object(claude_audit_pr, "_remove_worktree"), mock.patch.object(claude_audit_pr, "run_claude_audit", side_effect=lambda _c, p, **_kw: (seen.append(p) or parsed, "{}", "")):
                return claude_audit_pr.audit_pr(cfg, REPO, 42), seen
        diag, parsed_cx = codex_audit_pr.ReviewContextDiagnostics(b_sha, head_sha, 2, 200_000 if diff_truncated else 128, hard_limit_bytes=hard_limit_bytes, changed_files=changed_files), codex_audit_pr.parse_structured_codex_verdict(verdict_payload, policy_profile=policy_profile)
        cfg_cx = codex_audit_pr.AuditConfig("tok", {REPO: self.repo}, dry_run=dry_run, disable_venv=True, publication=publication, include_plan_context=False, include_decision_context=False, include_delta_context=include_delta_context, private_evidence=private_evidence, policy_profile=policy_profile)
        def fake_codex_review(_c: object, _w: object, _t: str = "", delta_context_text: str = "", delta_prompt_section: str = "") -> tuple[str, str]:
            seen.append(delta_prompt_section)
            if review_prose is not None:
                return review_prose, review_stderr
            if delta_prompt_section:
                ids = re.findall(r"^- \[P[0-3]\] `([^`]+)` --", delta_prompt_section, flags=re.MULTILINE)
                disp = "\n".join(f"RESOLVED: {fid}" for fid in ids)
                return f"## Prior Blocker Dispositions\n{disp}\n\nNo merge-blocking regressions found.\n", review_stderr
            return "Review prose", review_stderr
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(codex_audit_pr, "fetch_pull_request", side_effect=[pr_s, pr_e]), mock.patch.object(codex_audit_pr, "fetch_issue_comments", side_effect=fake_comments), mock.patch.object(codex_audit_pr, "preflight_codex_cli", return_value="codex-test"), mock.patch.object(codex_audit_pr, "_fetch_pr_head"), mock.patch.object(codex_audit_pr, "_fetch_base_ref", return_value=b_sha), mock.patch.object(codex_audit_pr, "_build_review_context_diagnostics", return_value=diag), mock.patch.object(codex_audit_pr, "_create_temp_worktree", return_value=self.repo), mock.patch.object(codex_audit_pr, "_remove_worktree"), mock.patch.object(codex_audit_pr, "run_codex_review", side_effect=fake_codex_review), mock.patch.object(codex_audit_pr, "run_codex_verdict_structuring", return_value=(parsed_cx, "{}", "")):
            return codex_audit_pr.audit_pr(cfg_cx, REPO, 42), seen

    def test_invalid_git_timeout_in_build_delta_review_plan_falls_back_to_full(self) -> None:
        digest = de.compute_policy_digest(blocker_severities=("P0", "P1", "P2"), policy_version="v1")
        env = de.AuditEnvelope(base_sha=self.base_sha, head_sha=self.head1, policy_digest=digest, lane="claude", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z")
        findings = [{"finding_id": "F1", "severity": "P1", "file": "src/app.py", "line": 2, "title": "Validate input"}]
        for bad in (0, -1, -0.5, float("nan"), float("inf"), True, "15", None):
            with self.subTest(timeout=bad):
                plan = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env, prior_findings=findings, current_base_sha=self.base_sha, current_head_sha=self.head2, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", git_timeout_seconds=bad)  # type: ignore[arg-type]
                self.assertEqual((plan.mode, plan.reason_code, plan.prompt_section), ("full", "INVALID_TIMEOUT", ""))

    def test_claude_and_codex_end_to_end_full_then_delta_and_artifact_provenance(self) -> None:
        # Codex (worktree_read_access=True) runs live delta on code fix rounds with prior detail + current-head context.
        r1_cx, s1_cx = self._run("codex", self.head1, [], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "blocked", [_blocker()]))
        env1_cx = de.parse_envelope_marker(r1_cx.comment_body)  # type: ignore[attr-defined]
        assert env1_cx is not None and r1_cx.verdict_artifact_path is not None  # type: ignore[attr-defined]
        self.assertEqual((r1_cx.verdict, r1_cx.audit_mode, r1_cx.delta_reason_code, env1_cx.lane, env1_cx.head_sha, env1_cx.findings_complete), ("BLOCKED", "full", "MISSING_PRIOR_ENVELOPE", "codex", self.head1, True))  # type: ignore[attr-defined]
        art1_cx = json.loads(r1_cx.verdict_artifact_path.read_text(encoding="utf-8"))  # type: ignore[attr-defined]
        self.assertEqual((art1_cx["audit_mode"], art1_cx["delta_reason_code"]), ("full", "MISSING_PRIOR_ENVELOPE"))
        r2_cx, s2_cx = self._run("codex", self.head2, [{"user": {"login": "codex-audit-bot[bot]"}, "body": r1_cx.comment_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []))  # type: ignore[attr-defined]
        env2_cx = de.parse_envelope_marker(r2_cx.comment_body)  # type: ignore[attr-defined]
        assert env2_cx is not None and r2_cx.verdict_artifact_path is not None  # type: ignore[attr-defined]
        self.assertEqual((r2_cx.verdict, r2_cx.audit_mode, r2_cx.delta_reason_code, env2_cx.head_sha, env2_cx.verdict, env2_cx.finding_ids), ("PASS", "delta", "ELIGIBLE_DELTA", self.head2, "PASS", ()))  # type: ignore[attr-defined]
        self.assertTrue("## Delta-Scoped Fix-Round Review" in s2_cx[0] and env1_cx.finding_ids[0] in s2_cx[0] and "Detail: Missing input validation allows invalid state transitions." in s2_cx[0] and "### Current Head Context for Prior Blocking Findings" in s2_cx[0] and "L2:     if x is None:" in s2_cx[0] and "ROUND1_FULL_ONLY_SENTINEL" not in s2_cx[0] and "in review prose" in s2_cx[0] and "standard JSON verdict schema" not in s2_cx[0])
        art2_cx = json.loads(r2_cx.verdict_artifact_path.read_text(encoding="utf-8"))  # type: ignore[attr-defined]
        self.assertEqual((art2_cx["audit_mode"], art2_cx["delta_reason_code"], art2_cx["delta_prior_head_sha"]), ("delta", "ELIGIBLE_DELTA", self.head1))
        self.assertTrue(s1_cx[0] == "" and "BEGIN DELTA FIX-ROUND REVIEW" in codex_audit_pr._codex_delta_review_prompt(base_ref=self.base_sha, trusted_context="", delta_prompt_section=s2_cx[0]))

        # Claude (read-only detached worktree) runs live delta on fix rounds when dispositions are complete, fails closed without RO worktree support, and falls back to full when dispositions are incomplete.
        r1_cl, _ = self._run("claude", self.head1, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [_blocker()]))
        env1_cl = de.parse_envelope_marker(r1_cl.comment_body)  # type: ignore[attr-defined]
        assert env1_cl is not None
        fid_cl = env1_cl.finding_ids[0]
        r2_cl_no_wt, _ = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, claude_ro_worktree=False)  # type: ignore[attr-defined]
        self.assertEqual((r2_cl_no_wt.audit_mode, r2_cl_no_wt.delta_reason_code), ("full", "DELTA_WORKTREE_ACCESS_REQUIRED"))  # type: ignore[attr-defined]
        r2_cl_ok, s2_cl_ok = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", [], summary=f"Verified fix.\n\n## Prior Blocker Dispositions\nRESOLVED: {fid_cl}\n"))  # type: ignore[attr-defined]
        env2_cl = de.parse_envelope_marker(r2_cl_ok.comment_body)  # type: ignore[attr-defined]
        assert env2_cl is not None and r2_cl_ok.verdict_artifact_path is not None  # type: ignore[attr-defined]
        self.assertEqual((r2_cl_ok.verdict, r2_cl_ok.audit_mode, r2_cl_ok.delta_reason_code, env2_cl.head_sha, env2_cl.verdict), ("PASS", "delta", "ELIGIBLE_DELTA", self.head2, "PASS"))  # type: ignore[attr-defined]
        self.assertTrue("## Delta-Scoped Fix-Round Review" in s2_cl_ok[0] and "read-only PR worktree" in s2_cl_ok[0] and fid_cl in s2_cl_ok[0] and "L2:     if x is None:" in s2_cl_ok[0] and "ROUND1_FULL_ONLY_SENTINEL" not in s2_cl_ok[0])
        art2_cl = json.loads(r2_cl_ok.verdict_artifact_path.read_text(encoding="utf-8"))  # type: ignore[attr-defined]
        self.assertEqual((art2_cl["audit_mode"], art2_cl["delta_reason_code"], art2_cl["delta_prior_head_sha"]), ("delta", "ELIGIBLE_DELTA", self.head1))
        for bad_summary in ("No blockers found.", f"## Prior Blocker Dispositions\nUNVERIFIED: {fid_cl}\n", f"## Prior Blocker Dispositions\nRESOLVED: {fid_cl}\nSTILL_OPEN: {fid_cl}\n"):
            with self.subTest(claude_bad_summary=bad_summary):
                r2_cl_fb, s2_cl_fb = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", [], summary=bad_summary), dry_run=True)  # type: ignore[attr-defined]
                self.assertEqual((r2_cl_fb.verdict, r2_cl_fb.audit_mode, r2_cl_fb.delta_reason_code, len(s2_cl_fb)), ("PASS", "full", "DELTA_DISPOSITION_INCOMPLETE", 2))  # type: ignore[attr-defined]
                self.assertIn("## Delta-Scoped Fix-Round Review", s2_cl_fb[0])
                self.assertNotIn("## Delta-Scoped Fix-Round Review", s2_cl_fb[1])
                self.assertTrue(fid_cl in s2_cl_fb[1] and "Missing input validation allows invalid state transitions." in s2_cl_fb[1])
        r2_cl_blk, s2_cl_blk = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [_blocker()]), dry_run=True)  # type: ignore[attr-defined]
        self.assertEqual((r2_cl_blk.verdict, r2_cl_blk.audit_mode, len(s2_cl_blk)), ("BLOCKED", "delta", 1))  # type: ignore[attr-defined]
        self.assertNotIn("CODE_MOWER_DELTA_ENVELOPE", r2_cl_blk.comment_body)  # type: ignore[attr-defined]
        r2_cl_p2_drop, s2_cl_p2_drop = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [{**_blocker(), "severity": "P2"}]), dry_run=True)  # type: ignore[attr-defined]
        self.assertEqual((r2_cl_p2_drop.verdict, r2_cl_p2_drop.audit_mode, r2_cl_p2_drop.delta_reason_code, len(s2_cl_p2_drop)), ("BLOCKED", "full", "DELTA_DISPOSITION_INCOMPLETE", 2))  # type: ignore[attr-defined]
        r1_cl_p2, _ = self._run("claude", self.head1, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [{**_blocker(), "severity": "P2"}]))
        env1_p2 = de.parse_envelope_marker(r1_cl_p2.comment_body)  # type: ignore[attr-defined]
        assert env1_p2 is not None
        fid_p2 = env1_p2.finding_ids[0]
        r2_p2_miss, _ = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl_p2.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [{**_blocker(), "severity": "P2"}]), dry_run=True)  # type: ignore[attr-defined]
        r2_p2_unpub, _ = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl_p2.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [{**_blocker(), "severity": "P2", "title": "Different P2 title"}], summary=f"Still open.\n\n## Prior Blocker Dispositions\nSTILL_OPEN: {fid_p2}\n"), dry_run=True)  # type: ignore[attr-defined]
        r2_p2_both, _ = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl_p2.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [{**_blocker(), "severity": "P2"}], summary=f"Contradictory.\n\n## Prior Blocker Dispositions\nRESOLVED: {fid_p2}\n"), dry_run=True)  # type: ignore[attr-defined]
        r2_p2_open, _ = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl_p2.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [{**_blocker(), "severity": "P2"}], summary=f"Still open.\n\n## Prior Blocker Dispositions\nSTILL_OPEN: {fid_p2}\n"), dry_run=True)  # type: ignore[attr-defined]
        self.assertEqual((r2_p2_miss.audit_mode, r2_p2_miss.delta_reason_code, r2_p2_unpub.audit_mode, r2_p2_unpub.delta_reason_code, r2_p2_both.audit_mode, r2_p2_both.delta_reason_code, r2_p2_open.audit_mode, r2_p2_open.verdict), ("full", "DELTA_DISPOSITION_INCOMPLETE", "full", "DELTA_DISPOSITION_INCOMPLETE", "full", "DELTA_DISPOSITION_INCOMPLETE", "delta", "BLOCKED"))  # type: ignore[attr-defined]
        # Round 2 fix-round delta excludes unrelated Round 1 PR files (e.g., CLAUDE.md) from required_paths and reports omitted snapshot paths in the prompt.
        seen_req: list[tuple[str, ...]] = []
        def _fake_wt(_r: Path, _s: str, *, required_paths: tuple[str, ...] = (), omitted_out: list[str] | None = None) -> Path:
            seen_req.append(required_paths)
            if omitted_out is not None:
                omitted_out.append("CLAUDE.md")
            return self.repo
        r2_cl_om, s2_cl_om = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", [], summary=f"Verified.\n\n## Prior Blocker Dispositions\nRESOLVED: {fid_cl}\n"), changed_files=("src/app.py", "CLAUDE.md"), dry_run=True, wt_side_effect=_fake_wt)  # type: ignore[attr-defined]
        r2_cl_om_big, _ = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, wt_side_effect=lambda _r, _s, *, required_paths=(), omitted_out=None: (omitted_out.extend(f"dir/{i}/sym.py (non-regular)" for i in range(400)) if omitted_out is not None else None) or self.repo)  # type: ignore[attr-defined]
        r2_cl_om_esc, _ = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, wt_side_effect=lambda _r, _s, *, required_paths=(), omitted_out=None: (omitted_out.append("bad`name.py (non-regular)") if omitted_out is not None else None) or self.repo)  # type: ignore[attr-defined]
        self.assertTrue(r2_cl_om.verdict == "PASS" and r2_cl_om.audit_mode == "delta" and r2_cl_om_big.audit_mode == "full" and r2_cl_om_big.delta_reason_code == "DELTA_WORKTREE_UNAVAILABLE" and r2_cl_om_esc.audit_mode == "full" and r2_cl_om_esc.delta_reason_code == "DELTA_WORKTREE_UNAVAILABLE" and "CLAUDE.md" not in seen_req[0] and "Trusted snapshot notice: 1 non-regular or agent-config path(s)" in s2_cl_om[0] and "### Omitted Read-Only Snapshot Paths" in s2_cl_om[0] and "`CLAUDE.md`" in s2_cl_om[0])  # type: ignore[attr-defined]
        wt_calls: list[bool] = []
        pr_s = complete_pr({"head": {"sha": self.head2, "ref": "codex/fix"}, "title": "PR"}, number=42, base_sha=self.base_sha)
        pr_e = complete_pr({"head": {"sha": self.head2, "ref": "codex/fix"}, "title": "PR"}, number=42, base_sha=self.base_sha)
        diff_ctx = claude_audit_pr.DiffContext("2 files", "+return x + 1\n", ("src/app.py", "src/untouched.py"), False, 60_000, 120_000, 64, 64, fetched_base_ref=self.base_sha)
        pass_v = claude_audit_pr.parse_structured_claude_verdict(_payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", []))
        with mock.patch.object(claude_audit_pr, "fetch_pull_request", side_effect=[pr_s, pr_e]), mock.patch.object(claude_audit_pr, "fetch_issue_comments", return_value=[{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl.comment_body}]), mock.patch.object(claude_audit_pr, "_build_diff_context", return_value=diff_ctx), mock.patch.object(claude_audit_pr, "_claude_supports_readonly_worktree", return_value=True), mock.patch.object(claude_audit_pr, "_create_temp_worktree", return_value=self.repo), mock.patch.object(claude_audit_pr, "_remove_worktree") as m_rm, mock.patch.object(claude_audit_pr, "run_claude_audit", side_effect=lambda _c, _p, **kw: (wt_calls.append(kw.get("worktree_path") is not None) or (claude_audit_pr._unknown_structured_verdict("Claude CLI exited 1") if kw.get("worktree_path") is not None else pass_v), "{}", "")):
            r2_cl_err = claude_audit_pr.audit_pr(claude_audit_pr.ClaudeAuditConfig("tok", {REPO: self.repo}, dry_run=True, include_plan_context=False, include_decision_context=False, include_delta_context=True), REPO, 42)
        self.assertEqual((r2_cl_err.verdict, r2_cl_err.audit_mode, r2_cl_err.delta_reason_code, wt_calls, m_rm.call_count), ("PASS", "full", "DELTA_EXECUTION_FAILED", [True, False], 1))

    def test_workflow_publication_preserves_envelope_and_fails_closed_without_detail(self) -> None:
        r1, _ = self._run("codex", self.head1, [], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "blocked", [_blocker()]), publication="workflow")
        art_path = r1.verdict_artifact_path  # type: ignore[attr-defined]
        assert art_path is not None
        local = json.loads(art_path.read_text(encoding="utf-8")) | {"source_run_id": 700, "source_run_attempt": 1, "source_job_id": 701, "quarantined": False, "quarantine_reason": ""}
        repo_meta, now_ts = {"id": 1234, "full_name": REPO, "default_branch": "main"}, int(os.path.getmtime(art_path)) + 1
        meta_only, rich = pub.project_local(local, repo_meta, lane="codex", now=now_ts, include_structured_findings=False), pub.project_local(local, repo_meta, lane="codex", now=now_ts, include_structured_findings=True)
        self.assertTrue("delta_envelope" not in meta_only and "blocker_details_sha256" not in meta_only and "delta_envelope" in rich and "blocker_details_sha256" in rich)
        run = {"id": 800, "path": pub.WORKFLOW, "event": "repository_dispatch", "run_attempt": 1, "repository": repo_meta, "head_repository": repo_meta, "head_branch": "main", "head_sha": RUN_SHA, "name": pub.WORKFLOW_NAME, "status": "completed", "conclusion": "success", "publication_jobs": [{"run_id": 800, "name": pub.receipt_name(rich, 91), "status": "completed", "conclusion": "success"}]}
        rendered = pub.render(rich, run, 91)
        self.assertTrue(pub.attested(body=rendered, comment_id=91, repo=REPO, issue_number=42, head_sha=self.head1, run=run, repository=repo_meta))
        wf_comment = {"id": 91, "user": {"login": "github-actions[bot]"}, "body": rendered}
        with mock.patch.object(labeler_lib, "fetch_actions_run", return_value=run), mock.patch.object(labeler_lib, "fetch_actions_run_jobs", return_value=run["publication_jobs"]), mock.patch.object(labeler_lib, "github_request_with_fallback", return_value=repo_meta):
            ext_env, ext_findings = dp.extract_prior_delta_state([wf_comment], lane="codex", current_head_sha=self.head2, trusted_authors=("github-actions[bot]",), require_publication_marker=True, attest_actions_comment=lambda c, env: dp.attest_prior_actions_comment(repo=REPO, pr_number=42, comment=c, prior_envelope=env, token="tok", require_publication_marker=True))
            self.assertTrue(ext_env is not None and ext_findings is not None and len(ext_findings) == 1)
            # Without a verified local verdict archive on disk, production workflow-published comment fails closed (omits detail paragraphs).
            r2_wf, _ = self._run("codex", self.head2, [wf_comment], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="workflow")
            # With the verified non-quarantined local verdict artifact archived under CODE_MOWER_VERDICT_ARTIFACT_DIR, production pub.render(rich, ...) hydrates detail and runs live delta!
            archive_path = self.root / "artifacts" / "owner__repo" / "pr-42" / self.head1[:16] / art_path.name
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            archive_path.write_text(json.dumps(local, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            r2_wf_archived, s2_wf_archived = self._run("codex", self.head2, [wf_comment], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="workflow")
            self.assertEqual((r2_wf_archived.audit_mode, r2_wf_archived.delta_reason_code), ("delta", "ELIGIBLE_DELTA"))  # type: ignore[attr-defined]
            self.assertIn("Detail: Missing input validation allows invalid state transitions.", s2_wf_archived[0])
            # Tampering with ONLY a finding's explanation text (leaving finding_id, envelope, and metadata unchanged) fails blocker_details_sha256 check!
            tampered_body = str(local["comment_body"]).replace("Missing input validation allows invalid state transitions.", "Tampered explanation claiming trivial typo.")
            archive_path.write_text(json.dumps({**local, "comment_body": tampered_body}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            r2_wf_bad_detail, _ = self._run("codex", self.head2, [wf_comment], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="workflow")
            self.assertEqual((r2_wf_bad_detail.audit_mode, r2_wf_bad_detail.delta_reason_code), ("full", "PRIOR_BLOCKER_DETAIL_UNAVAILABLE"))  # type: ignore[attr-defined]
            # Tampered / mismatched local archive (wrong source_run_id) is also rejected fail-closed.
            archive_path.write_text(json.dumps({**local, "source_run_id": 999}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            r2_wf_bad_arch, _ = self._run("codex", self.head2, [wf_comment], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="workflow")
            self.assertEqual((r2_wf_bad_arch.audit_mode, r2_wf_bad_arch.delta_reason_code), ("full", "PRIOR_BLOCKER_DETAIL_UNAVAILABLE"))  # type: ignore[attr-defined]
            # Deeply nested JSON in local archive catches RecursionError and fails closed cleanly.
            archive_path.write_text("[" * 2500 + "]" * 2500, encoding="utf-8")
            r2_wf_nested, _ = self._run("codex", self.head2, [wf_comment], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="workflow")
            self.assertEqual((r2_wf_nested.audit_mode, r2_wf_nested.delta_reason_code), ("full", "PRIOR_BLOCKER_DETAIL_UNAVAILABLE"))  # type: ignore[attr-defined]
            archive_path.unlink()
        # Workflow-published attested comment that includes rendered finding details also hydrates cleanly from the comment body.
        fid = rich["findings"][0]["finding_id"]
        rendered_with_detail = f"- [P1] Validate user input -- `src/app.py:2`\n  Finding ID: `{fid}`\n  Workflow-published explanation of missing validation.\n\n" + rendered
        wf_detail_comment = {"id": 94, "user": {"login": "github-actions[bot]"}, "body": rendered_with_detail}
        with mock.patch.object(dp, "attest_prior_actions_comment", return_value=True):
            r2_wf_detail, s2_wf_detail = self._run("codex", self.head2, [wf_detail_comment], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="workflow")
        self.assertEqual((r2_wf_detail.audit_mode, r2_wf_detail.delta_reason_code), ("delta", "ELIGIBLE_DELTA"))  # type: ignore[attr-defined]
        self.assertIn("Detail: Workflow-published explanation of missing validation.", s2_wf_detail[0])
        # Unattested github-actions[bot] comments (unrelated workflow, missing attestation, direct mode, metadata-only) fail closed before detail check.
        rogue_run = {**run, "path": ".github/workflows/untrusted-pr.yml"}
        with mock.patch.object(labeler_lib, "fetch_actions_run", return_value=rogue_run):
            r2_rogue, _ = self._run("codex", self.head2, [wf_comment], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="workflow")
            r2_direct_gha, _ = self._run("codex", self.head2, [{"id": 93, "user": {"login": "github-actions[bot]"}, "body": r1.comment_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="direct", env_extra={"CODEX_BOT_AUTHORS": "github-actions[bot]"})  # type: ignore[attr-defined]
        r2_meta, _ = self._run("codex", self.head2, [{"id": 92, "user": {"login": "github-actions[bot]"}, "body": pub.render(meta_only, run, 92)}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="workflow")
        self.assertEqual((r2_wf.audit_mode, r2_wf.delta_reason_code, r2_rogue.audit_mode, r2_rogue.delta_reason_code, r2_direct_gha.audit_mode, r2_meta.audit_mode), ("full", "PRIOR_BLOCKER_DETAIL_UNAVAILABLE", "full", "MISSING_PRIOR_ENVELOPE", "full", "full"))  # type: ignore[attr-defined]
        # Nested dict/list elements in blocker_severities or finding_ids refuse cleanly (never TypeError).
        base_env = {"schema_version": "code_mower.deltaEnvelope.v1", "base_sha": self.base_sha, "head_sha": self.head1, "policy_digest": "0" * 64, "lane": "codex", "blocker_severities": ["P1"], "finding_ids": ["F1"], "findings_complete": True, "verdict": "BLOCKED", "created_at": "2026-04-01T12:00:00Z"}
        for bad_patch in ({"blocker_severities": [{"bad": 1}]}, {"finding_ids": [["F1"]]}):
            raw = json.dumps(base_env | bad_patch, sort_keys=True, separators=(",", ":")).encode("utf-8")
            tok = f"{base64.urlsafe_b64encode(raw).decode('ascii')}.{hashlib.sha256(raw).hexdigest()}"
            bad_val = dict(rich, delta_envelope=tok)
            with self.subTest(bad_patch=bad_patch), self.assertRaises(pub.Refused) as ctx:
                pub.validate(pub.canonical(bad_val), pub.digest(pub.canonical(bad_val)))
            self.assertEqual(pub.refusal_code(ctx.exception), "INVALID_DELTA_ENVELOPE")
            bad_local = dict(local, comment_body=f"## Codex audit (merge-authority lane)\n\n<!-- CODE_MOWER_DELTA_ENVELOPE: {tok} -->\n{codex_audit_pr.BLOCKED_TRAILER}\n")
            self.assertNotIn("delta_envelope", pub.project_local(bad_local, repo_meta, lane="codex", now=now_ts, include_structured_findings=True))

    def test_prior_blocker_context_distant_fix_and_fail_closed_unreadable(self) -> None:
        digest = de.compute_policy_digest(blocker_severities=("P0", "P1", "P2"), policy_version="v1")
        env = de.AuditEnvelope(base_sha=self.base_sha, head_sha=self.head1, policy_digest=digest, lane="claude", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z")
        # Blocker in untouched file src/untouched.py gets revision-pinned current-head context when fix lands in src/app.py.
        plan_ok = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/untouched.py", "line": 1, "title": "Check constant"}], current_base_sha=self.base_sha, current_head_sha=self.head2, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True)
        self.assertTrue(plan_ok.is_delta and "### Current Head Context for Prior Blocking Findings" in plan_ok.prompt_section and "L1: VAL = 'ROUND1_FULL_ONLY_SENTINEL'" in plan_ok.prompt_section)
        # Missing line, redacted path, or unreadable/missing file at current head fails closed.
        for bad_finding in (
            {"finding_id": "F1", "severity": "P1", "file": "src/untouched.py", "line": 0, "title": "No line"},
            {"finding_id": "F1", "severity": "P1", "file": "/home/dev/secret.py", "line": 1, "title": "Redacted path"},
            {"finding_id": "F1", "severity": "P1", "file": "src/missing.py", "line": 1, "title": "Missing file"},
        ):
            with self.subTest(bad_finding=bad_finding):
                plan_bad = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env, prior_findings=[bad_finding], current_base_sha=self.base_sha, current_head_sha=self.head2, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True)
                self.assertEqual((plan_bad.mode, plan_bad.reason_code, plan_bad.prompt_section), ("full", "PRIOR_BLOCKER_CONTEXT_UNAVAILABLE", ""))

    def test_round2_remapping_codex_worktree_omission_and_truncation(self) -> None:
        digest = de.compute_policy_digest(blocker_severities=("P0", "P1", "P2"), policy_version="v1")
        # 1. Line shift (>25 lines) + rename remapping (>50% similarity) maps prior blocker to exact current location.
        _git(self.repo, "checkout", "-b", "remap", self.base_sha)
        body_40 = "".join(f"X_{i} = {i}\n" for i in range(40))
        h_r1 = _commit(self.repo, {"src/mod.py": body_40 + "def target(x):\n    return x + 1\n"}, "mod round 1")
        _git(self.repo, "mv", "src/mod.py", "src/renamed_mod.py")
        (self.repo / "src/renamed_mod.py").write_text("# pad\n" * 25 + body_40 + "def target(x):\n    return x + 42  # SHIFTED_TARGET\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "rename and shift")
        head_remap = _git(self.repo, "rev-parse", "HEAD")
        env = de.AuditEnvelope(base_sha=self.base_sha, head_sha=h_r1, policy_digest=digest, lane="codex", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z")
        plan_remap = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/mod.py", "line": 42, "title": "Validate input", "detail": "Guard against negative x."}], current_base_sha=self.base_sha, current_head_sha=head_remap, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="codex", require_prior_blocker_context=True, require_prior_blocker_detail=True, worktree_read_access=True)
        self.assertTrue(plan_remap.is_delta and "prior `src/mod.py:42` -> current `src/renamed_mod.py:67`" in plan_remap.prompt_section and "L67:     return x + 42  # SHIFTED_TARGET" in plan_remap.prompt_section and "Detail: Guard against negative x." in plan_remap.prompt_section)

        # 2. Codex delta runs in wrapper-owned temp dir (NOT PR worktree cwd) with --skip-git-repo-check + project_doc_max_bytes=0 + --sandbox read-only; context-omitted Codex suppresses envelope.
        seen_sub: dict[str, object] = {}
        def fake_sub(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            seen_sub.update(cmd=cmd, cwd=kw.get("cwd"), input=kw.get("input"))
            return subprocess.CompletedProcess(cmd, 0, stdout="No blockers.", stderr="")
        cfg = codex_audit_pr.AuditConfig("tok", {REPO: self.repo}, base_ref=self.base_sha)
        with mock.patch.object(codex_audit_pr, "_resolve_executable_path", return_value="codex"), mock.patch.object(codex_audit_pr, "run_subprocess_with_progress", side_effect=fake_sub):
            codex_audit_pr.run_codex_review(cfg, self.repo, "", delta_prompt_section=plan_remap.prompt_section)
        self.assertNotEqual(seen_sub["cwd"], str(self.repo))
        self.assertIn("--skip-git-repo-check", seen_sub["cmd"])  # type: ignore[arg-type]
        self.assertIn("project_doc_max_bytes=0", seen_sub["cmd"])  # type: ignore[arg-type]
        self.assertIn("read-only", seen_sub["cmd"])  # type: ignore[arg-type]
        self.assertIn(str(self.repo), str(seen_sub["input"]))
        self.assertIn("read-only access to the PR worktree", str(seen_sub["input"]))
        _git(self.repo, "checkout", self.head2)
        r_omit, _ = self._run("codex", self.head1, [], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "blocked", [_blocker()]), dry_run=True, review_stderr=f"{codex_audit_pr.CODEX_CONTEXT_OMISSION_DIAGNOSTIC_PREFIX}context omitted: diff over hard limit\n")
        self.assertNotIn("CODE_MOWER_DELTA_ENVELOPE", r_omit.comment_body)  # type: ignore[attr-defined]

        # 3. Claude evaluates delta eligibility before full-diff hard limit (tool-less fallback fails closed to UNKNOWN on truncated diff; delta plan bypasses full-diff truncation); non-string schema fails closed without TypeError.
        r1_trunc, _ = self._run("claude", self.head1, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, diff_truncated=True)
        self.assertEqual((r1_trunc.verdict, r1_trunc.audit_mode), ("UNKNOWN", "full"))  # type: ignore[attr-defined]
        json_delta_plan = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=de.AuditEnvelope(base_sha=self.base_sha, head_sha=self.head1, policy_digest=digest, lane="claude", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z"), prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/untouched.py", "line": 1, "title": "Fix untouched", "detail": "Update VAL safely."}], current_base_sha=self.base_sha, current_head_sha=self.head2, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True, require_prior_blocker_detail=True, worktree_read_access=True, output_format="json")
        with mock.patch.object(dp, "resolve_live_delta_plan", return_value=json_delta_plan):
            r2_trunc_bad, _ = self._run("claude", self.head2, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, diff_truncated=True)
            self.assertEqual((r2_trunc_bad.verdict, r2_trunc_bad.audit_mode, r2_trunc_bad.delta_reason_code), ("UNKNOWN", "full", "DELTA_DISPOSITION_INCOMPLETE"))  # type: ignore[attr-defined]
            r2_trunc, s2_trunc = self._run("claude", self.head2, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", [], summary="Fixed.\n\n## Prior Blocker Dispositions\nRESOLVED: F1\n"), dry_run=True, diff_truncated=True)
            self.assertEqual((r2_trunc.verdict, r2_trunc.audit_mode), ("PASS", "delta"))  # type: ignore[attr-defined]
            self.assertTrue('lowercase `"pass"` or `"blocked"`' in s2_trunc[0] and "do not add `head_sha` or severity count fields" in s2_trunc[0] and "do not add a `finding_id` key" in s2_trunc[0])
            # Claude guardrail accepts delta_changed_files and supplied_context_paths both when diff_context.changed_files is empty and when a prior-blocker file was reverted to base (absent from changed_files).
            for target_file, cf in (("src/untouched.py", ()), ("src/app.py", ()), ("src/untouched.py", ("src/app.py",))):
                f_item = {"severity": "P1", "title": f"Issue in {target_file}", "file": target_file, "line": 1, "detail": "Concrete finding citing allowed delta path."}
                r_g, _ = self._run("claude", self.head2, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [f_item]), dry_run=True, changed_files=cf)
                self.assertEqual((r_g.audit_mode, r_g.verdict), ("delta", "BLOCKED"))  # type: ignore[attr-defined]
        for bad_marker_obj in ({"schema": {"bad": 1}, "lane": "claude", "complete": True, "findings": []}, {"schema": "codeMower.auditFindings.v1", "lane": ["claude"], "complete": True, "findings": []}):
            tok = base64.urlsafe_b64encode(json.dumps(bad_marker_obj).encode("utf-8")).decode("ascii")
            self.assertIsNone(dp._decode_direct_findings_marker(f"<!-- CODE_MOWER_AUDIT_FINDINGS: {tok} -->", expected_lane="claude"))

    def test_round5_to_round7_worktree_gate_detail_merge_base_and_hard_limit(self) -> None:
        digest = de.compute_policy_digest(blocker_severities=("P0", "P1", "P2"), policy_version="v1")
        _git(self.repo, "checkout", "-b", "round5-gate", self.base_sha)
        h1 = _commit(self.repo, {"src/svc.py": "def run():\n    return 1\n", "config/settings.yaml": "timeout: 5\n", "requirements.txt": "pkg==1.0\n", "docs/note.md": "v1\n", "README.rst": "title\n"}, "r5 base")
        env_cl = de.AuditEnvelope(base_sha=self.base_sha, head_sha=h1, policy_digest=digest, lane="claude", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z")
        env_cx = de.AuditEnvelope(base_sha=self.base_sha, head_sha=h1, policy_digest=digest, lane="codex", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z")

        # 1. Tool-less reviewer (worktree_read_access=False) ALWAYS fails closed with DELTA_WORKTREE_ACCESS_REQUIRED (zero suffix exceptions, including .md/.rst); Codex (worktree_read_access=True) stays eligible.
        for path, updated in (("src/svc.py", "def run():\n    return 2\n"), ("config/settings.yaml", "timeout: 10\n"), ("requirements.txt", "pkg==2.0\n"), ("docs/note.md", "v2\n"), ("README.rst", "updated\n")):
            with self.subTest(changed_path=path):
                _git(self.repo, "checkout", h1)
                h2 = _commit(self.repo, {path: updated}, f"edit {path}")
                finding = [{"finding_id": "F1", "severity": "P1", "file": path, "line": 1, "title": "Fix issue", "detail": "Concrete explanation of what must change."}]
                p_cl = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env_cl, prior_findings=finding, current_base_sha=self.base_sha, current_head_sha=h2, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True, require_prior_blocker_detail=True, worktree_read_access=False)
                p_cx = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env_cx, prior_findings=finding, current_base_sha=self.base_sha, current_head_sha=h2, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="codex", require_prior_blocker_context=True, require_prior_blocker_detail=True, worktree_read_access=True, output_format="prose")
                self.assertEqual((p_cl.mode, p_cl.reason_code, p_cx.mode, p_cx.reason_code), ("full", "DELTA_WORKTREE_ACCESS_REQUIRED", "delta", "ELIGIBLE_DELTA"))

        # 2. Prior blocker detail is sanitized and rendered; missing, over-limit (>4000 chars), or [truncated] explanations fail closed to PRIOR_BLOCKER_DETAIL_UNAVAILABLE (never silently clipped).
        _git(self.repo, "checkout", h1)
        h_fix = _commit(self.repo, {"src/svc.py": "def run():\n    return 3\n"}, "svc fix")
        clean_detail = "<!-- hidden -->Line one.\n\nLine two with concrete fix details."
        p_det = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env_cx, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/svc.py", "line": 2, "title": "Fix svc", "detail": clean_detail}], current_base_sha=self.base_sha, current_head_sha=h_fix, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="codex", require_prior_blocker_context=True, require_prior_blocker_detail=True, worktree_read_access=True, output_format="prose")
        self.assertTrue(p_det.is_delta and "  Detail: Line one. Line two with concrete fix details." in p_det.prompt_section and "<!-- hidden -->" not in p_det.prompt_section)
        for bad_detail in ("", "Explanation cut off... [truncated]", "x" * (dp.MAX_PRIOR_FINDING_DETAIL_CHARS + 50)):
            with self.subTest(bad_detail_len=len(bad_detail)):
                p_bad_det = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env_cx, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/svc.py", "line": 2, "title": "Fix svc", "detail": bad_detail}], current_base_sha=self.base_sha, current_head_sha=h_fix, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="codex", require_prior_blocker_context=True, require_prior_blocker_detail=True, worktree_read_access=True, output_format="prose")
                self.assertEqual((p_bad_det.mode, p_bad_det.reason_code), ("full", "PRIOR_BLOCKER_DETAIL_UNAVAILABLE"))
        r1_cx, _ = self._run("codex", h1, [], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "blocked", [{"severity": "P1", "title": "Fix svc", "file": "src/svc.py", "line": 2, "detail": "Return validated value instead of constant 1."}]), dry_run=True, changed_files=("src/svc.py",))
        stripped_comment = "\n".join(line for line in r1_cx.comment_body.splitlines() if "Return validated value" not in line)  # type: ignore[attr-defined]
        r2_missing_det, _ = self._run("codex", h_fix, [{"user": {"login": "codex-audit-bot[bot]"}, "body": stripped_comment}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, changed_files=("src/svc.py",))
        self.assertEqual((r2_missing_det.audit_mode, r2_missing_det.delta_reason_code), ("full", "PRIOR_BLOCKER_DETAIL_UNAVAILABLE"))  # type: ignore[attr-defined]
        for trunc_note in (
            "[Codex audit comment truncated to stay under GitHub's comment-size limit.]",
            "... 2 additional finding(s) omitted from the comment to stay within GitHub's comment limits.",
        ):
            with self.subTest(trunc_note=trunc_note):
                trunc_body = r1_cx.comment_body.replace(codex_audit_pr.BLOCKED_TRAILER, f"{trunc_note}\n\n{codex_audit_pr.BLOCKED_TRAILER}")  # type: ignore[attr-defined]
                r2_tr, _ = self._run("codex", h_fix, [{"user": {"login": "codex-audit-bot[bot]"}, "body": trunc_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, changed_files=("src/svc.py",))
                self.assertEqual((r2_tr.audit_mode, r2_tr.delta_reason_code), ("full", "PRIOR_BLOCKER_DETAIL_UNAVAILABLE"))  # type: ignore[attr-defined]

        # 3. Tighter lane diff hard limit (20_000 bytes < 60_000 default) caps live delta eligibility to DELTA_BYTES_EXCEEDED.
        _git(self.repo, "checkout", h1)
        h_25k = _commit(self.repo, {"src/svc.py": "def run():\n    return 4\n", "src/extra.py": "LINE = 'x' * 25\n" * 1500}, "25k delta")
        r2_tight, _ = self._run("codex", h_25k, [{"user": {"login": "codex-audit-bot[bot]"}, "body": r1_cx.comment_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, changed_files=("src/svc.py", "src/extra.py"), hard_limit_bytes=20_000)  # type: ignore[attr-defined]
        r2_wide, _ = self._run("codex", h_25k, [{"user": {"login": "codex-audit-bot[bot]"}, "body": r1_cx.comment_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, changed_files=("src/svc.py", "src/extra.py"), hard_limit_bytes=120_000)  # type: ignore[attr-defined]
        self.assertEqual((r2_tight.audit_mode, r2_tight.delta_reason_code, r2_wide.audit_mode, r2_wide.delta_reason_code), ("full", "DELTA_BYTES_EXCEEDED", "delta", "ELIGIBLE_DELTA"))  # type: ignore[attr-defined]

        # 4. Merging an intermediate commit from base advances git merge-base even with unchanged base_sha -> fails closed (MERGE_BASE_CHANGED).
        _git(self.repo, "checkout", "-b", "target-mb", self.base_sha)
        base_mid = _commit(self.repo, {"src/base_mid.py": "MID = 1\n"}, "base mid")
        base_tip = _commit(self.repo, {"src/base_tip.py": "TIP = 1\n"}, "base tip")
        _git(self.repo, "checkout", "-b", "pr-mb", self.base_sha)
        pr_r1 = _commit(self.repo, {"src/pr.py": "X = 1\n"}, "pr r1")
        _git(self.repo, "merge", "--no-ff", "-m", "merge intermediate base commit", base_mid)
        pr_r2 = _git(self.repo, "rev-parse", "HEAD")
        env_mb = de.AuditEnvelope(base_sha=base_tip, head_sha=pr_r1, policy_digest=digest, lane="codex", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z")
        p_mb = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env_mb, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/pr.py", "line": 1, "title": "Fix pr", "detail": "Update X."}], current_base_sha=base_tip, current_head_sha=pr_r2, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="codex", require_prior_blocker_context=True, require_prior_blocker_detail=True, worktree_read_access=True, output_format="prose")
        self.assertEqual((p_mb.mode, p_mb.reason_code, p_mb.prompt_section), ("full", "MERGE_BASE_CHANGED", ""))
        _git(self.repo, "checkout", self.head2)

        # 5. --no-delta-context (include_delta_context=False) skips delta planning completely; record_delta_artifact_metadata writes atomically without truncating on write failure.
        r1_opt, _ = self._run("codex", self.head1, [], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "blocked", [_blocker()]), dry_run=True)
        with mock.patch.object(dp, "resolve_live_delta_plan", side_effect=AssertionError("must not run delta planner when include_delta_context=False or private_evidence is set")):
            r2_off_cx, s2_off_cx = self._run("codex", self.head2, [{"user": {"login": "codex-audit-bot[bot]"}, "body": r1_opt.comment_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, include_delta_context=False)  # type: ignore[attr-defined]
            r2_off_cl, _ = self._run("claude", self.head2, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, include_delta_context=False)
            r2_priv_cx, s2_priv_cx = self._run("codex", self.head2, [{"user": {"login": "codex-audit-bot[bot]"}, "body": r1_opt.comment_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, private_evidence="Private security attachment.")  # type: ignore[attr-defined]
        self.assertEqual((r2_off_cx.audit_mode, r2_off_cx.delta_reason_code, s2_off_cx[0], r2_off_cl.audit_mode, r2_off_cl.delta_reason_code), ("full", "DELTA_DISABLED", "", "full", "DELTA_DISABLED"))  # type: ignore[attr-defined]
        self.assertEqual((r2_priv_cx.audit_mode, r2_priv_cx.delta_reason_code, s2_priv_cx[0]), ("full", "CONTEXT_REVIEW_ACTIVE", ""))  # type: ignore[attr-defined]
        self.assertNotIn("CODE_MOWER_DELTA_ENVELOPE", r2_priv_cx.comment_body)  # type: ignore[attr-defined]
        atomic_dir = self.root / "atomic_test"
        atomic_dir.mkdir()
        verdict_file = atomic_dir / "verdict.json"
        original_json = json.dumps({"verdict": "PASS", "comment_body": "original"}, sort_keys=True) + "\n"
        verdict_file.write_text(original_json, encoding="utf-8")
        with mock.patch.object(dp.os, "replace", side_effect=OSError("disk full")):
            dp.record_delta_artifact_metadata(verdict_file, dp.full_fallback_plan(reason_code="DELTA_DISABLED", reason="disabled", lane="codex", current_head_sha=self.head2))
        self.assertEqual(verdict_file.read_text(encoding="utf-8"), original_json)
        self.assertEqual([p.name for p in atomic_dir.iterdir()], ["verdict.json"])

        # 6. Round-13..15: Strict CommonMark ## Prior Blocker Dispositions gate + no delta-on-delta BLOCKED envelope + submodule gitlink (160000) rejection.
        env_opt = de.parse_envelope_marker(r1_opt.comment_body)  # type: ignore[attr-defined]
        assert env_opt is not None
        fid_opt = env_opt.finding_ids[0]
        r2_ok, s2_ok = self._run("codex", self.head2, [{"user": {"login": "codex-audit-bot[bot]"}, "body": r1_opt.comment_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, review_prose=f"## Prior Blocker Dispositions\nRESOLVED: {fid_opt}\n")  # type: ignore[attr-defined]
        self.assertEqual((r2_ok.audit_mode, r2_ok.delta_reason_code, len(s2_ok)), ("delta", "ELIGIBLE_DELTA", 1))  # type: ignore[attr-defined]
        self.assertIn("## Prior Blocker Dispositions", s2_ok[0])
        for bad_prose in (
            "No blockers found.",
            f"RESOLVED: {fid_opt}\n",  # outside ## Prior Blocker Dispositions
            f"## Prior Blocker Dispositions\n## Summary\nRESOLVED: {fid_opt}\n",  # after next heading
            f"## Prior Blocker Dispositions\n    RESOLVED: {fid_opt}\n",  # 4-space indented code block
            f"## Prior Blocker Dispositions\n\tRESOLVED: {fid_opt}\n",  # tab-indented code block
            f"## Prior Blocker Dispositions\nUNVERIFIED: {fid_opt}\n",
            f"## Prior Blocker Dispositions\nRESOLVED: {fid_opt}\nSTILL_OPEN: {fid_opt}\n",
            f"## Prior Blocker Dispositions\n````\n```\nRESOLVED: {fid_opt}\n````\n",  # shorter backtick fence does not close
            f"## Prior Blocker Dispositions\n````\n~~~~\nRESOLVED: {fid_opt}\n````\n",  # mismatched tilde fence does not close
        ):
            with self.subTest(bad_prose=bad_prose):
                r2_fb, s2_fb = self._run("codex", self.head2, [{"user": {"login": "codex-audit-bot[bot]"}, "body": r1_opt.comment_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, review_prose=bad_prose)  # type: ignore[attr-defined]
                self.assertEqual((r2_fb.audit_mode, r2_fb.delta_reason_code, len(s2_fb), s2_fb[1]), ("full", "DELTA_DISPOSITION_INCOMPLETE", 2, ""))  # type: ignore[attr-defined]
        # BLOCKED delta rounds ALWAYS withhold CODE_MOWER_DELTA_ENVELOPE (never chain delta-on-delta envelopes).
        new_blocker = {"severity": "P1", "title": "New regression introduced in fix", "file": "src/app.py", "line": 3, "detail": "New null dereference in fix round."}
        for blk_findings, blk_prose in (
            ([_blocker()], f"## Prior Blocker Dispositions\nSTILL_OPEN: {fid_opt}\n"),
            ([new_blocker], f"## Prior Blocker Dispositions\nRESOLVED: {fid_opt}\n"),
            ([new_blocker], "New regression found in src/app.py:3."),
        ):
            with self.subTest(blk_prose=blk_prose):
                r2_blk, s2_blk = self._run("codex", self.head2, [{"user": {"login": "codex-audit-bot[bot]"}, "body": r1_opt.comment_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "blocked", blk_findings), dry_run=True, review_prose=blk_prose)  # type: ignore[attr-defined]
                self.assertEqual((r2_blk.audit_mode, r2_blk.verdict, len(s2_blk)), ("delta", "BLOCKED", 1))  # type: ignore[attr-defined]
                self.assertNotIn("CODE_MOWER_DELTA_ENVELOPE", r2_blk.comment_body)  # type: ignore[attr-defined]
        _git(self.repo, "checkout", "-b", "submod-delta", self.head1)
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.base_sha},deps/submod")
        _git(self.repo, "commit", "-m", "add submodule gitlink")
        head_submod = _git(self.repo, "rev-parse", "HEAD")
        r2_sub, _ = self._run("codex", head_submod, [{"user": {"login": "codex-audit-bot[bot]"}, "body": r1_opt.comment_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), dry_run=True)  # type: ignore[attr-defined]
        self.assertEqual((r2_sub.audit_mode, r2_sub.delta_reason_code), ("full", "SUBMODULE_DELTA_UNSUPPORTED"))  # type: ignore[attr-defined]
        _git(self.repo, "checkout", self.head2)

    def test_spoofed_author_cross_lane_and_all_fail_closed_fallbacks(self) -> None:
        r1_cl, _ = self._run("claude", self.head1, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [_blocker()]), dry_run=True)
        r1_cx, _ = self._run("codex", self.head1, [], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "blocked", [_blocker()]), dry_run=True)
        r1_pass, _ = self._run("claude", self.head1, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", []), dry_run=True)
        bodies = {"claude": r1_cl.comment_body, "codex": r1_cx.comment_body}  # type: ignore[attr-defined]
        for lane, other, schema, bot, env_var, trailer in (("claude", "codex", claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "claude-audit-bot[bot]", "CLAUDE_AUDIT_BOT_AUTHORS", claude_audit_pr.BLOCKED_TRAILER), ("codex", "claude", codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "codex-audit-bot[bot]", "CODEX_BOT_AUTHORS", codex_audit_pr.BLOCKED_TRAILER)):
            trusted = [{"user": {"login": bot}, "body": bodies[lane]}]
            cases = [
                ("spoofed", self.head2, [{"user": {"login": "pr-contributor"}, "body": bodies[lane]}], {}, "MISSING_PRIOR_ENVELOPE"),
                ("empty_authors", self.head2, trusted, {"env_extra": {env_var: ""}}, "MISSING_PRIOR_ENVELOPE"),
                ("cross_lane", self.head2, [{"user": {"login": bot}, "body": bodies[other]}], {}, "MISSING_PRIOR_ENVELOPE"),
                ("newer_no_env", self.head2, [*trusted, {"user": {"login": bot}, "body": f"## Audit\nHead SHA: `{self.head1}`\n{trailer}\n"}], {}, "MISSING_PRIOR_ENVELOPE"),
                ("malformed_env", self.head2, [{"user": {"login": bot}, "body": bodies[lane].replace("CODE_MOWER_DELTA_ENVELOPE: ", "CODE_MOWER_DELTA_ENVELOPE: X")}], {}, "MISSING_PRIOR_ENVELOPE"),
                ("base_changed", self.head2, trusted, {"base_sha": self.base_sha2}, "BASE_SHA_CHANGED"),
                ("policy_changed", self.head2, trusted, {"policy_profile": "solo"}, "POLICY_DIGEST_CHANGED"),
                ("force_push", self.head_fp, trusted, {}, "HISTORY_NOT_ANCESTOR"),
                ("binary_delta", self.head_bin, trusted, {}, "DELTA_CONTENT_OMITTED"),
                ("comments_err", self.head2, trusted, {"comments_exc": RuntimeError("api down")}, "PRIOR_COMMENTS_UNAVAILABLE"),
                *([] if lane == "codex" else [("prior_pass", self.head2, [{"user": {"login": bot}, "body": r1_pass.comment_body}], {}, "PRIOR_VERDICT_NOT_BLOCKED")]),  # type: ignore[attr-defined]
            ]
            for label, head, comments, kw, code in cases:
                with self.subTest(lane=lane, case=label):
                    res, seen = self._run(lane, head, comments, _payload(schema, "pass", []), dry_run=True, **kw)  # type: ignore[arg-type]
                    self.assertEqual((res.audit_mode, res.delta_reason_code), ("full", code))  # type: ignore[attr-defined]
                    self.assertNotIn("## Delta-Scoped Fix-Round Review", seen[0])
            for res in (self._run(lane, self.head1, [], _payload(schema, "pass", []), stale_end_sha=self.head2, dry_run=True)[0], self._run(lane, self.head1, [], {"bad": "schema"}, dry_run=True)[0]):
                self.assertNotIn("CODE_MOWER_DELTA_ENVELOPE", res.comment_body)  # type: ignore[attr-defined]


if __name__ == "__main__":
    unittest.main()
