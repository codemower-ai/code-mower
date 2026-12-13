"""End-to-end mocked live runner tests for sound delta-only fix-round audits (#1250 Part 3)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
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


def _payload(schema: str, verdict: str, findings: list[dict[str, object]]) -> dict[str, object]:
    return {"schema": schema, "verdict": verdict, "summary": "Reviewed pull request diff thoroughly and recorded structured findings.", "findings": findings}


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
        changed_files: tuple[str, ...] = ("src/app.py", "src/untouched.py"),
    ) -> tuple[object, list[str]]:
        b_sha, branch = base_sha or self.base_sha, ("codex/fix" if lane == "claude" else "claude/fix")
        pr_s, pr_e = complete_pr({"head": {"sha": head_sha, "ref": branch}, "title": "Fix"}, number=42, base_sha=b_sha), complete_pr({"head": {"sha": stale_end_sha or head_sha, "ref": branch}, "title": "Fix"}, number=42, base_sha=b_sha)
        env, seen = {"PYTEST_CURRENT_TEST": "delta-live-test", "CODE_MOWER_VERDICT_ARTIFACT_DIR": str(self.root / "artifacts"), "GITHUB_RUN_ID": "", **(env_extra or {})}, []
        def fake_comments(*_a: object, **kw: object) -> list[dict[str, object]]:
            if comments_exc is not None and "page_cap" in kw:
                raise comments_exc
            return comments
        if lane == "claude":
            diff_ctx = claude_audit_pr.DiffContext("2 files", "+VAL = 'ROUND1_FULL_ONLY_SENTINEL'\n+return x + 1\n", changed_files, diff_truncated, 60_000, 120_000, 200_000 if diff_truncated else 64, 64, fetched_base_ref=b_sha)
            parsed = claude_audit_pr.parse_structured_claude_verdict(verdict_payload, policy_profile=policy_profile)
            cfg = claude_audit_pr.ClaudeAuditConfig("tok", {REPO: self.repo}, dry_run=dry_run, publication=publication, include_plan_context=False, include_decision_context=False, policy_profile=policy_profile)
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(claude_audit_pr, "fetch_pull_request", side_effect=[pr_s, pr_e]), mock.patch.object(claude_audit_pr, "fetch_issue_comments", side_effect=fake_comments), mock.patch.object(claude_audit_pr, "_build_diff_context", return_value=diff_ctx), mock.patch.object(claude_audit_pr, "run_claude_audit", side_effect=lambda _c, p: (seen.append(p) or parsed, "{}", "")):
                return claude_audit_pr.audit_pr(cfg, REPO, 42), seen
        diag, parsed_cx = codex_audit_pr.ReviewContextDiagnostics(b_sha, head_sha, 2, 200_000 if diff_truncated else 128, hard_limit_bytes=120_000, changed_files=changed_files), codex_audit_pr.parse_structured_codex_verdict(verdict_payload, policy_profile=policy_profile)
        cfg_cx = codex_audit_pr.AuditConfig("tok", {REPO: self.repo}, dry_run=dry_run, disable_venv=True, publication=publication, include_plan_context=False, include_decision_context=False, policy_profile=policy_profile)
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(codex_audit_pr, "fetch_pull_request", side_effect=[pr_s, pr_e]), mock.patch.object(codex_audit_pr, "fetch_issue_comments", side_effect=fake_comments), mock.patch.object(codex_audit_pr, "preflight_codex_cli", return_value="codex-test"), mock.patch.object(codex_audit_pr, "_fetch_pr_head"), mock.patch.object(codex_audit_pr, "_fetch_base_ref", return_value=b_sha), mock.patch.object(codex_audit_pr, "_build_review_context_diagnostics", return_value=diag), mock.patch.object(codex_audit_pr, "_create_temp_worktree", return_value=self.repo), mock.patch.object(codex_audit_pr, "_remove_worktree"), mock.patch.object(codex_audit_pr, "run_codex_review", side_effect=lambda _c, _w, _t="", delta_context_text="", delta_prompt_section="": (seen.append(delta_prompt_section) or "Review prose", review_stderr)), mock.patch.object(codex_audit_pr, "run_codex_verdict_structuring", return_value=(parsed_cx, "{}", "")):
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
        for lane, schema, bot in (("claude", claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "claude-audit-bot[bot]"), ("codex", codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "codex-audit-bot[bot]")):
            with self.subTest(lane=lane):
                r1, s1 = self._run(lane, self.head1, [], _payload(schema, "blocked", [_blocker()]))
                env1 = de.parse_envelope_marker(r1.comment_body)  # type: ignore[attr-defined]
                assert env1 is not None and r1.verdict_artifact_path is not None  # type: ignore[attr-defined]
                self.assertEqual((r1.verdict, r1.audit_mode, r1.delta_reason_code, env1.lane, env1.head_sha, env1.findings_complete), ("BLOCKED", "full", "MISSING_PRIOR_ENVELOPE", lane, self.head1, True))  # type: ignore[attr-defined]
                art1 = json.loads(r1.verdict_artifact_path.read_text(encoding="utf-8"))  # type: ignore[attr-defined]
                self.assertEqual((art1["audit_mode"], art1["delta_reason_code"]), ("full", "MISSING_PRIOR_ENVELOPE"))
                r2, s2 = self._run(lane, self.head2, [{"user": {"login": bot}, "body": r1.comment_body}], _payload(schema, "pass", []))  # type: ignore[attr-defined]
                env2 = de.parse_envelope_marker(r2.comment_body)  # type: ignore[attr-defined]
                assert env2 is not None and r2.verdict_artifact_path is not None  # type: ignore[attr-defined]
                self.assertEqual((r2.verdict, r2.audit_mode, r2.delta_reason_code, env2.head_sha, env2.verdict, env2.finding_ids), ("PASS", "delta", "ELIGIBLE_DELTA", self.head2, "PASS", ()))  # type: ignore[attr-defined]
                self.assertTrue("## Delta-Scoped Fix-Round Review" in s2[0] and env1.finding_ids[0] in s2[0] and "### Current Head Context for Prior Blocking Findings" in s2[0] and "L2:     if x is None:" in s2[0] and "ROUND1_FULL_ONLY_SENTINEL" not in s2[0])
                art2 = json.loads(r2.verdict_artifact_path.read_text(encoding="utf-8"))  # type: ignore[attr-defined]
                self.assertEqual((art2["audit_mode"], art2["delta_reason_code"], art2["delta_prior_head_sha"]), ("delta", "ELIGIBLE_DELTA", self.head1))
                if lane == "codex":
                    self.assertTrue(s1[0] == "" and "BEGIN DELTA FIX-ROUND REVIEW" in codex_audit_pr._codex_delta_review_prompt(base_ref=self.base_sha, trusted_context="", delta_prompt_section=s2[0]))

    def test_workflow_publication_preserves_envelope_and_round_trips_into_delta(self) -> None:
        r1, _ = self._run("codex", self.head1, [], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "blocked", [_blocker()]), publication="workflow")
        art_path = r1.verdict_artifact_path  # type: ignore[attr-defined]
        assert art_path is not None
        local = json.loads(art_path.read_text(encoding="utf-8")) | {"source_run_id": 700, "source_run_attempt": 1, "source_job_id": 701, "quarantined": False, "quarantine_reason": ""}
        repo_meta, now_ts = {"id": 1234, "full_name": REPO, "default_branch": "main"}, int(os.path.getmtime(art_path)) + 1
        meta_only, rich = pub.project_local(local, repo_meta, lane="codex", now=now_ts, include_structured_findings=False), pub.project_local(local, repo_meta, lane="codex", now=now_ts, include_structured_findings=True)
        self.assertTrue("delta_envelope" not in meta_only and "delta_envelope" in rich)
        run = {"id": 800, "path": pub.WORKFLOW, "event": "repository_dispatch", "run_attempt": 1, "repository": repo_meta, "head_repository": repo_meta, "head_branch": "main", "head_sha": RUN_SHA, "name": pub.WORKFLOW_NAME, "status": "completed", "conclusion": "success", "publication_jobs": [{"run_id": 800, "name": pub.receipt_name(rich, 91), "status": "completed", "conclusion": "success"}]}
        rendered = pub.render(rich, run, 91)
        self.assertTrue(pub.attested(body=rendered, comment_id=91, repo=REPO, issue_number=42, head_sha=self.head1, run=run, repository=repo_meta))
        wf_comment = {"id": 91, "user": {"login": "github-actions[bot]"}, "body": rendered}
        with mock.patch.object(labeler_lib, "fetch_actions_run", return_value=run), mock.patch.object(labeler_lib, "fetch_actions_run_jobs", return_value=run["publication_jobs"]), mock.patch.object(labeler_lib, "github_request_with_fallback", return_value=repo_meta):
            r2_wf, _ = self._run("codex", self.head2, [wf_comment], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="workflow")
        # Unattested github-actions[bot] comments (unrelated workflow, missing attestation, direct mode, metadata-only) fail closed.
        rogue_run = {**run, "path": ".github/workflows/untrusted-pr.yml"}
        with mock.patch.object(labeler_lib, "fetch_actions_run", return_value=rogue_run):
            r2_rogue, _ = self._run("codex", self.head2, [wf_comment], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="workflow")
            r2_direct_gha, _ = self._run("codex", self.head2, [{"id": 93, "user": {"login": "github-actions[bot]"}, "body": r1.comment_body}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="direct", env_extra={"CODEX_BOT_AUTHORS": "github-actions[bot]"})  # type: ignore[attr-defined]
        r2_meta, _ = self._run("codex", self.head2, [{"id": 92, "user": {"login": "github-actions[bot]"}, "body": pub.render(meta_only, run, 92)}], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "pass", []), publication="workflow")
        self.assertEqual((r2_wf.audit_mode, r2_wf.delta_reason_code, r2_rogue.audit_mode, r2_direct_gha.audit_mode, r2_meta.audit_mode), ("delta", "ELIGIBLE_DELTA", "full", "full", "full"))  # type: ignore[attr-defined]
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

    def test_round2_remapping_caller_context_codex_worktree_omission_and_truncation(self) -> None:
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
        env = de.AuditEnvelope(base_sha=self.base_sha, head_sha=h_r1, policy_digest=digest, lane="claude", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z")
        plan_remap = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/mod.py", "line": 42, "title": "Validate input"}], current_base_sha=self.base_sha, current_head_sha=head_remap, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True)
        self.assertTrue(plan_remap.is_delta and "prior `src/mod.py:42` -> current `src/renamed_mod.py:67`" in plan_remap.prompt_section and "L67:     return x + 42  # SHIFTED_TARGET" in plan_remap.prompt_section)

        # 2. Claude external caller excerpts included when bounded; fails closed when callers exceed cap.
        _git(self.repo, "checkout", "-b", "callers", self.base_sha)
        h_c1 = _commit(self.repo, {"src/svc.py": "def compute_fee(x):\n    return x\n", "src/caller.py": "from src.svc import compute_fee\nOUT = compute_fee(5)  # CALLER_SENTINEL\n"}, "svc round 1")
        h_c2 = _commit(self.repo, {"src/svc.py": "def compute_fee(x):\n    return x * 2\n"}, "svc round 2")
        env_c = de.AuditEnvelope(base_sha=self.base_sha, head_sha=h_c1, policy_digest=digest, lane="claude", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z")
        p_call = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env_c, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/svc.py", "line": 2, "title": "Fix fee"}], current_base_sha=self.base_sha, current_head_sha=h_c2, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True, include_caller_context=True, worktree_read_access=False)
        self.assertTrue(p_call.is_delta and "### Current Head External Caller Context" in p_call.prompt_section and "CALLER_SENTINEL" in p_call.prompt_section)
        many_callers = {f"src/c_{i}.py": "from src.svc import compute_fee\ncompute_fee(1)\n" for i in range(15)}
        h_c3 = _commit(self.repo, many_callers, "add many existing callers")
        h_c4 = _commit(self.repo, {"src/svc.py": "def compute_fee(x):\n    return x * 3\n"}, "modify svc with many external callers")
        env_c3 = de.AuditEnvelope(base_sha=self.base_sha, head_sha=h_c3, policy_digest=digest, lane="claude", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z")
        p_many = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env_c3, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/svc.py", "line": 2, "title": "Fix fee"}], current_base_sha=self.base_sha, current_head_sha=h_c4, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True, include_caller_context=True, worktree_read_access=False)
        self.assertEqual((p_many.mode, p_many.reason_code), ("full", "DELTA_CALLER_CONTEXT_UNAVAILABLE"))
        _git(self.repo, "checkout", self.head2)

        # 3. Codex delta runs inside PR worktree with project_doc_max_bytes=0; context-omitted Codex suppresses envelope.
        seen_sub: dict[str, object] = {}
        def fake_sub(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            seen_sub.update(cmd=cmd, cwd=kw.get("cwd"), input=kw.get("input"))
            return subprocess.CompletedProcess(cmd, 0, stdout="No blockers.", stderr="")
        cfg = codex_audit_pr.AuditConfig("tok", {REPO: self.repo}, base_ref=self.base_sha)
        with mock.patch.object(codex_audit_pr, "_resolve_executable_path", return_value="codex"), mock.patch.object(codex_audit_pr, "run_subprocess_with_progress", side_effect=fake_sub):
            codex_audit_pr.run_codex_review(cfg, self.repo, "", delta_prompt_section=p_call.prompt_section)
        self.assertEqual(seen_sub["cwd"], str(self.repo))
        self.assertIn("project_doc_max_bytes=0", seen_sub["cmd"])  # type: ignore[arg-type]
        self.assertIn("read-only access to the PR worktree", str(seen_sub["input"]))
        r_omit, _ = self._run("codex", self.head1, [], _payload(codex_audit_pr.CODEX_AUDIT_SCHEMA_ID, "blocked", [_blocker()]), dry_run=True, review_stderr=f"{codex_audit_pr.CODEX_CONTEXT_OMISSION_DIAGNOSTIC_PREFIX}context omitted: diff over hard limit\n")
        self.assertNotIn("CODE_MOWER_DELTA_ENVELOPE", r_omit.comment_body)  # type: ignore[attr-defined]

        # 4. Claude evaluates delta eligibility before full-diff hard limit; non-string schema fails closed without TypeError.
        r1_cl, _ = self._run("claude", self.head1, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [_blocker()]), dry_run=True)
        r2_trunc, _ = self._run("claude", self.head2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_cl.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, diff_truncated=True)  # type: ignore[attr-defined]
        r1_trunc, _ = self._run("claude", self.head1, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "pass", []), dry_run=True, diff_truncated=True)
        self.assertEqual((r2_trunc.verdict, r2_trunc.audit_mode, r1_trunc.verdict, r1_trunc.audit_mode), ("PASS", "delta", "UNKNOWN", "full"))  # type: ignore[attr-defined]
        for bad_marker_obj in ({"schema": {"bad": 1}, "lane": "claude", "complete": True, "findings": []}, {"schema": "codeMower.auditFindings.v1", "lane": ["claude"], "complete": True, "findings": []}):
            tok = base64.urlsafe_b64encode(json.dumps(bad_marker_obj).encode("utf-8")).decode("ascii")
            self.assertIsNone(dp._decode_direct_findings_marker(f"<!-- CODE_MOWER_AUDIT_FINDINGS: {tok} -->", expected_lane="claude"))

    def test_round3_unsupported_lang_caller_fallback_claude_guardrail_and_prompt_id_contract(self) -> None:
        digest = de.compute_policy_digest(blocker_severities=("P0", "P1", "P2"), policy_version="v1")
        # 1. Unsupported language (.java, .ts) and unattributable module-level Python statement fail closed when caller coverage is required; docs/tests stay eligible.
        _git(self.repo, "checkout", "-b", "lang-check", self.base_sha)
        h1 = _commit(self.repo, {"src/Service.java": "class S { int f() { return 1; } }\n", "src/app.ts": "export function run() { return 1; }\n", "src/state.py": "register_global(1)\n", "docs/note.md": "v1\n"}, "lang r1")
        h_java = _commit(self.repo, {"src/Service.java": "class S { int f() { return 2; } }\n"}, "java change")
        env_j = de.AuditEnvelope(base_sha=self.base_sha, head_sha=h1, policy_digest=digest, lane="claude", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z")
        p_java = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env_j, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/Service.java", "line": 1, "title": "Fix f"}], current_base_sha=self.base_sha, current_head_sha=h_java, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True, include_caller_context=True, worktree_read_access=False)
        self.assertEqual((p_java.mode, p_java.reason_code), ("full", "DELTA_CALLER_CONTEXT_UNAVAILABLE"))
        _git(self.repo, "checkout", h1)
        h_ts = _commit(self.repo, {"src/app.ts": "export function run() { return 2; }\n"}, "ts change")
        p_ts = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env_j, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/app.ts", "line": 1, "title": "Fix run"}], current_base_sha=self.base_sha, current_head_sha=h_ts, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True, include_caller_context=True, worktree_read_access=False)
        self.assertEqual((p_ts.mode, p_ts.reason_code), ("full", "DELTA_CALLER_CONTEXT_UNAVAILABLE"))
        _git(self.repo, "checkout", h1)
        h_mod = _commit(self.repo, {"src/state.py": "register_global(2)\n"}, "unattributable top-level py call")
        p_mod = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env_j, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/state.py", "line": 1, "title": "Fix state"}], current_base_sha=self.base_sha, current_head_sha=h_mod, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True, include_caller_context=True, worktree_read_access=False)
        self.assertEqual((p_mod.mode, p_mod.reason_code), ("full", "DELTA_CALLER_CONTEXT_UNAVAILABLE"))
        _git(self.repo, "checkout", h1)
        h_doc = _commit(self.repo, {"docs/note.md": "v2\n"}, "doc-only fix")
        p_doc = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env_j, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "docs/note.md", "line": 1, "title": "Fix doc"}], current_base_sha=self.base_sha, current_head_sha=h_doc, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True, include_caller_context=True, worktree_read_access=False)
        self.assertTrue(p_doc.is_delta and "do not add a `finding_id` key" in p_doc.prompt_section)

        # 2. Claude live guardrail accepts a P1 blocker citing an unchanged external caller supplied via delta caller excerpts.
        _git(self.repo, "checkout", "-b", "caller-guardrail", self.base_sha)
        hc1 = _commit(self.repo, {"src/svc.py": "def compute_fee(x):\n    return x\n", "src/ext_caller.py": "from src.svc import compute_fee\nOUT = compute_fee(5)\n"}, "svc r1")
        hc2 = _commit(self.repo, {"src/svc.py": "def compute_fee(x, y):\n    return x + y\n"}, "svc r2 breaking caller")
        r1_svc, _ = self._run("claude", hc1, [], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [{"severity": "P1", "title": "Fix fee", "file": "src/svc.py", "line": 2, "detail": "Needs second parameter validation."}]), dry_run=True, changed_files=("src/svc.py",))
        caller_finding = {"severity": "P1", "title": "Caller broken by new required parameter", "file": "src/ext_caller.py", "line": 2, "detail": "compute_fee now requires 2 args but src/ext_caller.py passes 1."}
        # Note diff_context.changed_files only contains src/svc.py (NOT src/ext_caller.py).
        r2_svc, _ = self._run("claude", hc2, [{"user": {"login": "claude-audit-bot[bot]"}, "body": r1_svc.comment_body}], _payload(claude_audit_pr.CLAUDE_AUDIT_SCHEMA_ID, "blocked", [caller_finding]), dry_run=True, changed_files=("src/svc.py",))  # type: ignore[attr-defined]
        self.assertEqual((r2_svc.audit_mode, r2_svc.verdict), ("delta", "BLOCKED"))  # type: ignore[attr-defined]
        _git(self.repo, "checkout", self.head2)

    def test_round4_ast_hunk_attribution_same_file_callers_and_colon_paths(self) -> None:
        digest = de.compute_policy_digest(blocker_severities=("P0", "P1", "P2"), policy_version="v1")
        _git(self.repo, "checkout", "-b", "round4-callers", self.base_sha)
        pad = "".join(f"PAD_{i} = {i}\n" for i in range(40))
        mod_r1 = "def helper():\n    return 1\n\ndef compute_fee(x):\n    return x\n\n" + pad + "def far_caller():\n    return compute_fee(9)  # SAME_FILE_FAR_CALLER\n\nfeature_flag = False\n"
        h1 = _commit(
            self.repo,
            {
                "src/mod.py": mod_r1,
                "src/flag_user.py": "from src.mod import feature_flag\nACTIVE = bool(feature_flag)  # FLAG_REF_SENTINEL\n",
                "src/v1:caller.py": "from src.mod import compute_fee\nCOLON_OUT = compute_fee(7)  # COLON_PATH_SENTINEL\n",
                "src/helper_user.py": "from src.mod import helper\nH = helper()  # HELPER_SHOULD_NOT_APPEAR\n",
            },
            "round4 r1",
        )
        env = de.AuditEnvelope(base_sha=self.base_sha, head_sha=h1, policy_digest=digest, lane="claude", blocker_severities=("P0", "P1", "P2"), finding_ids=("F1",), findings_complete=True, verdict="BLOCKED", created_at="2026-04-01T12:00:00Z")

        # 1. Lowercase module-level assignment after def attributes to feature_flag (not helper) and pulls in flag_user.py.
        h_flag = _commit(self.repo, {"src/mod.py": mod_r1.replace("feature_flag = False", "feature_flag = True")}, "toggle feature_flag")
        p_flag = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/mod.py", "line": 49, "title": "Fix flag"}], current_base_sha=self.base_sha, current_head_sha=h_flag, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True, include_caller_context=True, worktree_read_access=False)
        self.assertTrue(p_flag.is_delta and "FLAG_REF_SENTINEL" in p_flag.prompt_section and "HELPER_SHOULD_NOT_APPEAR" not in p_flag.prompt_section)

        # 2. Unchanged call site far down in same changed file + colon-containing caller path both captured cleanly via git grep -z.
        _git(self.repo, "checkout", h1)
        h_fee = _commit(self.repo, {"src/mod.py": mod_r1.replace("return x", "return x * 2")}, "change compute_fee")
        p_fee = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/mod.py", "line": 5, "title": "Fix compute_fee"}], current_base_sha=self.base_sha, current_head_sha=h_fee, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True, include_caller_context=True, worktree_read_access=False)
        self.assertTrue(p_fee.is_delta and "SAME_FILE_FAR_CALLER" in p_fee.prompt_section and "COLON_PATH_SENTINEL" in p_fee.prompt_section and "src/v1:caller.py" in p_fee.supplied_context_paths)

        # 3. Module-level dunder (__all__) or unattributable top-level statement after a def fails closed (never misattributes to preceding def).
        _git(self.repo, "checkout", h1)
        h_dunder = _commit(self.repo, {"src/mod.py": mod_r1 + '__all__ = ["compute_fee"]\n'}, "add __all__")
        p_dunder = dp.build_delta_review_plan(repo_root=self.repo, prior_envelope=env, prior_findings=[{"finding_id": "F1", "severity": "P1", "file": "src/mod.py", "line": 5, "title": "Fix exports"}], current_base_sha=self.base_sha, current_head_sha=h_dunder, current_policy_digest=digest, current_blocker_severities=("P0", "P1", "P2"), expected_lane="claude", require_prior_blocker_context=True, include_caller_context=True, worktree_read_access=False)
        self.assertEqual((p_dunder.mode, p_dunder.reason_code), ("full", "DELTA_CALLER_CONTEXT_UNAVAILABLE"))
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
