"""Operational reconciliation, polling, drift, and checkpoint fixture tests for the GitHub App service."""

from __future__ import annotations

import http.client
import io
import json
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tests._github_app_test_helpers import (
    SHA_A,
    SHA_B,
    SHA_C,
    WEBHOOK_HMAC_FIXTURE,
    FakeClock,
    FakeGitHubServer,
    ReconciliationTestCase,
    _dummy_signer,
    _json_response,
    _make_config,
    _token_response,
)

from code_mower.github_app import (
    GATE_STATUS_CONTEXT,
    ChangedFileMetadata,
    GitHubAPIError,
    GitHubAppClient,
    HttpCallbackTaskDispatcher,
    InstallationRevokedError,
    InstallationTokenProvider,
    PermissionProfileError,
    PullRequestSnapshot,
    RawHttpResponse,
    Reconciler,
    ReconciliationCheckpoint,
    ReconciliationTask,
    TaskDispatchError,
    cli as github_app_cli,
    default_metadata_gate_evaluator,
)


class ReconciliationOpsTests(ReconciliationTestCase):
    def test_poll_once_reuses_sweep_open_pulls_via_304_and_refreshes_on_mid_sweep_peer(
        self,
    ) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        for num, sha in ((1, SHA_A), (2, SHA_B), (3, SHA_C), (4, SHA_A)):
            server.set_pr("acme/widget", num, head_sha=sha, labels=("builder:codex",), etag='W/"s1"')
            server.set_checks(
                "acme/widget",
                sha,
                [
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": 910 + num,
                        "name": "code-mower/audit/claude",
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ],
            )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        list_outcomes: list[bool] = []  # True == 304 Not Modified, False == 200 OK
        orig_list = reconciler.client.list_open_pulls

        def tracking_list(repo: str, **kw: Any) -> Any:
            pulls, not_modified, etag = orig_list(repo, **kw)
            list_outcomes.append(not_modified)
            return pulls, not_modified, etag

        reconciler.client.list_open_pulls = tracking_list  # type: ignore[method-assign]

        # 1. Sweep 1 (4 open PRs): ONLY 1 full-repo list_open_pulls call (ZERO per-PR re-scans!);
        #    peer discovery uses O(1) GET /commits/{sha}/pulls per PR!
        commit_pull_calls: list[str] = []
        orig_commit_pulls = reconciler.client.list_pulls_for_commit

        def tracking_commit_pulls(repo: str, head_sha: str, **kw: Any) -> list[dict[str, Any]]:
            commit_pull_calls.append(head_sha)
            return orig_commit_pulls(repo, head_sha, **kw)

        reconciler.client.list_pulls_for_commit = tracking_commit_pulls  # type: ignore[method-assign]
        sweep1 = reconciler.poll_once()
        self.assertFalse(sweep1.halted)
        self.assertEqual(len(sweep1.repositories[0].pr_results), 4)
        self.assertEqual(list_outcomes, [False])
        self.assertEqual(len(commit_pull_calls), 4)

        # 2. Mid-sweep creation of a NEW blocked peer PR #5 sharing SHA_A (bumping repo ETag):
        #    When PR #1 evaluates during Sweep 2, conditional If-None-Match receives HTTP 200 OK,
        #    refreshes peer inventory inside the coordination lock, discovers PR #5, and publishes
        #    'failure' instead of stale 'success'!
        list_outcomes.clear()
        server2 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server2.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",), etag='W/"v1"')
        server2.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 921,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec2 = self._make_reconciler(
            server2,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_get_pr2 = rec2.client.get_pull_request
        injected = {"done": False}

        def inject_mid_sweep_peer(repo: str, pr_number: int, **kw: Any) -> Any:
            if pr_number == 1 and not injected["done"]:
                injected["done"] = True
                # New blocked peer PR #5 opens on SHA_A right after poll_once() listed PR #1!
                server2.set_pr(
                    "acme/widget",
                    5,
                    head_sha=SHA_A,
                    labels=("builder:codex", "claude-audit-blocked"),
                    etag='W/"v2"',
                )
            return orig_get_pr2(repo, pr_number, **kw)

        rec2.client.get_pull_request = inject_mid_sweep_peer  # type: ignore[method-assign]
        sweep_mid = rec2.poll_once()
        self.assertFalse(sweep_mid.halted)
        self.assertEqual(sweep_mid.repositories[0].pr_results[0].verdict.state, "failure")
        self.assertEqual(server2.statuses[("acme/widget", SHA_A)][0]["state"], "failure")

    def test_renamed_files_preserve_previous_filename_for_protected_and_test_guards(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr(
            "acme/widget",
            75,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 750,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
            owner_logins=("repo-owner",),
        )

        # 1. Renaming a protected workflow file out of .github/workflows/ MUST require owner approval!
        server.files[("acme/widget", 75)] = [
            {
                "filename": "notes/ci.yml",
                "previous_filename": ".github/workflows/ci.yml",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
            }
        ]
        res_prot_rename = reconciler.reconcile_pr("acme/widget", 75, source="poll")
        self.assertEqual(res_prot_rename.verdict.state, "pending")
        self.assertEqual(
            res_prot_rename.verdict.reasons, ("protected_path_owner_approval_required",)
        )
        self.assertIn(".github/workflows/ci.yml", res_prot_rename.verdict.description)

        # 2. Renaming a test file out of tests/ MUST trigger test_integrity_guard_triggered!
        server.files[("acme/widget", 75)] = [
            {
                "filename": "notes/disabled_auth.txt",
                "previous_filename": "tests/test_auth.py",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
            }
        ]
        res_test_rename = reconciler.reconcile_pr("acme/widget", 75, source="poll")
        self.assertEqual(res_test_rename.verdict.state, "failure")
        self.assertEqual(res_test_rename.verdict.reasons, ("test_integrity_guard_triggered",))
        self.assertIn("tests/test_auth.py", res_test_rename.verdict.description)

        # 3. Pure rename staying inside tests/ (with no net deletions) passes cleanly!
        server.files[("acme/widget", 75)] = [
            {
                "filename": "tests/test_auth_v2.py",
                "previous_filename": "tests/test_auth.py",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
            }
        ]
        res_test_move_ok = reconciler.reconcile_pr("acme/widget", 75, source="poll")
        self.assertEqual(res_test_move_ok.verdict.state, "success")

        # 4. Exact-HEAD owner APPROVED review unblocks protected-path rename cleanly!
        server.files[("acme/widget", 75)] = [
            {
                "filename": "notes/ci.yml",
                "previous_filename": ".github/workflows/ci.yml",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
            }
        ]
        server.reviews[("acme/widget", 75)] = [
            {
                "id": 751,
                "user": {"login": "repo-owner"},
                "state": "APPROVED",
                "commit_id": SHA_A,
                "submitted_at": "2026-12-07T01:00:00Z",
            }
        ]
        res_owner_ok = reconciler.reconcile_pr("acme/widget", 75, source="poll")
        self.assertEqual(res_owner_ok.verdict.state, "success")

    def test_authoritative_etag_cache_stays_paired_across_mid_sweep_200_then_304_and_commit_webhook(
        self,
    ) -> None:
        # 1. Mid-sweep PR list change (200 refreshes inventory + ETag) followed by 304 on the next
        #    PR in the SAME sweep MUST reuse the NEW inventory (discovering blocked peer PR #3 on
        #    SHA_B), NEVER an older sweep snapshot!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",), etag='W/"v1"')
        server.set_pr("acme/widget", 2, head_sha=SHA_B, labels=("builder:codex",), etag='W/"v1"')
        for sha, cid in ((SHA_A, 931), (SHA_B, 932)):
            server.set_checks(
                "acme/widget",
                sha,
                [
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": cid,
                        "name": "code-mower/audit/claude",
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ],
            )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_get_pr = reconciler.client.get_pull_request
        orig_list = reconciler.client.list_open_pulls
        list_statuses: list[tuple[bool, str | None]] = []
        injected = {"done": False}

        def tracking_list(repo: str, **kw: Any) -> Any:
            pulls, not_modified, etag = orig_list(repo, **kw)
            list_statuses.append((not_modified, etag))
            return pulls, not_modified, etag

        def inject_pr3_during_pr1(repo: str, pr_number: int, **kw: Any) -> Any:
            if pr_number == 1 and not injected["done"]:
                injected["done"] = True
                # Blocked PR #3 opens on SHA_B (PR #2's head!) while PR #1 is mid-evaluation!
                server.set_pr(
                    "acme/widget",
                    3,
                    head_sha=SHA_B,
                    labels=("builder:codex", "claude-audit-blocked"),
                    etag='W/"v2"',
                )
            return orig_get_pr(repo, pr_number, **kw)

        reconciler.client.list_open_pulls = tracking_list  # type: ignore[method-assign]
        reconciler.client.get_pull_request = inject_pr3_during_pr1  # type: ignore[method-assign]

        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        by_pr = {item.pr_number: item for item in sweep.repositories[0].pr_results}
        self.assertEqual(by_pr[1].verdict.state, "success")
        # PR #2's O(1) /commits/{sha}/pulls peer check discovered newly opened blocked PR #3 live!
        self.assertEqual(by_pr[2].verdict.state, "failure")
        self.assertEqual(server.statuses[("acme/widget", SHA_B)][0]["state"], "failure")
        # Only 1 full-repo list_open_pulls call for the entire sweep (zero per-PR full-repo scans!).
        self.assertEqual(list_statuses, [(False, 'W/"v1"')])

        # 2. Commit-level webhook refreshes open-PR inventory (seeing newly opened PR #4 on SHA_C)
        #    -> synchronizes checkpoint.open_prs_by_repo -> subsequent poll_once receiving 304
        #    evaluates newly opened PR #4!
        server2 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server2.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",), etag='W/"w1"')
        server2.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 941,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec2 = self._make_reconciler(
            server2,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        sweep_init = rec2.poll_once()
        self.assertEqual([r.pr_number for r in sweep_init.repositories[0].pr_results], [1])

        # New PR #4 opens on SHA_C (bumping ETag to W/"w2"), then commit-level check_run arrives for SHA_A!
        server2.set_pr("acme/widget", 4, head_sha=SHA_C, labels=("builder:codex",), etag='W/"w2"')
        server2.set_checks(
            "acme/widget",
            SHA_C,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 944,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_C,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        webhook_body = json.dumps(
            {
                "action": "completed",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "check_run": {"head_sha": SHA_A, "pull_requests": [{"number": 1}]},
            }
        ).encode("utf-8")
        wh_res = rec2.handle_webhook(
            self._signed_headers(webhook_body, delivery_id="deliv-sync-1", event_type="check_run"),
            webhook_body,
        )
        self.assertEqual(wh_res.status, "dispatched")
        # Commit-level webhook MUST have synchronized checkpoint.open_prs_by_repo to [1, 4]!
        self.assertEqual(rec2.checkpoint.open_prs_by_repo["acme/widget"], [1, 4])

        # Subsequent poll_once gets HTTP 304 on W/"w2" AND STILL reconciles newly opened PR #4!
        sweep_after = rec2.poll_once()
        self.assertTrue(sweep_after.repositories[0].not_modified)
        reconciled_after = {r.pr_number: r for r in sweep_after.repositories[0].pr_results}
        self.assertEqual(sorted(reconciled_after), [1, 4])
        self.assertEqual(reconciled_after[4].status, "published")
        self.assertEqual(reconciled_after[4].verdict.state, "success")
        self.assertEqual(server2.statuses[("acme/widget", SHA_C)][0]["state"], "success")

    def test_multipage_poll_uses_single_open_pulls_sweep_and_o1_commit_pulls_for_mid_sweep_peers(
        self,
    ) -> None:
        # Multi-page repo (55 open PRs > default per_page=50, where list_open_pulls disables ETag):
        # MUST perform ONLY 1 list_open_pulls() sweep (never O(N^2) re-listings) + O(1)
        # GET /commits/{sha}/pulls per PR, while still discovering a newly created mid-sweep
        # blocked peer PR #56 sharing PR #10's head_sha!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        for num in range(1, 56):
            sha = f"{num:040x}"
            server.set_pr("acme/widget", num, head_sha=sha, labels=("builder:codex",))
            server.set_checks(
                "acme/widget",
                sha,
                [
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": 2000 + num,
                        "name": "code-mower/audit/claude",
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ],
            )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )

        # Verify request policy: GET /commits/{sha}/pulls allowed; GET /commits/{sha} forbidden!
        with self.assertRaises(PermissionProfileError):
            reconciler.client.request("GET", f"/repos/acme/widget/commits/{SHA_A}")
        # Verify list_pulls_for_commit fails closed when pagination exceeds max_pages.
        server_trunc = FakeGitHubServer(profile_name="shadow")
        for num in range(1, 4):
            server_trunc.set_pr("acme/widget", num, head_sha=SHA_A)
        rec_trunc = self._make_reconciler(server_trunc, profile_name="shadow")
        self.assertEqual(
            len(rec_trunc.client.list_pulls_for_commit("acme/widget", SHA_A, per_page=2, max_pages=2)),
            3,
        )
        with self.assertRaises(GitHubAPIError):
            rec_trunc.client.list_pulls_for_commit("acme/widget", SHA_A, per_page=1, max_pages=2)

        list_open_calls = {"n": 0}
        commit_pulls_calls = {"n": 0}
        injected = {"done": False}
        orig_list_open = reconciler.client.list_open_pulls
        orig_commit_pulls = reconciler.client.list_pulls_for_commit
        orig_get_pr = reconciler.client.get_pull_request
        pr10_sha = f"{10:040x}"

        def count_list_open(repo: str, **kw: Any) -> Any:
            list_open_calls["n"] += 1
            return orig_list_open(repo, **kw)

        def count_commit_pulls(repo: str, head_sha: str, **kw: Any) -> list[dict[str, Any]]:
            commit_pulls_calls["n"] += 1
            return orig_commit_pulls(repo, head_sha, **kw)

        def inject_peer56_during_pr5(repo: str, pr_number: int, **kw: Any) -> Any:
            if pr_number == 5 and not injected["done"]:
                injected["done"] = True
                # Blocked peer PR #56 opens mid-sweep sharing PR #10's head_sha!
                server.set_pr(
                    "acme/widget",
                    56,
                    head_sha=pr10_sha,
                    labels=("builder:codex", "claude-audit-blocked"),
                )
            return orig_get_pr(repo, pr_number, **kw)

        reconciler.client.list_open_pulls = count_list_open  # type: ignore[method-assign]
        reconciler.client.list_pulls_for_commit = count_commit_pulls  # type: ignore[method-assign]
        reconciler.client.get_pull_request = inject_peer56_during_pr5  # type: ignore[method-assign]

        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        self.assertEqual(len(sweep.repositories[0].pr_results), 55)
        self.assertEqual(list_open_calls["n"], 1)
        self.assertEqual(commit_pulls_calls["n"], 55)
        by_pr = {item.pr_number: item for item in sweep.repositories[0].pr_results}
        self.assertEqual(by_pr[1].verdict.state, "success")
        self.assertEqual(by_pr[10].verdict.state, "failure")
        self.assertEqual(server.statuses[("acme/widget", pr10_sha)][0]["state"], "failure")

    def test_default_branch_commit_falls_back_to_authoritative_open_pulls_for_release_branch_peers(
        self,
    ) -> None:
        # Scenario 1: Commit SHA_A is already merged to main via PR #10, so GitHub's
        # GET /commits/{SHA_A}/pulls returns ONLY the merged PR #10 while open PRs #20
        # (targeting release/1.7, passable) and #21 (targeting release/1.6, blocked) share SHA_A.
        # Reconciler MUST detect the merged/missing primary PR, fall back to authoritative
        # open-PR inventory, discover peer PR #21, and publish 'failure' (never stale 'success')!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr(
            "acme/widget",
            20,
            head_sha=SHA_A,
            labels=("builder:codex",),
            base_ref="release/1.7",
        )
        server.set_pr(
            "acme/widget",
            21,
            head_sha=SHA_A,
            labels=("builder:codex", "claude-audit-blocked"),
            base_ref="release/1.6",
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 3020,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        merged_pr_only = [
            {
                "number": 10,
                "state": "closed",
                "merged_at": "2026-12-07T00:00:00Z",
                "head": {"sha": SHA_A, "ref": "feat/original"},
                "base": {"ref": "main"},
            }
        ]
        fallback_calls = {"n": 0}
        orig_list_open = reconciler.client.list_open_pulls

        def count_fallback(repo: str, **kw: Any) -> Any:
            fallback_calls["n"] += 1
            return orig_list_open(repo, **kw)

        reconciler.client.list_open_pulls = count_fallback  # type: ignore[method-assign]
        reconciler.client.list_pulls_for_commit = lambda repo, sha, **kw: list(merged_pr_only)  # type: ignore[method-assign]

        res_20 = reconciler.reconcile_pr("acme/widget", 20, source="poll")
        self.assertEqual(fallback_calls["n"], 1)
        self.assertEqual(res_20.status, "published")
        self.assertEqual(res_20.verdict.state, "failure")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "failure")

        # Scenario 2: Commit SHA_B was pushed directly to main (GET /commits/{SHA_B}/pulls
        # returns [] omitting open release-branch PRs #30 and draft peer #31).
        # Reconciler detects primary PR #30 is missing, falls back to authoritative open-PR
        # inventory, discovers draft peer #31, and publishes 'pending'!
        server2 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server2.set_pr(
            "acme/widget",
            30,
            head_sha=SHA_B,
            labels=("builder:codex",),
            base_ref="release/1.7",
        )
        server2.set_pr(
            "acme/widget",
            31,
            head_sha=SHA_B,
            labels=("builder:codex",),
            draft=True,
            base_ref="release/1.6",
        )
        server2.set_checks(
            "acme/widget",
            SHA_B,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 3030,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_B,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec2 = self._make_reconciler(
            server2,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        rec2.client.list_pulls_for_commit = lambda repo, sha, **kw: []  # type: ignore[method-assign]
        res_30 = rec2.reconcile_pr("acme/widget", 30, source="poll")
        self.assertEqual(res_30.status, "published")
        self.assertEqual(res_30.verdict.state, "pending")
        self.assertEqual(server2.statuses[("acme/widget", SHA_B)][0]["state"], "pending")

    def test_primary_evaluation_api_error_invalidates_stale_gate_success_to_pending(self) -> None:
        # 1. Active profile: PR #95 already has a passing 'code-mower/gate: success' standing on
        #    SHA_A. When a subsequent primary evaluation hits a non-auth HTTP 500 while fetching
        #    PR metadata (e.g., /pulls/95/files), reconciler MUST publish fail-closed 'pending'
        #    to immediately invalidate the stale 'success' before returning status='error'!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 95, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 950,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        ok_res = reconciler.reconcile_pr("acme/widget", 95, source="poll")
        self.assertEqual(ok_res.status, "published")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

        # Now inject a non-auth HTTP 500 during _build_snapshot() (list_pull_files_metadata).
        def failing_files(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            del repo, pr_number, kw
            raise GitHubAPIError("GET", "/repos/acme/widget/pulls/95/files", 500, "Server Error")

        reconciler.client.list_pull_files_metadata = failing_files  # type: ignore[method-assign]
        err_res = reconciler.reconcile_pr("acme/widget", 95, source="poll")
        self.assertEqual(err_res.status, "error")
        self.assertEqual(err_res.error, "HTTP 500")
        self.assertIsNotNone(err_res.verdict)
        self.assertEqual(err_res.verdict.state, "pending")
        self.assertEqual(err_res.verdict.reasons, ("primary_evaluation_incomplete",))
        self.assertIsNotNone(err_res.publish_result)
        self.assertEqual(err_res.publish_result.action, "published")
        # Stale 'success' on GitHub was immediately invalidated to 'pending'!
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "pending")

        # 2. Shadow profile: same primary API error returns status='error' with zero mutations!
        shadow_server = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        shadow_server.set_pr("acme/widget", 96, head_sha=SHA_A, labels=("builder:codex",))
        shadow_rec = self._make_reconciler(shadow_server, profile_name="shadow")
        shadow_rec.client.list_pull_files_metadata = failing_files  # type: ignore[method-assign]
        shadow_err = shadow_rec.reconcile_pr("acme/widget", 96, source="poll")
        self.assertEqual(shadow_err.status, "error")
        self.assertEqual(shadow_err.verdict.state, "pending")
        self.assertEqual(shadow_server.posted_statuses, [])

    def test_truncated_commit_status_history_fails_closed_and_still_publishes_pending(
        self,
    ) -> None:
        # Case A: Commit has >1,000 commit statuses (exceeding max_pages=10) with a stale
        # 'code-mower/gate: success' standing near the top of page 1.
        # list_commit_statuses() MUST still fail closed on truncation, AND active-mode error
        # recovery MUST still publish fail-closed 'pending' via bounded status lookup!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 97, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 970,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        ok_res = reconciler.reconcile_pr("acme/widget", 97, source="poll")
        self.assertEqual(ok_res.status, "published")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

        # Append 1,050 older unrelated statuses behind the standing 'code-mower/gate: success'.
        server.statuses[("acme/widget", SHA_A)].extend(
            {"context": f"ci/noise-{idx}", "state": "success", "description": "ok"}
            for idx in range(1050)
        )
        with self.assertRaises(GitHubAPIError):
            reconciler.client.list_commit_statuses("acme/widget", SHA_A)

        err_res = reconciler.reconcile_pr("acme/widget", 97, source="poll")
        self.assertEqual(err_res.status, "error")
        self.assertEqual(err_res.verdict.state, "pending")
        self.assertEqual(err_res.verdict.reasons, ("primary_evaluation_incomplete",))
        self.assertIsNotNone(err_res.publish_result)
        self.assertEqual(err_res.publish_result.action, "published")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["context"], GATE_STATUS_CONTEXT)
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "pending")

        # Repeat poll on the same truncated commit MUST stay idempotent (no duplicate POST!).
        posted_count = len(server.posted_statuses)
        repeat_res = reconciler.reconcile_pr("acme/widget", 97, source="poll")
        self.assertEqual(repeat_res.status, "error")
        self.assertIsNotNone(repeat_res.publish_result)
        self.assertEqual(repeat_res.publish_result.action, "skipped_unchanged")
        self.assertEqual(len(server.posted_statuses), posted_count)

        # Case B: Stale 'code-mower/gate: success' is buried past page 10 behind 1,050 newer
        # unrelated statuses -> bounded lookup returns None (does NOT raise truncation error)
        # and active-mode error recovery STILL publishes fail-closed 'pending'!
        server2 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server2.set_pr("acme/widget", 98, head_sha=SHA_B, labels=("builder:codex",))
        server2.statuses[("acme/widget", SHA_B)] = [
            {"context": f"ci/newer-{idx}", "state": "success", "description": "ok"}
            for idx in range(1050)
        ] + [
            {
                "context": GATE_STATUS_CONTEXT,
                "state": "success",
                "description": "stale green",
                "creator": {"login": "code-mower-app[bot]"},
            }
        ]
        rec2 = self._make_reconciler(
            server2,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        buried_res = rec2.reconcile_pr("acme/widget", 98, source="poll")
        self.assertEqual(buried_res.status, "error")
        self.assertEqual(buried_res.verdict.state, "pending")
        self.assertIsNotNone(buried_res.publish_result)
        self.assertEqual(buried_res.publish_result.action, "published")
        self.assertEqual(server2.statuses[("acme/widget", SHA_B)][0]["context"], GATE_STATUS_CONTEXT)
        self.assertEqual(server2.statuses[("acme/widget", SHA_B)][0]["state"], "pending")

        # Next poll finds the newly published 'pending' at index 0 on page 1 -> skipped_unchanged!
        buried_repeat = rec2.reconcile_pr("acme/widget", 98, source="poll")
        self.assertEqual(buried_repeat.status, "error")
        self.assertIsNotNone(buried_repeat.publish_result)
        self.assertEqual(buried_repeat.publish_result.action, "skipped_unchanged")

    def test_pr_metadata_drift_revalidates_and_fails_closed_for_primary_and_peer_prs(
        self,
    ) -> None:
        # 1. Primary PR single metadata drift (label added mid-collection without changing head_sha):
        #    MUST detect drift on confirmation, re-evaluate fresh metadata, and publish failure!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 101, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 1010,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_files = rec.client.list_pull_files_metadata
        drifted_once = {"done": False}

        def mutate_label_mid_collection(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files = orig_files(repo, pr_number, **kw)
            if pr_number == 101 and not drifted_once["done"]:
                drifted_once["done"] = True
                server.set_pr(
                    "acme/widget",
                    101,
                    head_sha=SHA_A,
                    labels=("builder:codex", "claude-audit-blocked"),
                )
            return files

        rec.client.list_pull_files_metadata = mutate_label_mid_collection  # type: ignore[method-assign]
        res_101 = rec.reconcile_pr("acme/widget", 101, source="poll")
        self.assertEqual(res_101.status, "published")
        self.assertEqual(res_101.verdict.state, "failure")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "failure")

        # 2. Primary PR perpetual metadata drift (base_ref/draft keeps changing on same head_sha):
        #    MUST exhaust retries and publish fail-closed 'pending' to invalidate stale 'success'!
        server2 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server2.set_pr("acme/widget", 102, head_sha=SHA_B, labels=("builder:codex",))
        server2.set_checks(
            "acme/widget",
            SHA_B,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 1020,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_B,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec2 = self._make_reconciler(
            server2,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        ok_102 = rec2.reconcile_pr("acme/widget", 102, source="poll")
        self.assertEqual(ok_102.status, "published")
        self.assertEqual(server2.statuses[("acme/widget", SHA_B)][0]["state"], "success")

        orig_files2 = rec2.client.list_pull_files_metadata
        drift_seq = {"n": 0}

        def perpetually_drift_metadata(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files = orig_files2(repo, pr_number, **kw)
            drift_seq["n"] += 1
            server2.set_pr(
                "acme/widget",
                102,
                head_sha=SHA_B,
                labels=("builder:codex",),
                draft=(drift_seq["n"] % 2 == 1),
                base_ref=f"release-{drift_seq['n']}",
            )
            return files

        rec2.client.list_pull_files_metadata = perpetually_drift_metadata  # type: ignore[method-assign]
        drift_res = rec2.reconcile_pr("acme/widget", 102, source="poll")
        self.assertEqual(drift_res.status, "head_moving")
        self.assertEqual(drift_res.error, "pr_metadata_drifted")
        self.assertIsNotNone(drift_res.verdict)
        self.assertEqual(drift_res.verdict.state, "pending")
        self.assertEqual(drift_res.verdict.reasons, ("pr_metadata_drifted",))
        self.assertIsNotNone(drift_res.publish_result)
        self.assertEqual(drift_res.publish_result.action, "published")
        self.assertEqual(server2.statuses[("acme/widget", SHA_B)][0]["state"], "pending")

        # 3. Shared-HEAD peer PR single metadata drift (peer flips draft=True mid-collection):
        #    MUST detect drift on peer confirmation, re-evaluate peer, and aggregate 'pending'!
        server3 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server3.set_pr("acme/widget", 201, head_sha=SHA_C, labels=("builder:codex",))
        server3.set_pr("acme/widget", 202, head_sha=SHA_C, labels=("builder:codex",))
        server3.set_checks(
            "acme/widget",
            SHA_C,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 2010,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_C,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec3 = self._make_reconciler(
            server3,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_files3 = rec3.client.list_pull_files_metadata
        peer_drifted_once = {"done": False}

        def mutate_peer_once(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files = orig_files3(repo, pr_number, **kw)
            if pr_number == 202 and not peer_drifted_once["done"]:
                peer_drifted_once["done"] = True
                server3.set_pr(
                    "acme/widget",
                    202,
                    head_sha=SHA_C,
                    labels=("builder:codex",),
                    draft=True,
                )
            return files

        rec3.client.list_pull_files_metadata = mutate_peer_once  # type: ignore[method-assign]
        res_201 = rec3.reconcile_pr("acme/widget", 201, source="poll")
        self.assertEqual(res_201.status, "published")
        self.assertEqual(res_201.verdict.state, "pending")
        self.assertEqual(server3.statuses[("acme/widget", SHA_C)][0]["state"], "pending")

        # 4. Shared-HEAD peer PR perpetual metadata drift -> incomplete peer -> fail-closed 'error'!
        peer_drift_seq = {"n": 0}

        def mutate_peer_forever(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files = orig_files3(repo, pr_number, **kw)
            if pr_number == 202:
                peer_drift_seq["n"] += 1
                server3.set_pr(
                    "acme/widget",
                    202,
                    head_sha=SHA_C,
                    labels=("builder:codex", f"drift-{peer_drift_seq['n']}"),
                )
            return files

        rec3.client.list_pull_files_metadata = mutate_peer_forever  # type: ignore[method-assign]
        res_201_err = rec3.reconcile_pr("acme/widget", 201, source="poll")
        self.assertEqual(res_201_err.status, "error")
        self.assertIn("metadata_drifted", res_201_err.error or "")
        self.assertEqual(res_201_err.verdict.state, "error")
        self.assertEqual(server3.statuses[("acme/widget", SHA_C)][0]["state"], "error")

        # 5. Base branch advances (base.sha changes mid-collection with identical head.sha,
        #    base.ref, labels, draft, and changed_files count) -> MUST trigger drift retry and
        #    evaluate the updated diff (catching a protected workflow file exposed by the new base)!
        server4 = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server4.set_pr(
            "acme/widget",
            301,
            head_sha=SHA_A,
            labels=("builder:codex",),
            base_ref="main",
            base_sha="1" * 40,
        )
        server4.files[("acme/widget", 301)] = [
            {"filename": "src/app.py", "status": "modified", "additions": 2, "deletions": 1}
        ]
        server4.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 3301,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        rec4 = self._make_reconciler(
            server4,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_files4 = rec4.client.list_pull_files_metadata
        base_moved = {"done": False}

        def advance_base_sha_once(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files = orig_files4(repo, pr_number, **kw)
            if pr_number == 301 and not base_moved["done"]:
                base_moved["done"] = True
                server4.set_pr(
                    "acme/widget",
                    301,
                    head_sha=SHA_A,
                    labels=("builder:codex",),
                    base_ref="main",
                    base_sha="2" * 40,
                )
                server4.files[("acme/widget", 301)] = [
                    {
                        "filename": ".github/workflows/ci.yml",
                        "status": "modified",
                        "additions": 1,
                        "deletions": 0,
                    }
                ]
            return files

        rec4.client.list_pull_files_metadata = advance_base_sha_once  # type: ignore[method-assign]
        res_301 = rec4.reconcile_pr("acme/widget", 301, source="poll")
        self.assertEqual(res_301.status, "published")
        self.assertEqual(res_301.verdict.state, "pending")
        self.assertIn("protected_path_owner_approval_required", res_301.verdict.reasons)
        self.assertEqual(server4.statuses[("acme/widget", SHA_A)][0]["state"], "pending")

    def test_evaluator_requires_recognized_builder_provenance_label(self) -> None:
        base_checks = (
            {"name": "ci/unit", "status": "completed", "conclusion": "success"},
            {
                "id": 4001,
                "name": "code-mower/audit/codex",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
                "app": {"slug": "dedicated-reviewer-app"},
            },
            {
                "id": 4002,
                "name": "code-mower/audit/claude",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
                "app": {"slug": "dedicated-reviewer-app"},
            },
        )

        def _eval_with_labels(labels: tuple[str, ...], *, checks: tuple[dict[str, Any], ...] = base_checks) -> Any:
            snap = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=401,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="contributor",
                labels=labels,
                head_ref="feat/provenance",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                changed_files=(ChangedFileMetadata("src/app.py", "modified", 2, 1),),
                check_runs=checks,
            )
            return default_metadata_gate_evaluator(
                snap,
                trusted_audit_app_slugs=("dedicated-reviewer-app",),
            )

        # 1. Missing, empty, or unrecognized builder: labels MUST fail closed as pending!
        for bad_labels in (
            (),
            ("needs-claude-audit",),
            ("builder:",),
            ("builder:   ",),
            ("builder:mystery-agent",),
            ("builder:human", "builder:mystery-agent"),
        ):
            verdict = _eval_with_labels(bad_labels)
            self.assertEqual(verdict.state, "pending", msg=f"labels={bad_labels!r}")
            self.assertEqual(verdict.reasons, ("builder_provenance_missing",))

        # 2. Recognized builder:human and verified builder:external-bot establish non-LLM provenance without excluding AI lanes.
        human_verdict = _eval_with_labels(("builder:human",))
        self.assertEqual(human_verdict.state, "success")
        # Unverified or non-bot-authored builder:external-bot MUST fail closed!
        self.assertEqual(_eval_with_labels(("builder:external-bot",)).reasons, ("builder_provenance_missing",))
        verified_ext_snap = PullRequestSnapshot(
            repo="acme/widget", repo_id=101, pr_number=405, head_sha=SHA_A, state="open", draft=False,
            author="dependabot[bot]", labels=("builder:external-bot",), head_ref="dependabot/pip/mcp",
            base_ref="main", updated_at="2026-12-07T00:00:00Z", default_branch="main",
            changed_files=(ChangedFileMetadata("pyproject.toml", "modified", 1, 1),),
            check_runs=base_checks[:2], external_bot_verified=True,
        )
        self.assertEqual(default_metadata_gate_evaluator(verified_ext_snap, trusted_audit_app_slugs=("dedicated-reviewer-app",)).state, "success")
        self.assertEqual(default_metadata_gate_evaluator(PullRequestSnapshot(**{**verified_ext_snap.__dict__, "labels": ("builder:external-bot", "builder:codex")}), trusted_audit_app_slugs=("dedicated-reviewer-app",)).reasons, ("builder_provenance_missing",))
        self.assertEqual(_eval_with_labels(("builder:external-bot", "builder:mystery-agent")).reasons, ("builder_provenance_missing",))

        # External bots must NEVER qualify for solo-owner self-approval exemption.
        from code_mower.github_app.reconciler import _has_recognized_agent_builder_provenance
        self.assertFalse(_has_recognized_agent_builder_provenance(("builder:external-bot",)))
        self.assertFalse(_has_recognized_agent_builder_provenance(("builder:codex", "builder:external-bot")))
        self.assertTrue(_has_recognized_agent_builder_provenance(("builder:codex",)))

        # 3. Recognized builder:antigravity succeeds with independent Codex/Claude audits.
        ag_verdict = _eval_with_labels(("builder:antigravity",))
        self.assertEqual(ag_verdict.state, "success")

        # 4. Strict author exclusion still prevents self-audit for builder:codex with only codex audit.
        codex_only_checks = base_checks[:2]
        self_verdict = _eval_with_labels(("builder:codex",), checks=codex_only_checks)
        self.assertEqual(self_verdict.state, "pending")
        self.assertEqual(self_verdict.reasons, ("independent_review_required",))

    def test_canonical_provider_alias_normalization_enforces_author_exclusion(self) -> None:
        # Every same-provider builder/reviewer alias pair MUST be excluded from independent credit!
        same_provider_pairs = (
            ("builder:gemini", "gemini_cli"),
            ("builder:gemini", "gemini-cli"),
            ("builder:gemini-cli", "gemini"),
            ("builder:hermes", "hermes_cli"),
            ("builder:hermes", "hermes-cli"),
            ("builder:devin", "devin_cli"),
            ("builder:devin", "devin-cli"),
            ("builder:devin-cloud", "devin_cli"),
            ("builder:muse", "muse_cli"),
            ("builder:antigravity", "antigravity_cli"),
            ("builder:grok", "grok_build"),
            ("builder:grok-build", "grok"),
            ("builder:grok-build", "cursor_bugbot"),
            ("builder:grok-build", "cursor_cloud_agent"),
            ("builder:cursor", "grok_build"),
            ("builder:grok-bot", "grok_build"),
            ("builder:xai", "cursor_bugbot"),
            ("builder:gemini", "antigravity_cli"),
            ("builder:antigravity", "gemini_cli"),
            ("builder:claude-code", "claude_audit"),
            ("builder:claude", "claude_review"),
            ("builder:cursor", "cursor_bugbot"),
            ("builder:cursor", "cursor_cloud_agent"),
            ("builder:grok-bot", "cursor_bugbot"),
        )
        for idx, (builder_label, review_lane) in enumerate(same_provider_pairs, start=1):
            snap = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=500 + idx,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="contributor",
                labels=(builder_label,),
                head_ref="feat/alias-parity",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                changed_files=(ChangedFileMetadata("src/app.py", "modified", 2, 1),),
                check_runs=(
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": 5000 + idx,
                        "name": f"code-mower/audit/{review_lane}",
                        "head_sha": SHA_A,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ),
            )
            verdict = default_metadata_gate_evaluator(
                snap,
                trusted_audit_app_slugs=("dedicated-reviewer-app",),
            )
            self.assertEqual(
                verdict.state,
                "pending",
                msg=f"{builder_label} must exclude {review_lane}",
            )
            self.assertEqual(verdict.reasons, ("independent_review_required",))

        # Cross-provider review passes; passing cursor_bugbot never masks blocked grok_build or satisfies needs-grok-build-audit; renamed alias (claude_audit -> claude) recovers.
        masked_snap = PullRequestSnapshot(repo="acme/widget", repo_id=101, pr_number=598, head_sha=SHA_A, state="open", draft=False, author="contributor", labels=("builder:codex",), head_ref="feat/xai-mask", base_ref="main", updated_at="2026-12-07T00:00:00Z", default_branch="main", changed_files=(ChangedFileMetadata("src/app.py", "modified", 2, 1),), check_runs=({"name": "ci/unit", "status": "completed", "conclusion": "success"}, {"id": 6001, "name": "code-mower/audit/grok_build", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "started_at": "2026-12-07T00:00:00Z", "app": {"slug": "dedicated-reviewer-app"}}, {"id": 6002, "name": "code-mower/audit/cursor_bugbot", "head_sha": SHA_A, "status": "completed", "conclusion": "success", "started_at": "2026-12-07T00:01:00Z", "app": {"slug": "dedicated-reviewer-app"}}))
        req_gb_snap = PullRequestSnapshot(**{**vars(masked_snap), "labels": ("builder:codex", "needs-grok-build-audit"), "check_runs": (masked_snap.check_runs[0], masked_snap.check_runs[2])})
        rec_snap = PullRequestSnapshot(**{**vars(masked_snap), "check_runs": (masked_snap.check_runs[0], {**masked_snap.check_runs[1], "name": "code-mower/audit/claude_audit"}, {**masked_snap.check_runs[2], "name": "code-mower/audit/claude"})})
        cur_pair = PullRequestSnapshot(**{**vars(masked_snap), "check_runs": (masked_snap.check_runs[0], {**masked_snap.check_runs[1], "name": "code-mower/audit/cursor_bugbot"}, {**masked_snap.check_runs[2], "name": "code-mower/audit/cursor_cloud_agent"})})
        self.assertEqual((default_metadata_gate_evaluator(masked_snap, trusted_audit_app_slugs=("dedicated-reviewer-app",)).state, default_metadata_gate_evaluator(req_gb_snap, trusted_audit_app_slugs=("dedicated-reviewer-app",)).state, default_metadata_gate_evaluator(rec_snap, trusted_audit_app_slugs=("dedicated-reviewer-app",)).state, default_metadata_gate_evaluator(cur_pair, trusted_audit_app_slugs=("dedicated-reviewer-app",)).state), ("failure", "pending", "success", "failure"))
        cross_snap = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=599,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="contributor",
            labels=("builder:gemini",),
            head_ref="feat/alias-cross",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 2, 1),),
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 5999,
                    "name": "code-mower/audit/claude_audit",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ),
        )
        cross_verdict = default_metadata_gate_evaluator(
            cross_snap,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        self.assertEqual(cross_verdict.state, "success")

    def test_poll_once_routes_through_configured_http_callback_dispatcher(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 11, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr("acme/widget", 12, head_sha=SHA_B, labels=("builder:codex",))

        dispatched_payloads: list[dict[str, Any]] = []
        fail_pr11 = {"enabled": False}

        def callback_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del headers, timeout
            self.assertEqual(method, "POST")
            self.assertEqual(url, "https://worker.example.com/reconcile")
            payload = json.loads((body or b"{}").decode("utf-8"))
            dispatched_payloads.append(payload)
            if fail_pr11["enabled"] and payload.get("pr_number") == 11:
                return _json_response(503, {"error": "queue overloaded"})
            return _json_response(202, {"queued": True})

        config = _make_config(
            profile_name="active", repos=("acme/widget",), app_slug="code-mower-app"
        )
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        dispatcher = HttpCallbackTaskDispatcher(
            "https://worker.example.com/reconcile",
            transport=callback_transport,
        )
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            dispatcher=dispatcher,
            clock=server.clock,
        )

        # 1. Poll routes both open PRs through HttpCallbackTaskDispatcher (not local reconcile_pr)
        #    and exits 0 from `reconcile --once`!
        out_ok = io.StringIO()
        with redirect_stdout(out_ok):
            rc_ok = github_app_cli.main(["reconcile", "--once", "--json"], reconciler=reconciler)
        self.assertEqual(rc_ok, 0)
        sweep_ok = json.loads(out_ok.getvalue())
        self.assertFalse(sweep_ok["halted"])
        self.assertEqual(
            [(p["pr_number"], p["status"]) for p in sweep_ok["repositories"][0]["pr_results"]],
            [(11, "dispatched"), (12, "dispatched")],
        )
        self.assertEqual(
            [(p["repo"], p["pr_number"], p["head_sha"], p["source"]) for p in dispatched_payloads],
            [
                ("acme/widget", 11, SHA_A, "poll"),
                ("acme/widget", 12, SHA_B, "poll"),
            ],
        )
        # Zero local status mutations because work was delegated to the HTTP callback worker.
        self.assertEqual(server.posted_statuses, [])

        # 2. Callback failure on PR #11 isolates PR #11 as status="error" ("dispatch_failed"),
        #    still dispatches PR #12, and causes `reconcile --once` to exit 1!
        fail_pr11["enabled"] = True
        out_err = io.StringIO()
        with redirect_stdout(out_err):
            rc_err = github_app_cli.main(
                ["reconcile", "--once", "--force", "--json"], reconciler=reconciler
            )
        self.assertEqual(rc_err, 1)
        sweep_err = json.loads(out_err.getvalue())
        self.assertEqual(
            [(p["pr_number"], p["status"], p["error"]) for p in sweep_err["repositories"][0]["pr_results"]],
            [(11, "error", "dispatch_failed"), (12, "dispatched", None)],
        )

    def test_webhook_rejected_dispatch_receipt_forgets_delivery_and_allows_retry(self) -> None:
        from code_mower.github_app.dispatcher import DispatchReceipt

        class _ToggleRejectDispatcher:
            def __init__(self) -> None:
                self.reject = True
                self.seen_task_ids: list[str] = []

            def dispatch(self, task: ReconciliationTask) -> DispatchReceipt:
                self.seen_task_ids.append(task.task_id)
                if self.reject:
                    return DispatchReceipt(
                        accepted=False,
                        mode="custom_queue",
                        task_id=task.task_id,
                        http_status=503,
                    )
                return DispatchReceipt(
                    accepted=True,
                    mode="custom_queue",
                    task_id=task.task_id,
                    http_status=202,
                )

        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/widget", 15, head_sha=SHA_A, labels=("builder:codex",))
        config = _make_config(profile_name="shadow", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        dispatcher = _ToggleRejectDispatcher()
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            dispatcher=dispatcher,
            clock=server.clock,
        )

        body = json.dumps(
            {
                "action": "synchronize",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 15, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")
        headers = self._signed_headers(
            body, delivery_id="deliv-reject-retry-1", event_type="pull_request"
        )

        # 1. Rejected receipt -> raises TaskDispatchError AND forgets delivery_id!
        with self.assertRaises(TaskDispatchError):
            reconciler.handle_webhook(headers, body)
        self.assertEqual(len(reconciler.deduplicator), 0)

        # 2. HTTP endpoint surfaces rejected receipt as HTTP 503 retryable error!
        http_server = github_app_cli.create_webhook_http_server(
            reconciler, host="127.0.0.1", port=0
        )
        port = http_server.server_address[1]
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/webhook",
                    body=body,
                    headers={**headers, "Content-Length": str(len(body))},
                )
                resp = conn.getresponse()
                err_body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 503)
                self.assertEqual(err_body["error"], "dispatch_failed")
                self.assertTrue(err_body["retryable"])
            finally:
                conn.close()
            self.assertEqual(len(reconciler.deduplicator), 0)

            # 3. Once dispatcher recovers, redelivery with the EXACT SAME delivery_id succeeds!
            dispatcher.reject = False
            conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn2.request(
                    "POST",
                    "/webhook",
                    body=body,
                    headers={**headers, "Content-Length": str(len(body))},
                )
                resp2 = conn2.getresponse()
                ok_body = json.loads(resp2.read().decode("utf-8"))
                self.assertEqual(resp2.status, 200)
                self.assertEqual(ok_body["status"], "dispatched")
            finally:
                conn2.close()
            self.assertEqual(len(reconciler.deduplicator), 1)
        finally:
            http_server.shutdown()
            http_server.server_close()
            thread.join(timeout=5.0)

    def test_coalesced_reconcile_preserves_each_callers_source_and_stale_expected_head(
        self,
    ) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/widget", 19, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 1919,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        entered_eval = threading.Event()
        release_eval = threading.Event()
        orig_files = reconciler.client.list_pull_files_metadata

        def paused_files(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            entered_eval.set()
            release_eval.wait(timeout=5.0)
            return orig_files(repo, pr_number, **kw)

        reconciler.client.list_pull_files_metadata = paused_files  # type: ignore[method-assign]
        results: dict[str, Any] = {}

        def caller_poll() -> None:
            results["poll"] = reconciler.reconcile_pr(
                "acme/widget",
                19,
                expected_head_sha=None,
                source="poll",
            )

        def caller_webhook() -> None:
            results["webhook"] = reconciler.reconcile_pr(
                "acme/widget",
                19,
                expected_head_sha=SHA_B,  # Stale expected head vs live SHA_A!
                source="webhook",
            )

        t_poll = threading.Thread(target=caller_poll)
        t_poll.start()
        self.assertTrue(entered_eval.wait(timeout=5.0))

        t_webhook = threading.Thread(target=caller_webhook)
        t_webhook.start()
        # Wait briefly until webhook caller has entered coordinator queue behind caller_poll.
        deadline = time.monotonic() + 2.0
        coord_key = ("101", 19, SHA_A)
        while time.monotonic() < deadline:
            with reconciler.coordinator._lock:
                slot = reconciler.coordinator._active.get(coord_key)
                if slot is not None and slot.dirty:
                    break
            time.sleep(0.01)
        release_eval.set()
        t_poll.join(timeout=5.0)
        t_webhook.join(timeout=5.0)

        self.assertEqual(results["poll"].source, "poll")
        self.assertFalse(results["poll"].stale_expected_head)
        self.assertFalse(results["poll"].coalesced)
        self.assertEqual(results["webhook"].source, "webhook")
        self.assertTrue(results["webhook"].stale_expected_head)
        self.assertTrue(results["webhook"].coalesced)

    def test_audit_attestation_preserves_repo_private_visibility_for_structured_findings(
        self,
    ) -> None:
        structured_findings = [
            {
                "finding_id": "F1",
                "severity": "P3",
                "file": "src/app.py",
                "line": 12,
                "title": "Minor naming suggestion",
            }
        ]

        # 1. Public repo (base.repo.private is False): structured-findings publication PASSES!
        pub_server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        pub_server.set_pr(
            "acme/widget",
            41,
            head_sha=SHA_A,
            labels=("builder:codex",),
            repo_private=False,
        )
        pub_server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        pub_server.add_audit_publication_comment(
            "acme/widget",
            41,
            lane="claude",
            head_sha=SHA_A,
            verdict="PASS",
            comment_id=4101,
            run_id=94101,
            attested=True,
            findings=structured_findings,
        )
        pub_rec = self._make_reconciler(
            pub_server, profile_name="active", allow_actions_read=True
        )
        pub_res = pub_rec.reconcile_pr("acme/widget", 41, source="poll")
        self.assertEqual(pub_res.status, "published")
        self.assertEqual(pub_res.verdict.state, "success")

        # 2. Private repo (base.repo.private is True): attested structured-findings publication PASSES!
        priv_server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        priv_server.set_pr(
            "acme/widget",
            42,
            head_sha=SHA_B,
            labels=("builder:codex",),
            repo_private=True,
        )
        priv_server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        priv_server.add_audit_publication_comment(
            "acme/widget",
            42,
            lane="claude",
            head_sha=SHA_B,
            verdict="PASS",
            comment_id=4201,
            run_id=94201,
            attested=True,
            findings=structured_findings,
        )
        priv_rec = self._make_reconciler(
            priv_server, profile_name="active", allow_actions_read=True
        )
        priv_res = priv_rec.reconcile_pr("acme/widget", 42, source="poll")
        self.assertEqual(priv_res.status, "published")
        self.assertEqual(priv_res.verdict.state, "success")

        # 3. Private repo with UNATTESTED structured-findings publication: still REJECTED!
        unk_server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        unk_server.set_pr(
            "acme/widget",
            43,
            head_sha=SHA_C,
            labels=("builder:codex",),
            repo_private=True,
        )
        unk_server.set_checks(
            "acme/widget",
            SHA_C,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        unk_server.add_audit_publication_comment(
            "acme/widget",
            43,
            lane="claude",
            head_sha=SHA_C,
            verdict="PASS",
            comment_id=4301,
            run_id=94301,
            attested=False,
            findings=structured_findings,
        )
        unk_rec = self._make_reconciler(
            unk_server, profile_name="active", allow_actions_read=True
        )
        unk_res = unk_rec.reconcile_pr("acme/widget", 43, source="poll")
        self.assertEqual(unk_res.verdict.state, "pending")
        self.assertEqual(unk_res.verdict.reasons, ("independent_review_required",))

    def test_scoped_installation_token_422_halts_with_owner_action_diagnostic(self) -> None:
        clock = FakeClock(1_770_000_000.0)
        token_calls: list[dict[str, Any]] = []

        def transport_422(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            del method, url, headers, timeout
            token_calls.append(json.loads((body or b"{}").decode("utf-8")))
            return _json_response(
                422,
                {
                    "message": (
                        "There is at least one repository that does not exist or is not "
                        "accessible to the parent installation."
                    )
                },
            )

        config = _make_config(
            profile_name="active",
            repos=("acme/widget", "acme/removed-repo"),
            app_slug="code-mower-app",
        )
        provider = InstallationTokenProvider(
            config,
            transport=transport_422,
            signer=_dummy_signer,
            clock=clock,
        )
        with self.assertRaises(InstallationRevokedError) as ctx:
            provider.get_token()
        self.assertTrue(provider.is_halted)
        self.assertEqual(ctx.exception.diagnostic.http_status, 422)
        self.assertEqual(ctx.exception.diagnostic.reason, "credentials_unavailable")
        self.assertIn("allowlist", ctx.exception.diagnostic.owner_action.lower())
        self.assertEqual(len(token_calls), 1)
        self.assertEqual(sorted(token_calls[0]["repositories"]), ["removed-repo", "widget"])

        # Subsequent poll_once sees halted provider immediately without repeating HTTP 422 calls!
        server = FakeGitHubServer(profile_name="active")
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=clock, sleep=clock.sleep
        )
        reconciler = Reconciler(client, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=clock)
        sweep = reconciler.poll_once()
        self.assertTrue(sweep.halted)
        self.assertIsNotNone(sweep.owner_action)
        self.assertEqual(sweep.owner_action.http_status, 422)
        self.assertEqual(len(token_calls), 1)

    def test_polling_paces_against_rate_limit_and_skips_fresh_settled_prs_while_webhooks_run_immediately(
        self,
    ) -> None:
        # 1. 25 settled open PRs in shadow mode: Sweep 1 reconciles all 25; Sweep 2 (304 Not Modified,
        #    unchanged head_sha & updated_at within TTL) skips redundant per-PR fetches cleanly,
        #    and adaptive recommended_poll_interval_seconds(120) paces above 120s to stay inside
        #    the 5,000 req/hr quota!
        server = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        for num in range(1, 26):
            sha = f"{num:040x}"
            server.set_pr("acme/widget", num, head_sha=sha, labels=("builder:codex",))
            server.set_checks(
                "acme/widget",
                sha,
                [
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": 6000 + num,
                        "name": "code-mower/audit/claude",
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ],
            )
        reconciler = self._make_reconciler(
            server,
            profile_name="shadow",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        get_pr_calls = {"n": 0}
        orig_get_pr = reconciler.client.get_pull_request

        def counting_get_pr(repo: str, pr_number: int, **kw: Any) -> Any:
            get_pr_calls["n"] += 1
            return orig_get_pr(repo, pr_number, **kw)

        reconciler.client.get_pull_request = counting_get_pr  # type: ignore[method-assign]

        sweep1 = reconciler.poll_once()
        self.assertFalse(sweep1.halted)
        self.assertEqual(len(sweep1.repositories[0].pr_results), 25)
        self.assertTrue(all(r.status == "shadow_observed" for r in sweep1.repositories[0].pr_results))
        # Adaptive poll interval scales > 120s for 25 open PRs so hourly quota stays < 5,000 req/hr!
        adaptive_25 = reconciler.recommended_poll_interval_seconds(120)
        self.assertGreater(adaptive_25, 120)
        self.assertLessEqual((3600.0 / adaptive_25) * (1 + 25 * 8), 5000.0)

        # Immediate Sweep 2 gets 304 Not Modified and skips all 25 settled PRs (0 get_pull_request calls!).
        get_pr_calls["n"] = 0
        sweep2 = reconciler.poll_once()
        self.assertTrue(sweep2.repositories[0].not_modified)
        self.assertEqual(sweep2.repositories[0].status, "not_modified")
        self.assertEqual(get_pr_calls["n"], 0)
        self.assertTrue(all(r.status == "skipped_fresh" for r in sweep2.repositories[0].pr_results))

        # Advancing clock past settled TTL (300s) resumes periodic refresh cleanly.
        server.clock.advance(301.0)
        sweep3 = reconciler.poll_once()
        self.assertGreater(get_pr_calls["n"], 0)
        self.assertTrue(all(r.status == "shadow_observed" for r in sweep3.repositories[0].pr_results))

        # 2. Low X-RateLimit-Remaining defers excess polling PRs (preserving webhook reserve)
        #    while an inbound webhook STILL reconciles a deferred PR immediately!
        server_rl = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        for num in range(1, 11):
            sha = f"{(100 + num):040x}"
            server_rl.set_pr("acme/widget", num, head_sha=sha, labels=("builder:codex",))
            server_rl.set_checks(
                "acme/widget",
                sha,
                [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
            )
        orig_transport = server_rl.api_transport

        def low_quota_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            resp = orig_transport(method, url, headers, body, timeout)
            enriched = dict(resp.headers)
            enriched["x-ratelimit-limit"] = "5000"
            # Reserve is 500 -> 524 leaves 24 usable reqs -> budget of 3 PRs per sweep (24 // 8).
            enriched["x-ratelimit-remaining"] = "524"
            enriched["x-ratelimit-reset"] = str(int(server_rl.clock() + 1800))
            return RawHttpResponse(status=resp.status, headers=enriched, body=resp.body)

        cfg_rl = _make_config(profile_name="shadow", repos=("acme/widget",))
        prov_rl = InstallationTokenProvider(
            cfg_rl,
            transport=server_rl.auth_transport,
            signer=_dummy_signer,
            clock=server_rl.clock,
        )
        cli_rl = GitHubAppClient(
            prov_rl,
            transport=low_quota_transport,
            clock=server_rl.clock,
            sleep=server_rl.clock.sleep,
        )
        rec_rl = Reconciler(cli_rl, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_rl.clock)
        sweep_rl = rec_rl.poll_once()
        statuses_rl = {r.pr_number: r.status for r in sweep_rl.repositories[0].pr_results}
        self.assertEqual(sum(1 for st in statuses_rl.values() if st == "shadow_observed"), 3)
        self.assertEqual(sum(1 for st in statuses_rl.values() if st == "deferred_rate_limit"), 7)
        self.assertGreater(rec_rl.recommended_poll_interval_seconds(120), 600)

        # Webhook for a deferred PR (#10) reconciles immediately despite low polling budget!
        self.assertEqual(statuses_rl[10], "deferred_rate_limit")
        pr10_sha = f"{110:040x}"
        wh_body = json.dumps(
            {
                "action": "synchronize",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 10, "head": {"sha": pr10_sha}},
            }
        ).encode("utf-8")
        wh_res = rec_rl.handle_webhook(
            self._signed_headers(wh_body, delivery_id="deliv-rl-bypass-10", event_type="pull_request"),
            wh_body,
        )
        self.assertEqual(wh_res.status, "dispatched")
        self.assertIsNotNone(wh_res.dispatch_receipt)
        self.assertEqual(wh_res.dispatch_receipt.result[0].status, "shadow_observed")

        # Single-shot `reconcile --once` MUST exit 1 when any PR is deferred_rate_limit,
        # while resident `serve` background poll stays healthy and adaptively paced!
        out_once = io.StringIO()
        with redirect_stdout(out_once):
            rc_once = github_app_cli.main(["reconcile", "--once", "--json"], reconciler=rec_rl)
        self.assertEqual(rc_once, 1)
        once_payload = json.loads(out_once.getvalue())
        self.assertTrue(
            any(
                pr["status"] == "deferred_rate_limit"
                for pr in once_payload["repositories"][0]["pr_results"]
            )
        )
        bg_status = github_app_cli.BackgroundPollStatus(clock=server_rl.clock)
        bg_err = io.StringIO()
        github_app_cli.run_background_poll_cycle(rec_rl, bg_status, err_stream=bg_err)
        self.assertTrue(bg_status.is_healthy)
        self.assertFalse(bg_status.is_degraded)
        self.assertGreater(rec_rl.recommended_poll_interval_seconds(120), 600)
        # Explicit owner-configured poll interval > 1800s MUST never be reduced!
        self.assertEqual(rec_rl.recommended_poll_interval_seconds(3600), 3600)

        # 3. Repeatedly failing PR under a tight budget (1 PR/sweep) records its attempt so
        #    unattempted healthy PR #2 runs next instead of being starved!
        server_fair = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        server_fair.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server_fair.set_pr("acme/widget", 2, head_sha=SHA_B, labels=("builder:codex",))
        server_fair.pr_error_status[("acme/widget", 1)] = 500
        server_fair.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        orig_fair_transport = server_fair.api_transport

        def tight_budget_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            resp = orig_fair_transport(method, url, headers, body, timeout)
            enriched = dict(resp.headers)
            enriched["x-ratelimit-limit"] = "5000"
            # Reserve 500 -> 508 leaves 8 usable reqs -> budget of 1 PR per sweep!
            enriched["x-ratelimit-remaining"] = "508"
            enriched["x-ratelimit-reset"] = str(int(server_fair.clock() + 1800))
            return RawHttpResponse(status=resp.status, headers=enriched, body=resp.body)

        cfg_fair = _make_config(profile_name="shadow", repos=("acme/widget",))
        prov_fair = InstallationTokenProvider(
            cfg_fair,
            transport=server_fair.auth_transport,
            signer=_dummy_signer,
            clock=server_fair.clock,
        )
        cli_fair = GitHubAppClient(
            prov_fair,
            transport=tight_budget_transport,
            clock=server_fair.clock,
            sleep=server_fair.clock.sleep,
        )
        rec_fair = Reconciler(cli_fair, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_fair.clock)

        # Sweep 1 attempts PR #1 (fails HTTP 500) and defers PR #2.
        fair1 = {r.pr_number: r.status for r in rec_fair.poll_once().repositories[0].pr_results}
        self.assertEqual(fair1, {1: "error", 2: "deferred_rate_limit"})

        # Sweep 2 MUST prioritize unattempted healthy PR #2 over previously failed PR #1!
        server_fair.clock.advance(10.0)
        fair2 = {r.pr_number: r.status for r in rec_fair.poll_once().repositories[0].pr_results}
        self.assertEqual(fair2, {2: "shadow_observed", 1: "deferred_rate_limit"})

        # Sweep 3 retries PR #1 once PR #2 has been attempted (never permanently skipped as fresh!).
        server_fair.clock.advance(10.0)
        fair3 = {r.pr_number: r.status for r in rec_fair.poll_once().repositories[0].pr_results}
        self.assertEqual(fair3[1], "error")

        # 4. Starvation-free round-robin under sustained tight budget (1 PR/sweep):
        #    2 pending PRs (#2, #3) + 1 overdue success PR (#1) MUST still reconcile PR #1 once
        #    its settled refresh TTL expires and it becomes the oldest due PR!
        server_rr = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        server_rr.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server_rr.set_pr("acme/widget", 2, head_sha=SHA_B, labels=("builder:codex",))
        server_rr.set_pr("acme/widget", 3, head_sha=SHA_C, labels=("builder:codex",))
        # PR #1 passes (success); PRs #2 and #3 remain pending (no audit pass yet).
        server_rr.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 7001,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        for sha in (SHA_B, SHA_C):
            server_rr.set_checks(
                "acme/widget",
                sha,
                [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
            )
        orig_rr_transport = server_rr.api_transport

        def rr_budget_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            resp = orig_rr_transport(method, url, headers, body, timeout)
            enriched = dict(resp.headers)
            enriched["x-ratelimit-limit"] = "5000"
            enriched["x-ratelimit-remaining"] = "508"  # Budget = 1 PR/sweep
            enriched["x-ratelimit-reset"] = str(int(server_rr.clock() + 1800))
            return RawHttpResponse(status=resp.status, headers=enriched, body=resp.body)

        cfg_rr = _make_config(profile_name="shadow", repos=("acme/widget",))
        prov_rr = InstallationTokenProvider(
            cfg_rr,
            transport=server_rr.auth_transport,
            signer=_dummy_signer,
            clock=server_rr.clock,
        )
        cli_rr = GitHubAppClient(
            prov_rr,
            transport=rr_budget_transport,
            clock=server_rr.clock,
            sleep=server_rr.clock.sleep,
        )
        rec_rr = Reconciler(
            cli_rr,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            clock=server_rr.clock,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        # Initial 3 sweeps evaluate PR #1 (success at t=0), PR #2 (pending at t=10), PR #3 (pending at t=20).
        r1 = {r.pr_number: r.status for r in rec_rr.poll_once().repositories[0].pr_results}
        self.assertEqual(r1[1], "shadow_observed")
        server_rr.clock.advance(10.0)
        r2 = {r.pr_number: r.status for r in rec_rr.poll_once().repositories[0].pr_results}
        self.assertEqual(r2[2], "shadow_observed")
        server_rr.clock.advance(10.0)
        r3 = {r.pr_number: r.status for r in rec_rr.poll_once().repositories[0].pr_results}
        self.assertEqual(r3[3], "shadow_observed")

        # Advance past PR #1's 300s settled TTL: PR #1 (last_ts=0) is now OLDER than pending
        # PR #2 (last_ts=10) and PR #3 (last_ts=20), so PR #1 MUST be reconciled next (zero starvation)!
        server_rr.clock.advance(301.0)
        r4 = {r.pr_number: r.status for r in rec_rr.poll_once().repositories[0].pr_results}
        self.assertEqual(
            r4,
            {1: "shadow_observed", 2: "deferred_rate_limit", 3: "deferred_rate_limit"},
        )

        # 5. Cross-repository round-robin fairness under sustained tight budget (1 PR/sweep):
        #    Two allowlisted repos (acme/repo-a, acme/repo-b) MUST rotate across sweeps so
        #    repo-a reconciles on Sweep 1 and repo-b reconciles on Sweep 2 (zero repo starvation)!
        server_multi = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        server_multi.set_pr("acme/repo-a", 1, head_sha=SHA_A, labels=("builder:codex",))
        server_multi.set_pr("acme/repo-b", 2, head_sha=SHA_B, labels=("builder:codex",))
        for repo_name, sha in (("acme/repo-a", SHA_A), ("acme/repo-b", SHA_B)):
            server_multi.set_checks(
                repo_name,
                sha,
                [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
            )
        orig_multi_transport = server_multi.api_transport

        def multi_budget_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            resp = orig_multi_transport(method, url, headers, body, timeout)
            enriched = dict(resp.headers)
            enriched["x-ratelimit-limit"] = "5000"
            enriched["x-ratelimit-remaining"] = "508"  # Budget = 1 PR across entire sweep
            enriched["x-ratelimit-reset"] = str(int(server_multi.clock() + 1800))
            return RawHttpResponse(status=resp.status, headers=enriched, body=resp.body)

        cfg_multi = _make_config(
            profile_name="shadow",
            repos=("acme/repo-a", "acme/repo-b"),
        )
        prov_multi = InstallationTokenProvider(
            cfg_multi,
            transport=server_multi.auth_transport,
            signer=_dummy_signer,
            clock=server_multi.clock,
        )
        cli_multi = GitHubAppClient(
            prov_multi,
            transport=multi_budget_transport,
            clock=server_multi.clock,
            sleep=server_multi.clock.sleep,
        )
        rec_multi = Reconciler(
            cli_multi, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_multi.clock
        )

        m_sweep1 = {
            repo_res.repo: repo_res.pr_results[0].status
            for repo_res in rec_multi.poll_once().repositories
        }
        self.assertEqual(
            m_sweep1,
            {"acme/repo-a": "shadow_observed", "acme/repo-b": "deferred_rate_limit"},
        )

        server_multi.clock.advance(10.0)
        m_sweep2 = {
            repo_res.repo: repo_res.pr_results[0].status
            for repo_res in rec_multi.poll_once().repositories
        }
        self.assertEqual(
            m_sweep2,
            {"acme/repo-b": "shadow_observed", "acme/repo-a": "deferred_rate_limit"},
        )

        # 6. Frequently force-pushed PR #1 MUST NOT starve overdue PR #2 under a 1-PR/sweep
        #    budget: even when PR #1 receives a brand-new head_sha + updated_at before every
        #    consecutive sweep, overdue PR #2 (older last_reconciled_at) reconciles next!
        server_churn = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        churn_sha_1 = f"{0xC101:040x}"
        churn_sha_2 = f"{0xC102:040x}"
        churn_sha_3 = f"{0xC103:040x}"
        churn_sha_4 = f"{0xC104:040x}"
        overdue_sha = f"{0xD200:040x}"
        server_churn.set_pr(
            "acme/widget",
            1,
            head_sha=churn_sha_1,
            labels=("builder:codex",),
            updated_at="2026-12-08T00:00:01Z",
        )
        server_churn.set_pr(
            "acme/widget",
            2,
            head_sha=overdue_sha,
            labels=("builder:codex",),
            updated_at="2026-12-08T00:00:01Z",
        )
        for sha in (churn_sha_1, churn_sha_2, churn_sha_3, churn_sha_4, overdue_sha):
            server_churn.set_checks(
                "acme/widget",
                sha,
                [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
            )
        orig_churn_transport = server_churn.api_transport

        def churn_budget_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            resp = orig_churn_transport(method, url, headers, body, timeout)
            enriched = dict(resp.headers)
            enriched["x-ratelimit-limit"] = "5000"
            enriched["x-ratelimit-remaining"] = "508"  # Budget = 1 PR/sweep
            enriched["x-ratelimit-reset"] = str(int(server_churn.clock() + 1800))
            return RawHttpResponse(status=resp.status, headers=enriched, body=resp.body)

        cfg_churn = _make_config(profile_name="shadow", repos=("acme/widget",))
        prov_churn = InstallationTokenProvider(
            cfg_churn,
            transport=server_churn.auth_transport,
            signer=_dummy_signer,
            clock=server_churn.clock,
        )
        cli_churn = GitHubAppClient(
            prov_churn,
            transport=churn_budget_transport,
            clock=server_churn.clock,
            sleep=server_churn.clock.sleep,
        )
        rec_churn = Reconciler(
            cli_churn, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server_churn.clock
        )

        # Sweep 1 (t=0): PR #1 reconciled, PR #2 deferred.
        c1 = {r.pr_number: r.status for r in rec_churn.poll_once().repositories[0].pr_results}
        self.assertEqual(c1, {1: "shadow_observed", 2: "deferred_rate_limit"})

        # Force-push PR #1 before Sweep 2 (t=10): never-evaluated PR #2 MUST run first!
        server_churn.clock.advance(10.0)
        server_churn.set_pr(
            "acme/widget",
            1,
            head_sha=churn_sha_2,
            labels=("builder:codex",),
            updated_at="2026-12-08T00:00:10Z",
        )
        c2 = {r.pr_number: r.status for r in rec_churn.poll_once().repositories[0].pr_results}
        self.assertEqual(c2, {2: "shadow_observed", 1: "deferred_rate_limit"})

        # Force-push PR #1 again before Sweep 3 (t=20): PR #1 (last_ts=0) is now older than PR #2 (last_ts=10).
        server_churn.clock.advance(10.0)
        server_churn.set_pr(
            "acme/widget",
            1,
            head_sha=churn_sha_3,
            labels=("builder:codex",),
            updated_at="2026-12-08T00:00:20Z",
        )
        c3 = {r.pr_number: r.status for r in rec_churn.poll_once().repositories[0].pr_results}
        self.assertEqual(c3, {1: "shadow_observed", 2: "deferred_rate_limit"})

        # Advance past TTL and force-push PR #1 YET AGAIN before Sweep 4 (t=330):
        # PR #2 (last_ts=10) is older than PR #1 (last_ts=20), so PR #2 MUST run despite PR #1's new HEAD!
        server_churn.clock.advance(310.0)
        server_churn.set_pr(
            "acme/widget",
            1,
            head_sha=churn_sha_4,
            labels=("builder:codex",),
            updated_at="2026-12-08T00:05:30Z",
        )
        c4 = {r.pr_number: r.status for r in rec_churn.poll_once().repositories[0].pr_results}
        self.assertEqual(c4, {2: "shadow_observed", 1: "deferred_rate_limit"})

    def test_poll_once_isolates_transient_token_exchange_502_while_revocation_still_halts(
        self,
    ) -> None:
        # 1. Transient HTTP 502 during installation-token exchange on repo 1 MUST be isolated as
        #    status="error" ("auth_unavailable") so repo 2 still reconciles once token exchange
        #    recovers (without halting the provider)!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr("acme/first", 1, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr("acme/second", 2, head_sha=SHA_B, labels=("builder:codex",))
        server.set_checks(
            "acme/second",
            SHA_B,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 972,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_B,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        auth_calls = {"n": 0}

        def flaky_repo_auth_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            auth_calls["n"] += 1
            if auth_calls["n"] == 1:
                return _json_response(502, {"message": "Bad Gateway"})
            return server.auth_transport(method, url, headers, body, timeout)

        config = _make_config(
            profile_name="active",
            repos=("acme/first", "acme/second"),
            app_slug="code-mower-app",
        )
        provider = InstallationTokenProvider(
            config,
            transport=flaky_repo_auth_transport,
            signer=_dummy_signer,
            clock=server.clock,
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            clock=server.clock,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )

        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        self.assertFalse(provider.is_halted)
        by_repo = {r.repo: r for r in sweep.repositories}
        self.assertEqual(by_repo["acme/first"].status, "error")
        self.assertEqual(by_repo["acme/first"].error, "auth_unavailable")
        self.assertEqual(by_repo["acme/second"].status, "reconciled")
        self.assertEqual(by_repo["acme/second"].pr_results[0].status, "published")
        self.assertEqual(by_repo["acme/second"].pr_results[0].verdict.state, "success")

        # 2. Transient token-exchange failure mid-sweep (between PR #1 and PR #2 in one repo)
        #    MUST isolate PR #1 as status="error" while PR #2 still reconciles!
        server_pr = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server_pr.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server_pr.set_pr("acme/widget", 2, head_sha=SHA_B, labels=("builder:codex",))
        for sha, cid in ((SHA_A, 981), (SHA_B, 982)):
            server_pr.set_checks(
                "acme/widget",
                sha,
                [
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    {
                        "id": cid,
                        "name": "code-mower/audit/claude",
                        "head_sha": sha,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "dedicated-reviewer-app"},
                    },
                ],
            )
        pr_auth_calls = {"n": 0}

        def flaky_pr_auth_transport(
            method: str,
            url: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout: float,
        ) -> RawHttpResponse:
            pr_auth_calls["n"] += 1
            if pr_auth_calls["n"] == 2:
                return _json_response(503, {"message": "Service Unavailable"})
            # Issue short-lived token (301s) on first call so advancing clock triggers refresh.
            return _token_response(
                expires_at=datetime.fromtimestamp(server_pr.clock() + 301, tz=timezone.utc),
                permissions=dict(server_pr.profile.required_permissions),
            )

        cfg_pr = _make_config(
            profile_name="active", repos=("acme/widget",), app_slug="code-mower-app"
        )
        prov_pr = InstallationTokenProvider(
            cfg_pr,
            transport=flaky_pr_auth_transport,
            signer=_dummy_signer,
            clock=server_pr.clock,
        )
        cli_pr = GitHubAppClient(
            prov_pr,
            transport=server_pr.api_transport,
            clock=server_pr.clock,
            sleep=server_pr.clock.sleep,
        )
        rec_pr = Reconciler(
            cli_pr,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            clock=server_pr.clock,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        orig_get_pr = rec_pr.client.get_pull_request
        advanced = {"done": False}

        def expire_token_before_pr1(repo: str, pr_number: int, **kw: Any) -> Any:
            if pr_number == 1 and not advanced["done"]:
                advanced["done"] = True
                # Advance past token refresh skew so PR #1 triggers token refresh #2 (HTTP 503).
                server_pr.clock.advance(50)
            return orig_get_pr(repo, pr_number, **kw)

        rec_pr.client.get_pull_request = expire_token_before_pr1  # type: ignore[method-assign]
        sweep_pr = rec_pr.poll_once()
        self.assertFalse(sweep_pr.halted)
        self.assertFalse(prov_pr.is_halted)
        by_pr = {item.pr_number: item for item in sweep_pr.repositories[0].pr_results}
        self.assertEqual(by_pr[1].status, "error")
        self.assertEqual(by_pr[1].error, "auth_unavailable")
        self.assertEqual(by_pr[2].status, "published")
        self.assertEqual(by_pr[2].verdict.state, "success")

        # 3. Permanent revocation (InstallationRevokedError) STILL halts the sweep immediately!
        rev_server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        rev_server.revoked = True
        rev_rec = self._make_reconciler(
            rev_server, profile_name="active", repos=("acme/first", "acme/second")
        )
        rev_sweep = rev_rec.poll_once()
        self.assertTrue(rev_sweep.halted)
        self.assertTrue(rev_rec.client.token_provider.is_halted)
        self.assertEqual(len(rev_sweep.repositories), 1)
        self.assertEqual(rev_sweep.repositories[0].status, "halted")

    def test_poll_once_force_refreshes_and_clears_stale_etag_consistently(self) -> None:
        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/widget", 1, head_sha=SHA_A, etag='W/"v1"')
        reconciler = self._make_reconciler(server, profile_name="shadow")

        # Initial sweep caches ETag W/"v1".
        sweep1 = reconciler.poll_once()
        self.assertEqual(sweep1.repositories[0].etag, 'W/"v1"')
        self.assertIn('W/"v1"', reconciler.checkpoint.etags.values())

        # Server advances to W/"v2"; forced sweep bypasses 304 and refreshes cached ETag to W/"v2".
        server.set_pr("acme/widget", 2, head_sha=SHA_B, etag='W/"v2"')
        sweep2 = reconciler.poll_once(force=True)
        self.assertFalse(sweep2.repositories[0].not_modified)
        self.assertEqual(sweep2.repositories[0].etag, 'W/"v2"')
        self.assertEqual(list(reconciler.checkpoint.etags.values()), ['W/"v2"'])

        # Subsequent normal sweep validates against fresh W/"v2" -> 304 Not Modified!
        sweep3 = reconciler.poll_once()
        self.assertTrue(sweep3.repositories[0].not_modified)
        self.assertEqual(sweep3.repositories[0].etag, 'W/"v2"')

        # Forced sweep returning no ETag clears any prior stale cached ETag.
        server.repo_etags["acme/widget"] = ""
        sweep4 = reconciler.poll_once(force=True)
        self.assertFalse(sweep4.repositories[0].not_modified)
        self.assertEqual(reconciler.checkpoint.etags, {})

    def test_checkpoint_evicts_closed_prs_and_enforces_bounded_retention(self) -> None:
        server = FakeGitHubServer(profile_name="shadow")
        server.set_pr("acme/widget", 1, head_sha=SHA_A, etag='W/"e1"')
        server.set_pr("acme/widget", 2, head_sha=SHA_B, etag='W/"e1"')
        server.set_pr("acme/widget", 3, head_sha=SHA_C, etag='W/"e1"')
        reconciler = self._make_reconciler(server, profile_name="shadow")

        # Initial sweep populates open_prs_by_repo, pr_heads, and last_verdicts for PRs #1..#3.
        reconciler.poll_once()
        self.assertEqual(reconciler.checkpoint.open_prs_by_repo["acme/widget"], [1, 2, 3])
        self.assertIn("acme/widget#1", reconciler.checkpoint.pr_heads)
        self.assertIn("acme/widget#1", reconciler.checkpoint.last_verdicts)
        self.assertIn("acme/widget#2", reconciler.checkpoint.pr_heads)
        self.assertIn("acme/widget#2", reconciler.checkpoint.last_verdicts)

        # 1. Direct reconcile_pr() observing PR #1 closed MUST evict it from all 3 maps!
        server.set_pr("acme/widget", 1, head_sha=SHA_A, state="closed", etag='W/"e2"')
        closed_res = reconciler.reconcile_pr("acme/widget", 1, source="webhook")
        self.assertEqual(closed_res.status, "pr_closed")
        self.assertEqual(reconciler.checkpoint.open_prs_by_repo["acme/widget"], [2, 3])
        self.assertNotIn("acme/widget#1", reconciler.checkpoint.pr_heads)
        self.assertNotIn("acme/widget#1", reconciler.checkpoint.last_verdicts)

        # 2. Full poll_once() sweep where PR #2 is no longer open MUST prune PR #2 from all maps!
        server.set_pr("acme/widget", 2, head_sha=SHA_B, state="closed", etag='W/"e3"')
        reconciler.poll_once()
        self.assertEqual(reconciler.checkpoint.open_prs_by_repo["acme/widget"], [3])
        self.assertNotIn("acme/widget#2", reconciler.checkpoint.pr_heads)
        self.assertNotIn("acme/widget#2", reconciler.checkpoint.last_verdicts)
        self.assertIn("acme/widget#3", reconciler.checkpoint.pr_heads)
        self.assertIn("acme/widget#3", reconciler.checkpoint.last_verdicts)

        # 3. Defense-in-depth bounded retention cap evicts oldest PR entries cleanly.
        bounded_server = FakeGitHubServer(profile_name="shadow")
        for idx in range(1, 6):
            bounded_server.set_pr("acme/widget", idx, head_sha=f"{idx:040x}")
        config = _make_config(profile_name="shadow", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config,
            transport=bounded_server.auth_transport,
            signer=_dummy_signer,
            clock=bounded_server.clock,
        )
        client = GitHubAppClient(
            provider,
            transport=bounded_server.api_transport,
            clock=bounded_server.clock,
            sleep=bounded_server.clock.sleep,
        )
        bounded_reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            clock=bounded_server.clock,
            max_checkpoint_pr_entries=3,
        )
        bounded_reconciler.poll_once()
        self.assertEqual(len(bounded_reconciler.checkpoint.pr_heads), 3)
        self.assertEqual(len(bounded_reconciler.checkpoint.last_verdicts), 3)
        # Oldest (#1, #2) evicted; newest (#3, #4, #5) retained.
        self.assertEqual(
            set(bounded_reconciler.checkpoint.pr_heads.keys()),
            {"acme/widget#3", "acme/widget#4", "acme/widget#5"},
        )

    def test_checkpoint_concurrent_reads_mutations_and_save_are_thread_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ckpt_path = Path(tmp) / "checkpoint.json"
            server = FakeGitHubServer(profile_name="shadow")
            for pr_num in range(1, 7):
                server.set_pr("acme/widget", pr_num, head_sha=f"{pr_num:040x}")
            config = _make_config(profile_name="shadow", repos=("acme/widget",))
            provider = InstallationTokenProvider(
                config,
                transport=server.auth_transport,
                signer=_dummy_signer,
                clock=server.clock,
            )
            client = GitHubAppClient(
                provider,
                transport=server.api_transport,
                clock=server.clock,
                sleep=server.clock.sleep,
            )
            reconciler = Reconciler(
                client,
                webhook_secret=WEBHOOK_HMAC_FIXTURE,
                checkpoint=ReconciliationCheckpoint(path=ckpt_path),
                clock=server.clock,
            )
            errors: list[BaseException] = []

            def poll_worker() -> None:
                try:
                    for _ in range(8):
                        reconciler.poll_once(force=True)
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            def toggle_worker() -> None:
                try:
                    for idx in range(25):
                        pr_id = (idx % 6) + 1
                        reconciler._remember_open_pr("acme/widget", pr_id)
                        reconciler._forget_open_pr("acme/widget", pr_id)
                        reconciler._remember_open_pr("acme/widget", pr_id)
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [
                threading.Thread(target=poll_worker),
                threading.Thread(target=toggle_worker),
                threading.Thread(target=toggle_worker),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10.0)

            self.assertEqual(errors, [])
            saved = json.loads(ckpt_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["schema"], "code_mower.githubAppCheckpoint.v1")


if __name__ == "__main__":
    unittest.main()
