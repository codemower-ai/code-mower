from __future__ import annotations

import io, json, os, subprocess, tempfile, time, unittest  # noqa: E401
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from code_mower import antigravity_cli_audit_pr as ag_pr, audit_publication as pub
from code_mower.github_app import audit_dispatch, cli as github_app_cli, reconciler
from code_mower.lane_configs import antigravity_cli as ag_lane_config

ROOT, HEAD_SHA, WF_SHA, BASE_SHA = Path(__file__).resolve().parents[1], "a" * 40, "b" * 40, "c" * 40


class _FakePubIO:
    def __init__(self) -> None:
        self.repo, self.repo_id, self.pr_number, self.head_sha, self.seal_digest = "owner/repo", 101, 42, HEAD_SHA, None
        self.comments, self.next_cid, self.pub_run_id, self.src_run_id, self.src_job_id = {}, 700, 9001, 8001, 8101
        rr = {"id": 101, "full_name": "owner/repo"}
        self._get = {"": {**rr, "default_branch": "main"}, "/pulls/42": {"number": 42, "state": "open", "base": {"ref": "main", "repo": {"id": 101}}, "head": {"sha": HEAD_SHA, "repo": {"id": 101}}}, "/actions/runs/8001": {"id": 8001, "run_attempt": 1, "path": pub.SOURCE_WORKFLOW, "event": "repository_dispatch", "head_branch": "main", "head_sha": WF_SHA, "repository": rr, "head_repository": {"id": 101}}, "/actions/runs/9001": {"id": 9001, "name": pub.WORKFLOW_NAME, "path": pub.WORKFLOW, "event": "repository_dispatch", "run_attempt": 1, "status": "completed", "conclusion": "success", "head_branch": "main", "head_sha": WF_SHA, "repository": rr, "head_repository": {"id": 101}}}

    def request(self, path: str, *, method: str = "GET", body: dict | None = None):
        if method == "GET" and path in self._get: return dict(self._get[path])  # noqa: E701
        if path == "/issues/42/comments" and method == "POST":
            cid, self.next_cid = self.next_cid, self.next_cid + 1
            self.comments[cid] = {"id": cid, "body": body["body"], "user": {"login": "github-actions[bot]"}}
            return dict(self.comments[cid])
        if path.startswith("/issues/comments/") and method == "PATCH":
            cid = int(path.rsplit("/", 1)[1]); self.comments[cid]["body"] = body["body"]; return dict(self.comments[cid])  # noqa: E702
        raise AssertionError(f"unexpected request: {method} {path}")

    def pages(self, path: str, key: str | None = None):
        if path == "/actions/runs/8001/attempts/1/jobs":
            steps = [{"name": pub.SEAL_PREFIX + self.seal_digest, "status": "completed", "conclusion": "success"}] if self.seal_digest else []
            return [{"id": 8101, "run_id": 8001, "run_attempt": 1, "name": "audit (antigravity_cli)", "runner_name": "mac-audit-1", "status": "in_progress", "steps": steps}]
        if path.startswith(f"/actions/workflows/{pub.WORKFLOW.rsplit('/', 1)[1]}/runs"): return []  # noqa: E701
        if path == "/issues/42/comments": return [dict(c) for c in self.comments.values()]  # noqa: E701
        raise AssertionError(f"unexpected pages: {path} ({key})")


class AntigravityPublicationWiringTests(unittest.TestCase):
    def test_end_to_end_stage_seal_publish_label_and_cloud_gate_extraction(self) -> None:
        for verdict_val, exp_state, exp_gate in (("pass", "done", "pass"), ("blocked", "blocked", "blocked")):
            with self.subTest(verdict=verdict_val), tempfile.TemporaryDirectory() as tmp:
                tp, io_stub = Path(tmp), _FakePubIO()
                repo_dir, stage_path = tp / "repo", tp / "stage.json"
                repo_dir.mkdir()
                findings = [{"severity": "P2", "title": "Auth check missing", "file": "auth/login.py", "line": 12, "detail": "Guard auth."}] if verdict_val == "blocked" else []
                payload = {"mode": ag_pr.DEFAULT_ANTIGRAVITY_MODE, "repo": "owner/repo", "pr_number": 42, "head_sha": HEAD_SHA, "head_sha_end": HEAD_SHA, "returncode": 0, "duration_seconds": 4.2, "diagnostics": {"diff_truncated": False}, "verdict": {"verdict": verdict_val, "summary": "Reviewed diff.", "findings": findings, "parse_failed": False}}
                senv = {"GITHUB_EVENT_NAME": "repository_dispatch", "GITHUB_WORKFLOW_REF": f"owner/repo/{pub.SOURCE_WORKFLOW}@refs/heads/main", "GITHUB_RUN_ID": "8001", "GITHUB_RUN_ATTEMPT": "1", "RUNNER_NAME": "mac-audit-1", "CODE_MOWER_LOCAL_AUDIT_LANE": "antigravity_cli", "PR_HEAD_SHA": HEAD_SHA, "CODE_MOWER_AUDIT_STAGE_PATH": str(stage_path), "CODE_MOWER_VERDICT_ARTIFACT_DIR": str(tp / "verdicts")}
                orig_stage = pub.stage
                with mock.patch.dict(os.environ, senv, clear=False), mock.patch.object(ag_pr.gemini_cli_audit_pr, "fetch_pull_request", return_value={"base": {"ref": "trunk", "sha": BASE_SHA}}), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=BASE_SHA), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=BASE_SHA) as mock_base, mock.patch("code_mower.provider_runners.pr_worktree.run_git", return_value=subprocess.CompletedProcess(["git"], 0, stdout="commit\n", stderr="")), mock.patch("code_mower.provider_runners.pr_worktree.run_git_text", return_value="auth/login.py\0tmp/moved.py\0") as mock_git, mock.patch("code_mower.config.load_trusted_audit_policy", return_value=(frozenset({"P0", "P1"}), "solo")), mock.patch("code_mower.config.read_trusted_repo_config", return_value=(None, None)), mock.patch.object(ag_pr, "run_antigravity_cli_audit", return_value=payload) as mock_run, mock.patch.object(ag_pr._pr, "validate_repo_path_for_wrapper"), mock.patch.object(pub, "stage", side_effect=lambda p, *, token, lane, _o=orig_stage, _e=senv, _i=io_stub, **_: _o(p, token=token, lane=lane, env=_e, io=_i, include_structured_findings=True)), mock.patch.object(ag_pr._pr, "resolve_github_token_from_stdin_or_env", return_value="tok-123"), redirect_stdout(io.StringIO()):
                    self.assertEqual(ag_pr.main(["--read-token-from-stdin", "--repo", "owner/repo", "--pr", "42", "--repo-paths", f"owner/repo:{repo_dir}"]), 0)
                mock_git.assert_called_with(repo_dir, ["diff", "--no-renames", "--name-only", "-z", f"{BASE_SHA}...HEAD"])
                self.assertEqual((mock_base.call_args.kwargs["expected_base_sha"], mock_run.call_args.kwargs["base_ref"]), (BASE_SHA, BASE_SHA))
                staged_raw = stage_path.read_text(encoding="ascii")
                staged_digest, now_ts = pub.digest(staged_raw), max(int(time.time()), int(json.loads(staged_raw).get("created_at", 0)))
                staged_val = pub.validate(staged_raw, staged_digest, now=now_ts)
                self.assertEqual(staged_val["lane"], "antigravity_cli")
                self.assertEqual(pub.trailer(staged_val), f"<!-- ANTIGRAVITY_CLI_AUDIT_STATE: antigravity-cli-audit-{exp_state} -->")

                io_stub.seal_digest = staged_digest
                posted = pub.publish({"action": pub.EVENT, "repository": {"id": 101}, "client_payload": {"artifact": staged_raw, "digest": staged_digest, "pr_number": 42}}, {"GITHUB_EVENT_NAME": "repository_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_WORKFLOW_REF": f"owner/repo/{pub.WORKFLOW}@refs/heads/main", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "9001", "GITHUB_SHA": WF_SHA}, io_stub, now=now_ts, include_structured_findings=True, sleep=lambda _s: None)
                body = str(posted["body"])
                self.assertIn(f"<!-- ANTIGRAVITY_CLI_AUDIT_STATE: antigravity-cli-audit-{exp_state} -->", body)

                self.assertEqual(pub.prepare_review({"action": "code-mower-local-review", "repository": {"id": 101}, "client_payload": {"pr_number": 42, "head_sha": HEAD_SHA, "lane": "antigravity_cli"}}, {"GITHUB_EVENT_NAME": "repository_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_WORKFLOW_REF": f"owner/repo/{pub.SOURCE_WORKFLOW}@refs/heads/main", "GITHUB_RUN_ATTEMPT": "1"}, io_stub)["lane"], "antigravity_cli")
                with self.assertRaises(pub.Refused):
                    pub.prepare_review({"action": pub.CLOUD_REVIEW_EVENT, "repository": {"id": 101}, "client_payload": {"pr_number": 42, "head_sha": HEAD_SHA, "lane": "antigravity_cli"}}, {"GITHUB_EVENT_NAME": "repository_dispatch", "GITHUB_REF": "refs/heads/main", "GITHUB_WORKFLOW_REF": f"owner/repo/{pub.CLOUD_AUDIT_WORKFLOW}@refs/heads/main", "GITHUB_RUN_ATTEMPT": "1"}, io_stub)

                snap_comment_only = reconciler.PullRequestSnapshot(repo="owner/repo", repo_id=101, default_branch="main", pr_number=42, head_sha=HEAD_SHA, author="octocat", state="open", draft=False, labels=(), head_ref="feat/t", base_ref="main", updated_at="2026-01-01T00:00:00Z", comments=(posted,))
                self.assertEqual(reconciler.extract_exact_head_audit_verdicts(snap_comment_only), {})
                check_run = {"id": 9001, "name": "code-mower/audit/antigravity_cli", "head_sha": HEAD_SHA, "status": "completed", "conclusion": "success" if verdict_val == "pass" else "failure", "started_at": "2026-01-01T00:00:00Z", "app": {"slug": "code-mower-app"}}
                snap_cr = reconciler.PullRequestSnapshot(repo="owner/repo", repo_id=101, default_branch="main", pr_number=42, head_sha=HEAD_SHA, author="octocat", state="open", draft=False, labels=(), head_ref="feat/t", base_ref="main", updated_at="2026-01-01T00:00:00Z", check_runs=(check_run,))
                self.assertEqual(reconciler.extract_exact_head_audit_verdicts(snap_cr, trusted_audit_app_slugs=("code-mower-app",)), {"antigravity": exp_gate})

    def test_cli_shadow_mode_stays_read_only_and_guards_fail_closed(self) -> None:
        payload = {"mode": ag_pr.DEFAULT_ANTIGRAVITY_MODE, "repo": "owner/repo", "pr_number": 7, "head_sha": HEAD_SHA, "head_sha_end": HEAD_SHA, "returncode": 0, "duration_seconds": 1.0, "diagnostics": {"diff_truncated": False}, "verdict": {"verdict": "pass", "summary": "ok", "findings": [], "parse_failed": False}}
        with mock.patch.dict(os.environ, {"CODE_MOWER_AUDIT_STAGE_PATH": "", "ANTIGRAVITY_AUDIT_MAX_DIFF_BYTES": "250000", "ANTIGRAVITY_AUDIT_MAX_DIFF_HARD_LIMIT_BYTES": "500000"}, clear=False), mock.patch.object(ag_pr, "run_antigravity_cli_audit", return_value=payload) as mock_run, mock.patch.object(ag_pr, "_post_audit_comment") as mock_post, mock.patch.object(ag_pr.gemini_cli_audit_pr, "resolve_github_token", return_value="tok"), redirect_stdout(io.StringIO()):
            self.assertEqual(ag_pr.main(["--repo", "owner/repo", "--pr", "7", "--json"]), 0)
        self.assertEqual(mock_run.call_args.kwargs["max_diff_bytes"], 500000)
        mock_post.assert_not_called()
        with mock.patch.dict(os.environ, {"CODE_MOWER_AUDIT_STAGE_PATH": ""}, clear=False), mock.patch.object(ag_pr.gemini_cli_audit_pr, "resolve_github_token", return_value="tok"), mock.patch.object(ag_pr, "run_antigravity_cli_audit") as mock_never, mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(ag_pr.main(["--repo", "owner/repo", "--pr", "7", "--publication", "workflow", "--historical-calibration"]), 1)
            self.assertEqual(ag_pr.main(["--repo", "owner/repo", "--pr", "7", "--publication", "workflow"]), 1)
            self.assertEqual(ag_pr.main(["--publish-verdict-artifact", "/tmp/a.json", "--dry-run"]), 1)
        mock_never.assert_not_called()
        p2_payload = {**payload, "verdict": {"verdict": "blocked", "summary": "p2", "findings": [{"severity": "P2", "title": "minor", "file": "a.py", "line": 1}], "parse_failed": False}}
        self.assertEqual(ag_pr.format_antigravity_audit_comment(p2_payload, blocker_severities=frozenset({"P0", "P1"}))[0], "PASS")
        self.assertEqual(ag_pr.format_antigravity_audit_comment(p2_payload, blocker_severities=frozenset({"P0", "P1", "P2"}))[0], "BLOCKED")
        for bad_diag in ({"diff_truncated": True}, {}):
            verdict, trailer, body = ag_pr.format_antigravity_audit_comment({**payload, "diagnostics": bad_diag})
            self.assertEqual((verdict, trailer), ("UNKNOWN", ag_pr.STALE_TRAILER))
            self.assertIn("incomplete", body.lower())

    def test_cloud_gate_defaults_and_housekeeping_recognize_antigravity_cli(self) -> None:
        self.assertIn("antigravity", github_app_cli.DEFAULT_AUDIT_VERDICT_TRUSTED_LANES)
        self.assertIn("antigravity", audit_dispatch._lanes(github_app_cli.DEFAULT_AUDIT_VERDICT_TRUSTED_LANES))
        for name, wf in (("antigravity-cli-audit-labeler", ".github/workflows/antigravity-cli-audit-labeler.yml"), ("antigravity-cli-clear-stale", ".github/workflows/antigravity-cli-clear-stale.yml")):
            self.assertTrue(reconciler._is_internal_code_mower_check(name, app_slug="github-actions", verified_workflow_path=wf), name)

    def test_antigravity_lane_config_matches_packaged_source(self) -> None:
        self.assertIn("github-actions[bot]", ag_lane_config.CONFIG.default_authors)
        self.assertTrue(ag_lane_config.CONFIG.decision_coverage)
        self.assertEqual((ROOT / "tools/lane_configs/antigravity_cli.py").read_bytes(), (ROOT / "src/code_mower/lane_configs/antigravity_cli.py").read_bytes())

    def test_publication_rejects_mismatched_base_ref_and_missing_pr_base_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            repo_dir.mkdir()
            senv = {"CODE_MOWER_AUDIT_STAGE_PATH": str(Path(tmp) / "stage.json")}
            for label, pr_base, extra_args, err_pat in (
                ("descendant_custom_base_ref", {"ref": "main", "sha": BASE_SHA}, ["--base-ref", "origin/untrusted-descendant"], "does not match PR base branch"),
                ("missing_pr_base_ref", {"ref": "", "sha": BASE_SHA}, [], "valid base.ref and base.sha"),
                ("padded_pr_base_ref", {"ref": " main ", "sha": BASE_SHA}, [], "valid base.ref and base.sha"),
                ("prefixed_pr_base_ref", {"ref": "refs/heads/main", "sha": BASE_SHA}, [], "valid base.ref and base.sha"),
            ):
                with self.subTest(case=label):
                    stderr_buf = io.StringIO()
                    with mock.patch.dict(os.environ, senv, clear=False), mock.patch.object(ag_pr.gemini_cli_audit_pr, "fetch_pull_request", return_value={"base": pr_base}), mock.patch.object(ag_pr, "run_antigravity_cli_audit") as mock_run, mock.patch.object(ag_pr._pr, "validate_repo_path_for_wrapper"), mock.patch.object(ag_pr._pr, "resolve_github_token_from_stdin_or_env", return_value="tok-123"), mock.patch("sys.stderr", stderr_buf):
                        rc = ag_pr.main(["--read-token-from-stdin", "--repo", "owner/repo", "--pr", "42", "--repo-paths", f"owner/repo:{repo_dir}", *extra_args])
                    self.assertEqual(rc, 1)
                    self.assertIn(err_pat, stderr_buf.getvalue())
                    mock_run.assert_not_called()
            # Unverified fetched descendant, stale fallback behind live branch, or unavailable live branch SHA fails closed.
            desc_sha = "d" * 40
            for case_label, fetched_sha, live_sha, err_pat in (
                ("unverified_descendant", desc_sha, BASE_SHA, "does not match PR base SHA"),
                ("stale_fallback_behind_live", BASE_SHA, desc_sha, "does not match PR base SHA"),
                ("unavailable_live_branch_sha", BASE_SHA, None, "GitHub base branch head SHA unavailable"),
            ):
                with self.subTest(case=case_label):
                    stderr_desc = io.StringIO()
                    with mock.patch.dict(os.environ, senv, clear=False), mock.patch.object(ag_pr.gemini_cli_audit_pr, "fetch_pull_request", return_value={"base": {"ref": "main", "sha": BASE_SHA}}), mock.patch("code_mower.provider_runners.pr_worktree.fetch_base_ref_sha", return_value=fetched_sha), mock.patch("code_mower.provider_runners.github_pr.fetch_branch_head_sha", return_value=live_sha), mock.patch.object(ag_pr, "run_antigravity_cli_audit") as mock_run_desc, mock.patch.object(ag_pr._pr, "validate_repo_path_for_wrapper"), mock.patch.object(ag_pr._pr, "resolve_github_token_from_stdin_or_env", return_value="tok-123"), mock.patch("sys.stderr", stderr_desc):
                        self.assertEqual(ag_pr.main(["--read-token-from-stdin", "--repo", "owner/repo", "--pr", "42", "--repo-paths", f"owner/repo:{repo_dir}"]), 1)
                    self.assertIn(err_pat, stderr_desc.getvalue())
                    mock_run_desc.assert_not_called()

if __name__ == "__main__":
    unittest.main()
