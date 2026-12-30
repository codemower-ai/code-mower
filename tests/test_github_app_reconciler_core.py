"""Core reconciliation fixture tests for the GitHub App service."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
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
    _make_config,
)

from code_mower.github_app import (
    GATE_STATUS_CONTEXT,
    ChangedFileMetadata,
    DeliveryDeduplicator,
    EvaluationCoordinator,
    GitHubAppClient,
    InlineTaskDispatcher,
    InstallationTokenProvider,
    PermissionProfileError,
    PullRequestSnapshot,
    Reconciler,
    ReconciliationCheckpoint,
    ReconciliationTask,
    TaskDispatchError,
    default_metadata_gate_evaluator,
    extract_exact_head_audit_verdicts,
    has_exact_head_owner_approval,
    parse_webhook_event,
)


class ReconciliationCoreTests(ReconciliationTestCase):
    def test_duplicate_reordered_delayed_and_missing_webhooks_reconcile_via_polling(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            10,
            head_sha=SHA_B,
            labels=("builder:codex", "needs-claude-audit", "claude-audit-done"),
            etag='W/"etag-pr10-v1"',
        )
        server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_B, lane="claude")
        reconciler = self._make_reconciler(server, profile_name="active")

        # 1. Reordered / delayed webhook carrying STALE SHA_A after PR already moved to SHA_B.
        stale_body = json.dumps(
            {
                "action": "synchronize",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 10, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")
        res1 = reconciler.handle_webhook(
            self._signed_headers(stale_body, delivery_id="deliv-stale-1", event_type="pull_request"),
            stale_body,
        )
        self.assertEqual(res1.status, "dispatched")
        assert res1.dispatch_receipt is not None
        pr_res = res1.dispatch_receipt.result[0]
        self.assertTrue(pr_res.stale_expected_head)
        self.assertEqual(pr_res.head_sha, SHA_B)
        self.assertEqual(pr_res.status, "published")
        self.assertEqual(pr_res.verdict.state, "success")
        # Published ONLY to live SHA_B, NEVER to stale SHA_A!
        self.assertEqual(len(server.posted_statuses), 1)
        self.assertEqual(server.posted_statuses[0][1], SHA_B)

        # 2. Duplicate delivery of the exact same X-GitHub-Delivery is suppressed immediately.
        res_dup = reconciler.handle_webhook(
            self._signed_headers(stale_body, delivery_id="deliv-stale-1", event_type="pull_request"),
            stale_body,
        )
        self.assertEqual(res_dup.status, "duplicate_delivery")
        self.assertEqual(len(server.posted_statuses), 1)

        # 3. Missing webhook for PR #11 (no webhook ever arrives!) — polling sweep converges it!
        server.set_pr(
            "acme/widget",
            11,
            head_sha=SHA_C,
            labels=("builder:claude", "needs-codex-audit", "codex-audit-done"),
            etag='W/"etag-pr11-v2"',
        )
        server.set_checks(
            "acme/widget",
            SHA_C,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_C, lane="codex", verdict="PASS", pr_numbers=(11,))
        sweep1 = reconciler.poll_once()
        self.assertFalse(sweep1.halted)
        repo_res = sweep1.repositories[0]
        self.assertEqual(repo_res.status, "reconciled")
        by_pr = {item.pr_number: item for item in repo_res.pr_results}
        self.assertEqual(by_pr[10].status, "skipped_fresh")  # Freshness skip (already reconciled)!
        self.assertEqual(by_pr[11].status, "published")  # Missing webhook healed by poll!
        self.assertEqual(by_pr[11].verdict.state, "success")
        self.assertEqual(len(server.posted_statuses), 2)
        self.assertEqual(server.posted_statuses[1][1], SHA_C)

        # 4. Subsequent poll with unchanged ETag gets 304 Not Modified.
        sweep2 = reconciler.poll_once()
        self.assertTrue(sweep2.repositories[0].not_modified)
        self.assertEqual(sweep2.repositories[0].status, "not_modified")

    def test_fresh_state_latch_never_suppresses_same_head_reviewer_completion(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            22,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )

        first_pass_entered = threading.Event()
        release_first_pass = threading.Event()
        eval_calls = {"n": 0}

        def blocking_evaluator(snapshot: PullRequestSnapshot) -> Any:
            eval_calls["n"] += 1
            if eval_calls["n"] == 1:
                first_pass_entered.set()
                release_first_pass.wait(timeout=5.0)
            return default_metadata_gate_evaluator(
                snapshot, trusted_audit_app_slugs=("code-mower-app",)
            )

        config = _make_config(
            profile_name="active", repos=("acme/widget",), allow_actions_read=True
        )
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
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
            evaluator=blocking_evaluator,
            clock=server.clock,
        )

        body_event_1 = json.dumps(
            {
                "action": "opened",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 22, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")
        body_event_2 = json.dumps(
            {
                "action": "labeled",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 22, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")

        results: dict[str, Any] = {}

        def worker_1() -> None:
            results["first"] = reconciler.handle_webhook(
                self._signed_headers(body_event_1, delivery_id="deliv-1", event_type="pull_request"),
                body_event_1,
            )

        def worker_2() -> None:
            results["second"] = reconciler.handle_webhook(
                self._signed_headers(body_event_2, delivery_id="deliv-2", event_type="pull_request"),
                body_event_2,
            )

        t1 = threading.Thread(target=worker_1)
        t1.start()
        self.assertTrue(first_pass_entered.wait(timeout=5.0))

        # While pass 1 is in-flight for (101, 22, SHA_A), Claude finishes its exact-HEAD audit on SHA_A!
        server.set_pr(
            "acme/widget",
            22,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit", "claude-audit-done"),
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        t2 = threading.Thread(target=worker_2)
        t2.start()

        # Give thread 2 a moment to set the fresh-state latch before releasing pass 1.
        threading.Event().wait(0.05)
        release_first_pass.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        # Must have evaluated TWICE (pass 1 pending, latched fresh pass 2 success)!
        self.assertEqual(eval_calls["n"], 2)
        pr_res_1 = results["first"].dispatch_receipt.result[0]
        pr_res_2 = results["second"].dispatch_receipt.result[0]
        self.assertEqual(pr_res_1.evaluation_passes, 2)
        self.assertTrue(pr_res_2.coalesced)
        self.assertEqual(pr_res_1.verdict.state, "success")
        self.assertEqual(pr_res_2.verdict.state, "success")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

    def test_shadow_profile_observes_without_any_remote_mutations(self) -> None:
        server = FakeGitHubServer(profile_name="shadow", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            5,
            head_sha=SHA_A,
            labels=("builder:codex", "claude-audit-done"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        reconciler = self._make_reconciler(server, profile_name="shadow")
        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        pr_res = sweep.repositories[0].pr_results[0]
        self.assertEqual(pr_res.status, "shadow_observed")
        self.assertEqual(pr_res.verdict.state, "success")
        self.assertEqual(server.posted_statuses, [])

    def test_author_exclusion_and_ci_gate_in_default_evaluator(self) -> None:
        # Builder cannot satisfy its own independent review requirement.
        self_reviewed = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=1,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "codex-audit-done"),
            head_ref="feat/a",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            check_runs=({"name": "ci", "status": "completed", "conclusion": "success"},),
        )
        verdict = default_metadata_gate_evaluator(self_reviewed)
        self.assertEqual(verdict.state, "pending")
        self.assertEqual(verdict.reasons, ("independent_review_required",))

        # Failing CI blocks gate even with independent review done.
        failing_ci = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=2,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "claude-audit-done"),
            head_ref="feat/b",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            check_runs=({"name": "ci", "status": "completed", "conclusion": "failure"},),
        )
        verdict_ci = default_metadata_gate_evaluator(failing_ci)
        self.assertEqual(verdict_ci.state, "failure")
        self.assertEqual(verdict_ci.reasons, ("ci_failed",))

    def test_webhook_rejects_unallowlisted_repo_and_handles_installation_deleted(self) -> None:
        server = FakeGitHubServer(profile_name="active")
        reconciler = self._make_reconciler(server, profile_name="active", repos=("acme/widget",))

        other_body = json.dumps(
            {
                "action": "opened",
                "repository": {"id": 999, "full_name": "evil/other"},
                "pull_request": {"number": 1, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")
        res_other = reconciler.handle_webhook(
            self._signed_headers(other_body, delivery_id="deliv-other", event_type="pull_request"),
            other_body,
        )
        self.assertEqual(res_other.status, "repository_not_allowed")
        self.assertEqual(server.posted_statuses, [])

        # Installation deletion webhook immediately halts mutations.
        deleted_body = json.dumps(
            {
                "action": "deleted",
                "installation": {"id": 789012},
            }
        ).encode("utf-8")
        res_del = reconciler.handle_webhook(
            self._signed_headers(deleted_body, delivery_id="deliv-del", event_type="installation"),
            deleted_body,
        )
        self.assertEqual(res_del.status, "halted")
        self.assertIsNotNone(res_del.owner_action)
        self.assertTrue(reconciler.client.token_provider.is_halted)

    def test_optional_checkpoint_file_roundtrip_and_delivery_ttl(self) -> None:
        clock = FakeClock(1_770_000_000.0)
        dedupe = DeliveryDeduplicator(max_entries=2, ttl_seconds=60, clock=clock)
        self.assertFalse(dedupe.check_and_record("d1"))
        self.assertTrue(dedupe.check_and_record("d1"))
        clock.advance(61)
        self.assertFalse(dedupe.check_and_record("d1"))  # Expired after TTL

        with tempfile.TemporaryDirectory() as tmpdir:
            ckpt_path = Path(tmpdir) / "checkpoint.json"
            server = FakeGitHubServer(profile_name="shadow")
            server.set_pr("acme/widget", 3, head_sha=SHA_A, etag='W/"ckpt-v1"')
            ckpt = ReconciliationCheckpoint.load(ckpt_path)
            reconciler = self._make_reconciler(server, profile_name="shadow", checkpoint=ckpt)
            reconciler.poll_once()

            self.assertTrue(ckpt_path.is_file())
            reloaded = ReconciliationCheckpoint.load(ckpt_path)
            self.assertEqual(reloaded.pr_heads["acme/widget#3"], SHA_A)
            self.assertTrue(any(v == 'W/"ckpt-v1"' for v in reloaded.etags.values()))

    def test_evaluation_coordinator_serializes_without_deadlock(self) -> None:
        coord = EvaluationCoordinator()
        res, passes, coalesced = coord.run(("101", 1, SHA_A), lambda: "verdict")
        self.assertEqual(res, "verdict")
        self.assertEqual(passes, 1)
        self.assertFalse(coalesced)

    def test_labels_alone_and_stale_head_audit_never_produce_success(self) -> None:
        # 1. PR labels alone without exact-HEAD audit evidence MUST stay pending.
        label_only = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=10,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit", "claude-audit-done"),
            head_ref="feat/x",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=({"name": "ci", "status": "completed", "conclusion": "success"},),
        )
        verdict = default_metadata_gate_evaluator(label_only)
        self.assertEqual(verdict.state, "pending")
        self.assertEqual(verdict.reasons, ("audit_pending",))

        # 2. Trusted exact-HEAD check run for SHA_A passes SHA_A,
        #    but does NOT carry over when PR advances to SHA_B even if label remains!
        trusted_check_a = {
            "id": 100,
            "name": "code-mower/audit/claude",
            "head_sha": SHA_A,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-12-07T00:00:10Z",
            "completed_at": "2026-12-07T00:00:11Z",
            "app": {"slug": "code-mower-app"},
        }
        pass_a = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=10,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit", "claude-audit-done"),
            head_ref="feat/x",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=(
                {"name": "ci", "status": "completed", "conclusion": "success"},
                trusted_check_a,
            ),
        )
        self.assertEqual(
            default_metadata_gate_evaluator(
                pass_a, trusted_audit_app_slugs=("code-mower-app",)
            ).state,
            "success",
        )

        # After new commit SHA_B is pushed, stale SHA_A check run + untrusted SHA_B check run
        # + label MUST fail closed to pending.
        spoofed_check_b = {
            "id": 101,
            "name": "code-mower/audit/claude",
            "head_sha": SHA_B,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-12-07T00:01:10Z",
            "completed_at": "2026-12-07T00:01:11Z",
            "app": {"slug": "untrusted-app"},
        }
        pushed_b = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=10,
            head_sha=SHA_B,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit", "claude-audit-done"),
            head_ref="feat/x",
            base_ref="main",
            updated_at="2026-12-07T00:01:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=(
                {"name": "ci", "status": "completed", "conclusion": "success"},
                trusted_check_a,
                spoofed_check_b,
            ),
        )
        verdict_pushed_b = default_metadata_gate_evaluator(
            pushed_b, trusted_audit_app_slugs=("code-mower-app",)
        )
        self.assertEqual(verdict_pushed_b.state, "pending")
        self.assertEqual(verdict_pushed_b.reasons, ("audit_pending",))

        # 3. Self-audit exact-HEAD check run from the PR's own builder lane cannot pass gate.
        self_audit_b = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=10,
            head_sha=SHA_B,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex",),
            head_ref="feat/x",
            base_ref="main",
            updated_at="2026-12-07T00:01:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=(
                {"name": "ci", "status": "completed", "conclusion": "success"},
                {
                    "id": 102,
                    "name": "code-mower/audit/codex",
                    "head_sha": SHA_B,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "code-mower-app"},
                },
            ),
        )
        verdict_self_b = default_metadata_gate_evaluator(
            self_audit_b, trusted_audit_app_slugs=("code-mower-app",)
        )
        self.assertEqual(verdict_self_b.state, "pending")
        self.assertEqual(verdict_self_b.reasons, ("independent_review_required",))

    def test_audit_status_and_check_run_forgery_by_untrusted_or_author_is_rejected(self) -> None:
        # 1. By DEFAULT (empty trusted_audit_app_slugs=() and trusted_audit_creators=()),
        #    BOTH github-actions[bot] commit statuses AND github-actions check runs MUST BE
        #    REJECTED (blocking PR-branch workflow forgery!).
        for forged_default_status in (
            # PR-branch workflow running as github-actions[bot]
            {
                "context": "code-mower/audit/claude",
                "state": "success",
                "creator": {"login": "github-actions[bot]"},
            },
            # PR author forging their own audit status
            {
                "context": "code-mower/audit/claude",
                "state": "success",
                "creator": {"login": "dev"},
            },
            # Arbitrary write-access contributor forging an audit status
            {
                "context": "code-mower/audit/claude",
                "state": "success",
                "creator": {"login": "malicious-collaborator"},
            },
            # Missing creator and app metadata (unauthenticated)
            {
                "context": "code-mower/audit/claude",
                "state": "success",
            },
            # Untrusted app slug
            {
                "context": "code-mower/audit/claude",
                "state": "success",
                "app": {"slug": "rogue-status-app"},
            },
        ):
            snap = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=77,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="dev",
                labels=("builder:codex", "needs-claude-audit"),
                head_ref="feat/forge",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
                check_runs=({"name": "ci/unit", "status": "completed", "conclusion": "success"},),
                commit_statuses=(forged_default_status,),
            )
            verdict = default_metadata_gate_evaluator(snap)
            self.assertEqual(verdict.state, "pending")
            self.assertEqual(verdict.reasons, ("audit_pending",))

        # 2. Even if a caller misconfigures trusted_audit_creators to include the PR author,
        #    self-authored commit statuses are ALWAYS rejected!
        self_status_snap = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=77,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/forge",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=({"name": "ci/unit", "status": "completed", "conclusion": "success"},),
            commit_statuses=(
                {
                    "context": "code-mower/audit/claude",
                    "state": "success",
                    "creator": {"login": "dev"},
                },
            ),
        )
        verdict_self_status = default_metadata_gate_evaluator(
            self_status_snap,
            trusted_audit_creators=("dev", "dedicated-audit-bot[bot]"),
        )
        self.assertEqual(verdict_self_status.state, "pending")
        self.assertEqual(verdict_self_status.reasons, ("audit_pending",))

        # 3. By DEFAULT, github-actions check runs, untrusted app check runs, and missing-app
        #    check runs MUST ALL be rejected! Only explicit opt-in with a dedicated app passes.
        for forged_check in (
            {
                "id": 0,
                "name": "code-mower/audit/claude",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
                "app": {"slug": "github-actions"},
            },
            {
                "id": 1,
                "name": "code-mower/audit/claude",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
            },
            {
                "id": 2,
                "name": "code-mower/audit/claude",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
                "app": {"slug": "rogue-ci-app"},
            },
            {
                "id": 3,
                "name": "code-mower/audit/claude",
                "head_sha": SHA_A,
                "status": "completed",
                "conclusion": "success",
                "app": {"slug": "dedicated-audit-app"},
                "creator": {"login": "dev"},
            },
        ):
            snap = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=78,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="dev",
                labels=("builder:codex", "needs-claude-audit"),
                head_ref="feat/forge-check",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
                check_runs=(
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    forged_check,
                ),
            )
            verdict_default = default_metadata_gate_evaluator(snap)
            self.assertEqual((verdict_default.state, verdict_default.reasons), ("pending", ("audit_pending",)))
            verdict_optin = default_metadata_gate_evaluator(
                snap,
                trusted_audit_app_slugs=("dedicated-audit-app",),
                trusted_audit_creators=("dedicated-audit-bot[bot]",),
            )
            self.assertEqual((verdict_optin.state, verdict_optin.reasons), ("pending", ("audit_pending",)))

        # 4. With explicit opt-in for a dedicated non-github-actions app, untrusted forged check run
        #    arriving AFTER a trusted blocked check run cannot override it.
        trusted_blocked_with_spoof = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=79,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/spoof-override",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                # Trusted 'failure' by dedicated opt-in app MUST remain authoritative!
                {
                    "id": 10,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "failure",
                    "started_at": "2026-12-07T00:00:10Z",
                    "app": {"slug": "dedicated-audit-app"},
                },
                # Newer spoofed 'success' by untrusted app or PR author MUST be ignored!
                {
                    "id": 11,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-07T00:01:00Z",
                    "app": {"slug": "dedicated-audit-app"},
                    "creator": {"login": "dev"},
                },
            ),
        )
        verdict_spoof = default_metadata_gate_evaluator(
            trusted_blocked_with_spoof,
            trusted_audit_app_slugs=("dedicated-audit-app",),
            trusted_audit_creators=("dedicated-audit-bot[bot]",),
        )
        self.assertEqual((verdict_spoof.state, verdict_spoof.reasons), ("failure", ("audit_blocked",)))

    def test_audit_check_run_ordering_prefers_newer_in_progress_rerun_over_older_completed(
        self,
    ) -> None:
        # Explicit opt-in for a dedicated non-github-actions audit app:
        opt_in_apps = ("dedicated-audit-app",)
        # Older completed PASS run has completed_at set; newer in-progress rerun has
        # completed_at=None and later started_at -> MUST yield pending, NOT stale success!
        rerun_in_progress = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=19,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/rerun",
            base_ref="main",
            updated_at="2026-12-07T00:05:00Z",
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 100,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-07T00:00:00Z",
                    "completed_at": "2026-12-07T00:02:00Z",
                    "app": {"slug": "dedicated-audit-app"},
                },
                {
                    "id": 200,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "in_progress",
                    "conclusion": None,
                    "started_at": "2026-12-07T00:04:00Z",
                    "completed_at": None,
                    "app": {"slug": "dedicated-audit-app"},
                },
            ),
        )
        verdict_in_progress = default_metadata_gate_evaluator(
            rerun_in_progress, trusted_audit_app_slugs=opt_in_apps
        )
        self.assertEqual(verdict_in_progress.state, "pending")
        self.assertEqual(verdict_in_progress.reasons, ("audit_pending",))

        # Newly queued rerun with started_at=None and higher check-run ID also overrides stale PASS.
        rerun_queued = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=19,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/rerun",
            base_ref="main",
            updated_at="2026-12-07T00:05:00Z",
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 100,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-07T00:00:00Z",
                    "completed_at": "2026-12-07T00:02:00Z",
                    "app": {"slug": "dedicated-audit-app"},
                },
                {
                    "id": 250,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "queued",
                    "conclusion": None,
                    "started_at": None,
                    "completed_at": None,
                    "app": {"slug": "dedicated-audit-app"},
                },
            ),
        )
        verdict_queued = default_metadata_gate_evaluator(
            rerun_queued, trusted_audit_app_slugs=opt_in_apps
        )
        self.assertEqual(verdict_queued.state, "pending")
        self.assertEqual(verdict_queued.reasons, ("audit_pending",))

        # Once the newer rerun completes with success, the gate passes cleanly under opt-in.
        rerun_completed = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=19,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/rerun",
            base_ref="main",
            updated_at="2026-12-07T00:06:00Z",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 100,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "failure",
                    "started_at": "2026-12-07T00:00:00Z",
                    "completed_at": "2026-12-07T00:02:00Z",
                    "app": {"slug": "dedicated-audit-app"},
                },
                {
                    "id": 200,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-12-07T00:04:00Z",
                    "completed_at": "2026-12-07T00:06:00Z",
                    "app": {"slug": "dedicated-audit-app"},
                },
            ),
        )
        verdict_done = default_metadata_gate_evaluator(
            rerun_completed, trusted_audit_app_slugs=opt_in_apps
        )
        self.assertEqual(verdict_done.state, "success")

    def test_affirmative_ci_evidence_required_rejects_zero_ci_and_unknown_conclusions(
        self,
    ) -> None:
        audit_check = {
            "id": 880,
            "name": "code-mower/audit/claude",
            "head_sha": SHA_A,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-12-07T00:00:10Z",
            "app": {"slug": "code-mower-app"},
        }

        # 1. Zero non-gate/non-audit CI checks -> MUST stay pending even with trusted audit PASS!
        no_ci = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=88,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/no-ci",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            check_runs=(audit_check,),
            commit_statuses=(),
        )
        verdict_no_ci = default_metadata_gate_evaluator(
            no_ci, trusted_audit_app_slugs=("code-mower-app",)
        )
        self.assertEqual(verdict_no_ci.state, "pending")
        self.assertEqual(verdict_no_ci.reasons, ("ci_missing",))
        self.assertIn("affirmative CI", verdict_no_ci.description)

        # 2. Unknown/unrecognized conclusion (e.g. "stale" / "mystery") -> MUST stay pending!
        for unknown_conclusion in ("stale", "unrecognized_state", ""):
            unknown_ci = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=88,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="dev",
                labels=("builder:codex", "needs-claude-audit"),
                head_ref="feat/unknown-ci",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                check_runs=(
                    {
                        "name": "ci/unit",
                        "status": "completed",
                        "conclusion": unknown_conclusion,
                    },
                    audit_check,
                ),
            )
            verdict_unknown = default_metadata_gate_evaluator(
                unknown_ci, trusted_audit_app_slugs=("code-mower-app",)
            )
            self.assertEqual(verdict_unknown.state, "pending")
            self.assertEqual(verdict_unknown.reasons, ("ci_pending",))

        # 3. Affirmative passing conclusions ("success", "neutral", "skipped") pass cleanly!
        for ok_conclusion in ("success", "neutral", "skipped"):
            ok_ci = PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=88,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="dev",
                labels=("builder:codex", "needs-claude-audit"),
                head_ref="feat/ok-ci",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
                check_runs=(
                    {
                        "name": "ci/unit",
                        "status": "completed",
                        "conclusion": ok_conclusion,
                    },
                    audit_check,
                ),
            )
            self.assertEqual(
                default_metadata_gate_evaluator(
                    ok_ci, trusted_audit_app_slugs=("code-mower-app",)
                ).state,
                "success",
            )

    def test_changed_files_missing_protected_path_and_test_integrity_guardrails(self) -> None:
        audit_check = {
            "id": 910,
            "name": "code-mower/audit/claude",
            "head_sha": SHA_A,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-12-07T00:00:10Z",
            "app": {"slug": "code-mower-app"},
        }

        def _snap(
            changed_files: Any,
            *,
            owner_approved: bool = False,
        ) -> PullRequestSnapshot:
            return PullRequestSnapshot(
                repo="acme/widget",
                repo_id=101,
                pr_number=91,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="dev",
                labels=("builder:codex", "needs-claude-audit"),
                head_ref="feat/policy",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                default_branch="main",
                changed_files=changed_files,
                check_runs=(
                    {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                    audit_check,
                ),
                owner_approved=owner_approved,
            )

        # (a) Missing changed-file metadata -> fail closed pending (never success).
        missing_verdict = default_metadata_gate_evaluator(
            _snap(None), trusted_audit_app_slugs=("code-mower-app",)
        )
        self.assertEqual(missing_verdict.state, "pending")
        self.assertEqual(missing_verdict.reasons, ("policy_evidence_unavailable",))

        # (b) Protected path modified without owner approval -> fail closed pending.
        for protected_path in (
            ".github/workflows/ci.yml",
            ".github/CODEOWNERS",
            "CODEOWNERS",
            ".code-mower/config.yml",
        ):
            prot_verdict = default_metadata_gate_evaluator(
                _snap((ChangedFileMetadata(protected_path, "modified", 3, 1),)),
                trusted_audit_app_slugs=("code-mower-app",),
            )
            self.assertEqual(prot_verdict.state, "pending")
            self.assertEqual(prot_verdict.reasons, ("protected_path_owner_approval_required",))
            # With explicit owner approval -> passes cleanly.
            self.assertEqual(
                default_metadata_gate_evaluator(
                    _snap(
                        (ChangedFileMetadata(protected_path, "modified", 3, 1),),
                        owner_approved=True,
                    ),
                    trusted_audit_app_slugs=("code-mower-app",),
                ).state,
                "success",
            )

        # (c) Test-integrity guard: deleted or emptied test files fail closed without owner approval.
        for bad_test_file in (
            ChangedFileMetadata("tests/test_auth.py", "removed", 0, 45),
            ChangedFileMetadata("tests/test_auth.py", "modified", 0, 20),
            ChangedFileMetadata("src/auth_test.ts", "removed", 0, 12),
        ):
            ti_verdict = default_metadata_gate_evaluator(
                _snap((bad_test_file,)), trusted_audit_app_slugs=("code-mower-app",)
            )
            self.assertEqual(ti_verdict.state, "failure")
            self.assertEqual(ti_verdict.reasons, ("test_integrity_guard_triggered",))

        # Normal test modification (additions > 0) passes cleanly!
        ok_test_edit = default_metadata_gate_evaluator(
            _snap((ChangedFileMetadata("tests/test_auth.py", "modified", 10, 4),)),
            trusted_audit_app_slugs=("code-mower-app",),
        )
        self.assertEqual(ok_test_edit.state, "success")

        # (d) End-to-end through Reconciler (default fetch_files_metadata=True):
        #     protected workflow file in /pulls/{n}/files with patch stripped still withholds success.
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 92, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        server.files[("acme/widget", 92)] = [
            {
                "filename": ".github/workflows/release.yml",
                "status": "modified",
                "additions": 2,
                "deletions": 1,
                "patch": "@@ -1 +1 @@ SECRET PATCH MUST BE STRIPPED",
            }
        ]
        reconciler = self._make_reconciler(server, profile_name="active")
        res = reconciler.reconcile_pr("acme/widget", 92, source="poll")
        self.assertEqual(res.verdict.state, "pending")
        self.assertEqual(res.verdict.reasons, ("protected_path_owner_approval_required",))

    def test_commit_statuses_included_in_ci_verdict_latest_per_context(self) -> None:
        opt_in_apps = ("code-mower-app",)
        audit_check = {
            "id": 201,
            "name": "code-mower/audit/claude",
            "head_sha": SHA_A,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-12-07T00:00:10Z",
            "app": {"slug": "code-mower-app"},
        }
        # Failing CI commit status blocks gate even with passing check_runs + exact-HEAD audit.
        failing_status = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=2,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex",),
            head_ref="feat/b",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            check_runs=(
                {"name": "ci/gh", "status": "completed", "conclusion": "success"},
                audit_check,
            ),
            commit_statuses=(
                {"context": "code-mower/gate", "state": "failure"},
                {"context": "ci/buildkite", "state": "failure"},
            ),
        )
        verdict_fail = default_metadata_gate_evaluator(
            failing_status, trusted_audit_app_slugs=opt_in_apps
        )
        self.assertEqual(verdict_fail.state, "failure")
        self.assertEqual(verdict_fail.reasons, ("ci_failed",))

        # Pending CI commit status keeps gate pending.
        pending_status = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=2,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex",),
            head_ref="feat/b",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            check_runs=(audit_check,),
            commit_statuses=({"context": "ci/circle", "state": "pending"},),
        )
        verdict_pending = default_metadata_gate_evaluator(
            pending_status, trusted_audit_app_slugs=opt_in_apps
        )
        self.assertEqual(verdict_pending.state, "pending")
        self.assertEqual(verdict_pending.reasons, ("ci_pending",))

        # Newer success status supersedes older failure for same context; gate context ignored.
        recovered_status = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=2,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex",),
            head_ref="feat/b",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=(audit_check,),
            commit_statuses=(
                {"context": "code-mower/gate", "state": "failure"},
                {"context": "ci/buildkite", "state": "success"},
                {"context": "ci/buildkite", "state": "failure"},
            ),
        )
        verdict_ok = default_metadata_gate_evaluator(
            recovered_status, trusted_audit_app_slugs=opt_in_apps
        )
        self.assertEqual(verdict_ok.state, "success")

    def test_304_pr_listing_still_reconciles_open_prs_for_missed_ci_and_audit_webhooks(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            14,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
            etag='W/"etag-unchanged"',
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "in_progress", "conclusion": None}],
        )
        reconciler = self._make_reconciler(server, profile_name="active")

        # Sweep 1 (HTTP 200): PR #14 is pending on CI.
        sweep1 = reconciler.poll_once()
        self.assertEqual(sweep1.repositories[0].pr_results[0].verdict.state, "pending")

        # CI finishes AND Claude exact-HEAD audit passes WITHOUT bumping PR listing ETag
        # (simulating dropped CI & audit webhooks!).
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")

        # Sweep 2 receives HTTP 304 on /pulls, yet STILL reconciles cached open PR #14!
        sweep2 = reconciler.poll_once()
        repo2 = sweep2.repositories[0]
        self.assertTrue(repo2.not_modified)
        self.assertEqual(len(repo2.pr_results), 1)
        self.assertEqual(repo2.pr_results[0].status, "published")
        self.assertEqual(repo2.pr_results[0].verdict.state, "success")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

    def test_allowlisted_repo_404_halts_mutations_and_surfaces_owner_action(self) -> None:
        server = FakeGitHubServer(profile_name="active")
        server.repo_list_error_status["acme/widget"] = 404
        reconciler = self._make_reconciler(server, profile_name="active")

        sweep = reconciler.poll_once()
        self.assertTrue(sweep.halted)
        self.assertTrue(reconciler.client.token_provider.is_halted)
        self.assertIsNotNone(sweep.owner_action)
        self.assertEqual(sweep.owner_action.http_status, 404)
        self.assertEqual(sweep.owner_action.reason, "credentials_unavailable")
        self.assertEqual(sweep.repositories[0].status, "halted")

    def test_head_race_reacquires_lock_for_actual_fetched_snapshot_head(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 30, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_B, lane="claude", pr_numbers=(30,))

        acquired_keys: list[tuple[str, int, str]] = []

        class RecordingCoordinator(EvaluationCoordinator):
            def run(self, key: tuple[str, int, str], fn: Any) -> tuple[Any, int, bool]:
                acquired_keys.append(key)
                return super().run(key, fn)

        config = _make_config(
            profile_name="active", repos=("acme/widget",), allow_actions_read=True
        )
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        original_get_pr = client.get_pull_request
        calls = {"n": 0}

        def racing_get_pr(repo: str, pr_number: int, *, use_etag: bool = False) -> Any:
            calls["n"] += 1
            if calls["n"] == 2:
                # Push advances PR #30 from SHA_A to SHA_B right after initial fetch!
                server.set_pr("acme/widget", 30, head_sha=SHA_B, labels=("builder:codex",))
            return original_get_pr(repo, pr_number, use_etag=use_etag)

        client.get_pull_request = racing_get_pr  # type: ignore[method-assign]
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            coordinator=RecordingCoordinator(),
            clock=server.clock,
        )

        res = reconciler.reconcile_pr("acme/widget", 30, source="poll")
        self.assertEqual(res.status, "published")
        self.assertEqual(res.head_sha, SHA_B)
        # First lock was SHA_A (released on race), second lock was SHA_B (published).
        self.assertEqual(acquired_keys, [("101", 30, SHA_A), ("101", 30, SHA_B)])
        self.assertEqual(len(server.posted_statuses), 1)
        self.assertEqual(server.posted_statuses[0][1], SHA_B)

    def test_head_advance_during_changed_files_collection_discards_stale_snapshot_and_retries(
        self,
    ) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 31, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude", pr_numbers=(31,))
        server.add_attested_audit("acme/widget", SHA_B, lane="claude", pr_numbers=(31,))

        reconciler = self._make_reconciler(server, profile_name="active")
        orig_files = reconciler.client.list_pull_files_metadata
        files_calls = {"n": 0}

        def racing_files(repo: str, pr_number: int, **kw: Any) -> list[dict[str, Any]]:
            files_calls["n"] += 1
            if files_calls["n"] == 1:
                # Push advances PR #31 from SHA_A to SHA_B mid-snapshot during /pulls/31/files!
                server.set_pr("acme/widget", 31, head_sha=SHA_B, labels=("builder:codex",))
            return orig_files(repo, pr_number, **kw)

        reconciler.client.list_pull_files_metadata = racing_files  # type: ignore[method-assign]
        res = reconciler.reconcile_pr("acme/widget", 31, source="poll")
        self.assertEqual(res.status, "published")
        self.assertEqual(res.head_sha, SHA_B)
        self.assertEqual(res.verdict.state, "success")
        # Mixed-HEAD SHA_A snapshot was discarded; ONLY fresh SHA_B was published!
        self.assertEqual(len(server.posted_statuses), 1)
        self.assertEqual(server.posted_statuses[0][1], SHA_B)
        self.assertEqual(files_calls["n"], 2)

    def test_delivery_deduplicator_preserves_chronological_expiry_on_duplicate_hit(self) -> None:
        clock = FakeClock(1_000.0)
        dedupe = DeliveryDeduplicator(max_entries=10, ttl_seconds=60, clock=clock)
        self.assertFalse(dedupe.check_and_record("d1"))  # t=1000
        clock.advance(50)
        self.assertFalse(dedupe.check_and_record("d2"))  # t=1050
        clock.advance(5)
        self.assertTrue(dedupe.check_and_record("d1"))  # duplicate hit at t=1055
        clock.advance(6)  # t=1061 -> d1 (t=1000) MUST have expired, d2 (t=1050) still valid
        self.assertFalse(dedupe.check_and_record("d1"))
        self.assertTrue(dedupe.check_and_record("d2"))

    def test_poll_once_isolates_single_pr_api_error_without_starving_other_prs(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 40, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr("acme/widget", 41, head_sha=SHA_B, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_B, lane="claude")
        # PR #40 encounters a transient HTTP 500; PR #41 is healthy.
        server.pr_error_status[("acme/widget", 40)] = 500

        reconciler = self._make_reconciler(server, profile_name="active")
        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        by_pr = {item.pr_number: item for item in sweep.repositories[0].pr_results}
        self.assertEqual(by_pr[40].status, "error")
        self.assertEqual(by_pr[40].error, "HTTP 500")
        self.assertEqual(by_pr[41].status, "published")
        self.assertEqual(by_pr[41].verdict.state, "success")

    def test_failed_webhook_dispatch_does_not_suppress_redelivery(self) -> None:
        server = FakeGitHubServer(profile_name="active")
        attempts = {"n": 0}

        class FlakyDispatcher:
            def dispatch(self, task: ReconciliationTask) -> Any:
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise TaskDispatchError("temporary queue outage")
                return InlineTaskDispatcher(lambda _t: "ok").dispatch(task)

        config = _make_config(profile_name="active", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            dispatcher=FlakyDispatcher(),
            clock=server.clock,
        )

        body = json.dumps(
            {
                "action": "synchronize",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "pull_request": {"number": 50, "head": {"sha": SHA_A}},
            }
        ).encode("utf-8")
        headers = self._signed_headers(body, delivery_id="deliv-retry-1", event_type="pull_request")

        with self.assertRaises(TaskDispatchError):
            reconciler.handle_webhook(headers, body)

        # Redelivery of the exact same X-GitHub-Delivery MUST succeed instead of being dropped!
        retry_res = reconciler.handle_webhook(headers, body)
        self.assertEqual(retry_res.status, "dispatched")
        self.assertEqual(attempts["n"], 2)

    def test_reconciler_preserves_explicitly_supplied_empty_delivery_deduplicator(self) -> None:
        server = FakeGitHubServer(profile_name="shadow")
        custom_dedupe = DeliveryDeduplicator(max_entries=5, ttl_seconds=15, clock=server.clock)
        self.assertEqual(len(custom_dedupe), 0)  # Falsy when empty!

        config = _make_config(profile_name="shadow", repos=("acme/widget",))
        provider = InstallationTokenProvider(
            config, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock
        )
        client = GitHubAppClient(
            provider, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep
        )
        reconciler = Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            deduplicator=custom_dedupe,
            clock=server.clock,
        )
        self.assertIs(reconciler.deduplicator, custom_dedupe)

        # Verify the custom 15s TTL is actually honored (not default 86400s).
        payload = json.dumps({"zen": "custom ttl"}).encode("utf-8")
        headers = self._signed_headers(payload, delivery_id="d-custom-ttl", event_type="ping")
        self.assertEqual(reconciler.handle_webhook(headers, payload).status, "ping_ok")
        self.assertEqual(reconciler.handle_webhook(headers, payload).status, "duplicate_delivery")
        server.clock.advance(16)
        self.assertEqual(reconciler.handle_webhook(headers, payload).status, "ping_ok")

    def test_shared_head_open_prs_publish_order_independent_conservative_status(self) -> None:
        # Two open PRs share SHA_A: PR #1 passes independent exact-HEAD audit,
        # PR #2 is blocked. Regardless of evaluation order (1, 2) or (2, 1),
        # only ONE conservative status is published with identical state & description.
        published_by_order: list[dict[str, Any]] = []
        for reverse_order in (False, True):
            server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
            server.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
            server.set_pr(
                "acme/widget",
                2,
                head_sha=SHA_A,
                labels=("builder:codex", "claude-audit-blocked"),
            )
            server.set_checks(
                "acme/widget",
                SHA_A,
                [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
            )
            server.add_attested_audit("acme/widget", SHA_A, lane="claude")

            reconciler = self._make_reconciler(server, profile_name="active")
            if reverse_order:
                orig_list = reconciler.client.list_open_pulls

                def _reversed_list(
                    repo: str,
                    _orig: Any = orig_list,
                    **kw: Any,
                ) -> Any:
                    pulls, not_modified, etag = _orig(repo, **kw)
                    return list(reversed(pulls)), not_modified, etag

                reconciler.client.list_open_pulls = _reversed_list  # type: ignore[method-assign]

            sweep = reconciler.poll_once()
            self.assertFalse(sweep.halted)
            # Published ONCE for shared SHA_A (zero oscillation between PR #1 and PR #2!).
            self.assertEqual(len(server.posted_statuses), 1)
            posted_payload = server.posted_statuses[0][2]
            self.assertEqual(posted_payload["state"], "failure")
            self.assertIn("#1, #2", posted_payload["description"])
            published_by_order.append(posted_payload)

            # A direct webhook for passing PR #1 must STILL respect blocked peer PR #2!
            pr1_res = reconciler.reconcile_pr("acme/widget", 1, source="webhook")
            self.assertEqual(pr1_res.status, "skipped_unchanged")
            self.assertEqual(pr1_res.verdict.state, "failure")
            self.assertEqual(len(server.posted_statuses), 1)

        self.assertEqual(published_by_order[0], published_by_order[1])

    def test_concurrent_webhook_and_poll_serialize_on_shared_head_without_stale_publish(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr(
            "acme/widget",
            1,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_pr(
            "acme/widget",
            2,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )

        reconciler = self._make_reconciler(server, profile_name="active")
        poll_entered_eval = threading.Event()
        release_poll_eval = threading.Event()
        real_eval = reconciler._evaluator
        in_critical = {"count": 0, "max_concurrent": 0}
        guard = threading.Lock()
        first_hit = {"done": False}

        def gated_eval(snapshot: PullRequestSnapshot) -> Any:
            with guard:
                in_critical["count"] += 1
                in_critical["max_concurrent"] = max(
                    in_critical["max_concurrent"], in_critical["count"]
                )
                should_pause = not first_hit["done"]
                if should_pause:
                    first_hit["done"] = True
            try:
                if should_pause:
                    poll_entered_eval.set()
                    release_poll_eval.wait(timeout=5.0)
                return real_eval(snapshot)
            finally:
                with guard:
                    in_critical["count"] -= 1

        reconciler._evaluator = gated_eval  # type: ignore[method-assign]
        outcomes: dict[str, Any] = {}

        def run_poll() -> None:
            outcomes["poll"] = reconciler.poll_once()

        def run_webhook() -> None:
            # Webhook arrives for peer PR #2 sharing SHA_A while poll is inside PR #1!
            outcomes["webhook"] = reconciler.reconcile_pr("acme/widget", 2, source="webhook")

        t_poll = threading.Thread(target=run_poll)
        t_poll.start()
        self.assertTrue(poll_entered_eval.wait(timeout=5.0))

        # Audit finishes on SHA_A while poll holds the per-(repo, head_sha) coordination lock;
        # webhook thread starts and MUST serialize behind poll's evaluation + publish.
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        t_webhook = threading.Thread(target=run_webhook)
        t_webhook.start()
        threading.Event().wait(0.05)

        release_poll_eval.set()
        t_poll.join(timeout=5.0)
        t_webhook.join(timeout=5.0)

        # Mutual exclusion held across BOTH evaluation and publication on SHA_A!
        self.assertEqual(in_critical["max_concurrent"], 1)
        # Final status on GitHub MUST be fresh 'success' (never overwritten by stale 'pending').
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")
        self.assertEqual(outcomes["webhook"].verdict.state, "success")

    def test_shared_head_withholds_success_when_any_live_peer_fails_to_evaluate(self) -> None:
        # 1. Polling path: an existing 'success' status already stands on SHA_A; PR #2 shares
        #    SHA_A and hits HTTP 500 -> reconciler MUST invalidate the stale 'success' by
        #    publishing fail-closed 'error' (and NEVER publish 'success')!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr("acme/widget", 2, head_sha=SHA_A, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        # Pre-seed an existing stale 'success' status on SHA_A to prove invalidation!
        server.statuses[("acme/widget", SHA_A)] = [
            {
                "context": GATE_STATUS_CONTEXT,
                "state": "success",
                "description": "Prior single-PR success",
            }
        ]
        server.pr_error_status[("acme/widget", 2)] = 500

        reconciler = self._make_reconciler(server, profile_name="active")
        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        self.assertEqual(len(server.posted_statuses), 1)
        self.assertEqual(server.posted_statuses[0][2]["state"], "error")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "error")
        by_pr = {item.pr_number: item for item in sweep.repositories[0].pr_results}
        self.assertEqual(by_pr[1].status, "error")
        self.assertIn("shared_head_peer_incomplete", by_pr[1].verdict.reasons)
        self.assertEqual(by_pr[2].status, "error")

        # 2. Webhook path on a BRAND-NEW empty-checkpoint reconciler: live peer discovery
        #    MUST find PR #2 without relying on cached checkpoint entries and keep 'error'!
        fresh_reconciler = self._make_reconciler(server, profile_name="active")
        self.assertEqual(fresh_reconciler.checkpoint.open_prs_by_repo, {})
        webhook_err = fresh_reconciler.reconcile_pr("acme/widget", 1, source="webhook")
        self.assertEqual(webhook_err.status, "error")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "error")
        # Idempotent publish skipped duplicate 'error' post; ZERO 'success' ever posted!
        self.assertTrue(all(p[2]["state"] != "success" for p in server.posted_statuses))

        # 3. Once PR #2 recovers as BLOCKED, a fresh empty-checkpoint webhook for passing PR #1
        #    MUST discover PR #2 live and publish 'failure' (never 'success')!
        server.pr_error_status.pop(("acme/widget", 2))
        server.set_pr(
            "acme/widget",
            2,
            head_sha=SHA_A,
            labels=("builder:codex", "claude-audit-blocked"),
        )
        cold_reconciler = self._make_reconciler(server, profile_name="active")
        self.assertEqual(cold_reconciler.checkpoint.open_prs_by_repo, {})
        webhook_blocked = cold_reconciler.reconcile_pr("acme/widget", 1, source="webhook")
        self.assertEqual(webhook_blocked.status, "published")
        self.assertEqual(webhook_blocked.verdict.state, "failure")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "failure")

    def test_head_coordination_lock_reclaims_finished_entries(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        server.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr("acme/widget", 2, head_sha=SHA_B, labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.set_checks(
            "acme/widget",
            SHA_B,
            [{"name": "ci/unit", "status": "completed", "conclusion": "success"}],
        )
        server.add_attested_audit("acme/widget", SHA_A, lane="claude")
        server.add_attested_audit("acme/widget", SHA_B, lane="claude")
        reconciler = self._make_reconciler(server, profile_name="active")

        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        self.assertEqual(reconciler._head_locks, {})

        # Concurrent contention + exception inside lock MUST still reclaim entry to 0.
        entered = threading.Event()
        release = threading.Event()

        def holder() -> None:
            with reconciler._head_coordination_lock("acme/widget", SHA_A):
                entered.set()
                release.wait(timeout=5.0)

        def waiter_that_raises() -> None:
            with reconciler._head_coordination_lock("acme/widget", SHA_A):
                raise RuntimeError("boom inside lock")

        t1 = threading.Thread(target=holder)
        t1.start()
        self.assertTrue(entered.wait(timeout=5.0))
        caught: list[Exception] = []

        def run_waiter() -> None:
            try:
                waiter_that_raises()
            except RuntimeError as exc:
                caught.append(exc)

        t2 = threading.Thread(target=run_waiter)
        t2.start()
        threading.Event().wait(0.03)
        self.assertEqual(len(reconciler._head_locks), 1)
        release.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertEqual(len(caught), 1)
        self.assertEqual(reconciler._head_locks, {})

    def test_actions_read_disabled_blocks_actions_api_and_restricts_when_enabled(
        self,
    ) -> None:
        # 1. By default (actions_read_enabled=False), GET /actions/runs/{id} MUST be
        #    blocked at _validate_request_policy() with PermissionProfileError!
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.workflow_runs[("acme/widget", 9700)] = {
            "id": 9700,
            "path": ".github/workflows/ci.yml",
            "status": "completed",
            "conclusion": "success",
            "repository": {"id": 101, "full_name": "acme/widget"},
        }
        reconciler_off = self._make_reconciler(
            server, profile_name="active", allow_actions_read=False
        )
        self.assertFalse(reconciler_off.client.actions_read_enabled)
        self.assertFalse(hasattr(reconciler_off.client, "list_workflow_run_jobs"))
        self.assertFalse(hasattr(reconciler_off.client, "get_publication_workflow_run"))
        with self.assertRaises(PermissionProfileError):
            reconciler_off.client.request("GET", "/repos/acme/widget/actions/runs/9700")
        with self.assertRaises(PermissionProfileError):
            reconciler_off.client.request("GET", "/repos/acme/widget/actions/runs/9700/jobs")
        with self.assertRaises(PermissionProfileError):
            reconciler_off.client.get_workflow_run("acme/widget", 9700)

        # 2. Enabling actions_read_enabled=True allows ONLY GET /actions/runs/{id}
        #    (for CI housekeeping workflow verification) and blocks /jobs and other /actions/* paths!
        server.allow_actions_read = True
        reconciler_on = self._make_reconciler(
            server, profile_name="active", allow_actions_read=True
        )
        self.assertTrue(reconciler_on.client.actions_read_enabled)
        self.assertEqual(reconciler_on.client.get_workflow_run("acme/widget", 9700)["id"], 9700)
        with self.assertRaises(PermissionProfileError):
            reconciler_on.client.request("GET", "/repos/acme/widget/actions/runs/9700/jobs")
        with self.assertRaises(PermissionProfileError):
            reconciler_on.client.request("GET", "/repos/acme/widget/actions/workflows")
        with self.assertRaises(PermissionProfileError):
            reconciler_on.client.request("GET", "/repos/acme/widget/actions/secrets")
        with self.assertRaises(PermissionProfileError):
            reconciler_on.client.request("POST", "/repos/acme/widget/actions/runs/9700/rerun")

    def test_github_actions_is_explicitly_forbidden_in_trusted_audit_allowlists(self) -> None:
        snap = PullRequestSnapshot(
            repo="acme/widget",
            repo_id=101,
            pr_number=71,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="dev",
            labels=("builder:codex", "needs-claude-audit"),
            head_ref="feat/reviewer-app",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            default_branch="main",
            changed_files=(ChangedFileMetadata("src/app.py", "modified", 5, 2),),
            check_runs=(
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 42,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ),
            actions_read_enabled=False,
        )

        # Attempting to allowlist github-actions / github-actions[bot] MUST raise ValueError!
        for bad_slug in ("github-actions", "GitHub-Actions", "github-actions[bot]"):
            with self.assertRaises(ValueError):
                extract_exact_head_audit_verdicts(snap, trusted_audit_app_slugs=(bad_slug,))
            with self.assertRaises(ValueError):
                default_metadata_gate_evaluator(snap, trusted_audit_app_slugs=(bad_slug,))
        for bad_creator in ("github-actions[bot]", "GitHub-Actions[bot]", "github-actions"):
            with self.assertRaises(ValueError):
                extract_exact_head_audit_verdicts(snap, trusted_audit_creators=(bad_creator,))
            with self.assertRaises(ValueError):
                default_metadata_gate_evaluator(snap, trusted_audit_creators=(bad_creator,))

        # Dedicated non-github-actions reviewer App passes cleanly with actions_read_enabled=False
        # (strict minimal 4-permission profile, zero actions permission required)!
        verdict = default_metadata_gate_evaluator(
            snap,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        self.assertEqual(verdict.state, "success")

    def test_exact_head_owner_review_approval_semantics_and_protected_path_unblock(self) -> None:
        # 1. Direct unit checks for has_exact_head_owner_approval():
        self.assertFalse(
            has_exact_head_owner_approval(
                [{"id": 1, "user": {"login": "alice"}, "state": "APPROVED", "commit_id": SHA_A}],
                head_sha=SHA_A,
                owner_logins=(),
            )
        )
        # Non-owner approval ignored.
        self.assertFalse(
            has_exact_head_owner_approval(
                [{"id": 1, "user": {"login": "bob"}, "state": "APPROVED", "commit_id": SHA_A}],
                head_sha=SHA_A,
                owner_logins=("alice",),
            )
        )
        # Stale-SHA approval ignored.
        self.assertFalse(
            has_exact_head_owner_approval(
                [{"id": 1, "user": {"login": "alice"}, "state": "APPROVED", "commit_id": SHA_B}],
                head_sha=SHA_A,
                owner_logins=("alice",),
            )
        )
        # Exact-HEAD approval succeeds (case-insensitive login), and later COMMENTED keeps it.
        self.assertTrue(
            has_exact_head_owner_approval(
                [
                    {
                        "id": 1,
                        "user": {"login": "Alice"},
                        "state": "APPROVED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:00:00Z",
                    },
                    {
                        "id": 2,
                        "user": {"login": "Alice"},
                        "state": "COMMENTED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:05:00Z",
                    },
                ],
                head_sha=SHA_A,
                owner_logins=("alice",),
            )
        )
        # Subsequent CHANGES_REQUESTED revokes prior approval!
        self.assertFalse(
            has_exact_head_owner_approval(
                [
                    {
                        "id": 1,
                        "user": {"login": "alice"},
                        "state": "APPROVED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:00:00Z",
                    },
                    {
                        "id": 2,
                        "user": {"login": "alice"},
                        "state": "CHANGES_REQUESTED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:10:00Z",
                    },
                ],
                head_sha=SHA_A,
                owner_logins=("alice",),
            )
        )
        # Subsequent DISMISSED revokes prior approval!
        self.assertFalse(
            has_exact_head_owner_approval(
                [
                    {
                        "id": 1,
                        "user": {"login": "alice"},
                        "state": "APPROVED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:00:00Z",
                    },
                    {
                        "id": 2,
                        "user": {"login": "alice"},
                        "state": "DISMISSED",
                        "commit_id": SHA_A,
                        "submitted_at": "2026-12-07T01:10:00Z",
                    },
                ],
                head_sha=SHA_A,
                owner_logins=("alice",),
            )
        )

        # 2. End-to-end through Reconciler with dedicated reviewer App (strict minimal 4-permission
        #    profile, actions_read_enabled=False) on a protected-path PR:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr(
            "acme/widget",
            72,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 720,
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "dedicated-reviewer-app"},
                },
            ],
        )
        server.files[("acme/widget", 72)] = [
            {
                "filename": ".github/workflows/ci.yml",
                "status": "modified",
                "additions": 4,
                "deletions": 1,
            }
        ]
        reconciler = self._make_reconciler(
            server,
            profile_name="active",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
            owner_logins=("repo-owner",),
        )

        # Without owner approval -> protected path stays pending.
        res_unapproved = reconciler.reconcile_pr("acme/widget", 72, source="poll")
        self.assertEqual(res_unapproved.verdict.state, "pending")
        self.assertEqual(
            res_unapproved.verdict.reasons, ("protected_path_owner_approval_required",)
        )

        # Non-owner approval + stale-SHA owner approval -> still pending!
        server.reviews[("acme/widget", 72)] = [
            {
                "id": 10,
                "user": {"login": "random-reviewer"},
                "state": "APPROVED",
                "commit_id": SHA_A,
                "submitted_at": "2026-12-07T01:00:00Z",
            },
            {
                "id": 11,
                "user": {"login": "repo-owner"},
                "state": "APPROVED",
                "commit_id": SHA_B,
                "submitted_at": "2026-12-07T01:05:00Z",
            },
        ]
        res_stale = reconciler.reconcile_pr("acme/widget", 72, source="poll")
        self.assertEqual(res_stale.verdict.state, "pending")
        self.assertEqual(res_stale.verdict.reasons, ("protected_path_owner_approval_required",))

        # Exact-HEAD owner APPROVED review unblocks protected-path edit -> success!
        server.reviews[("acme/widget", 72)].append(
            {
                "id": 12,
                "user": {"login": "repo-owner"},
                "state": "APPROVED",
                "commit_id": SHA_A,
                "submitted_at": "2026-12-07T01:10:00Z",
            }
        )
        res_approved = reconciler.reconcile_pr("acme/widget", 72, source="poll")
        self.assertEqual(res_approved.status, "published")
        self.assertEqual(res_approved.verdict.state, "success")
        self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "success")

        # Subsequent owner CHANGES_REQUESTED revokes approval -> pending again!
        server.reviews[("acme/widget", 72)].append(
            {
                "id": 13,
                "user": {"login": "repo-owner"},
                "state": "CHANGES_REQUESTED",
                "commit_id": SHA_A,
                "submitted_at": "2026-12-07T01:20:00Z",
            }
        )
        res_revoked = reconciler.reconcile_pr("acme/widget", 72, source="poll")
        self.assertEqual(res_revoked.status, "published")
        self.assertEqual(res_revoked.verdict.state, "pending")
        self.assertEqual(res_revoked.verdict.reasons, ("protected_path_owner_approval_required",))

    def test_changed_file_metadata_completeness_fails_closed_on_truncation_or_mismatch(
        self,
    ) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=False)
        server.set_pr(
            "acme/widget",
            74,
            head_sha=SHA_A,
            labels=("builder:codex", "needs-claude-audit"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 740,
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

        # 1. Exact count match (including 0 files when empty) passes cleanly!
        server.files[("acme/widget", 74)] = []
        server.prs[("acme/widget", 74)]["changed_files"] = 0
        res_empty = reconciler.reconcile_pr("acme/widget", 74, source="poll")
        self.assertEqual(res_empty.verdict.state, "success")

        server.files[("acme/widget", 74)] = [
            {"filename": "src/a.py", "status": "modified", "additions": 1, "deletions": 0},
            {"filename": "src/b.py", "status": "modified", "additions": 2, "deletions": 1},
        ]
        server.prs[("acme/widget", 74)]["changed_files"] = 2
        res_exact = reconciler.reconcile_pr("acme/widget", 74, source="poll")
        self.assertEqual(res_exact.verdict.state, "success")

        # 2. Declared count exceeds returned files (including >3,000 GitHub cap), missing count,
        #    or non-int/bool changed_files MUST fail closed to pending!
        for bad_declared in (3, 3050, None, True, -1, "2"):
            server.prs[("acme/widget", 74)]["changed_files"] = bad_declared
            res_incomplete = reconciler.reconcile_pr("acme/widget", 74, source="poll")
            self.assertEqual(res_incomplete.verdict.state, "pending")
            self.assertEqual(
                res_incomplete.verdict.reasons, ("changed_file_metadata_incomplete",)
            )
            self.assertEqual(server.statuses[("acme/widget", SHA_A)][0]["state"], "pending")

    def test_commit_level_webhooks_reconcile_all_matching_open_prs_not_just_first(self) -> None:
        # Shadow mode with 2 open PRs (#81, #82) and 1 closed PR (#80) all referencing SHA_A.
        # Even if check_run/check_suite/workflow_run lists closed #80 first or multiple PRs,
        # routing by head_sha (pr_number=None) MUST reconcile ALL open PRs at SHA_A!
        server = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        server.set_pr("acme/widget", 80, head_sha=SHA_A, state="closed", labels=("builder:codex",))
        server.set_pr("acme/widget", 81, head_sha=SHA_A, state="open", labels=("builder:codex",))
        server.set_pr("acme/widget", 82, head_sha=SHA_A, state="open", labels=("builder:codex",))
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 810,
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
            profile_name="shadow",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )

        for idx, event_type in enumerate(("check_run", "check_suite", "workflow_run"), start=1):
            payload_bytes = json.dumps(
                {
                    "action": "completed",
                    "repository": {"id": 101, "full_name": "acme/widget"},
                    event_type: {
                        "head_sha": SHA_A,
                        "pull_requests": [{"number": 80}, {"number": 81}, {"number": 82}],
                    },
                }
            ).encode("utf-8")
            headers = self._signed_headers(
                payload_bytes,
                delivery_id=f"deliv-commit-evt-{idx}",
                event_type=event_type,
            )
            parsed = parse_webhook_event(headers, payload_bytes, secret=WEBHOOK_HMAC_FIXTURE)
            self.assertIsNone(parsed.pr_number)
            self.assertEqual(parsed.head_sha, SHA_A)

            outcome = reconciler.handle_webhook(headers, payload_bytes)
            self.assertEqual(outcome.status, "dispatched")
            self.assertIsNotNone(outcome.dispatch_receipt)
            reconciled_prs = sorted(
                item.pr_number for item in outcome.dispatch_receipt.result
            )
            self.assertEqual(reconciled_prs, [81, 82])
            self.assertTrue(
                all(item.verdict.state == "success" for item in outcome.dispatch_receipt.result)
            )

        # Fallback when head_sha is absent: single PR falls back cleanly; ambiguous multi-PR ignored.
        no_sha_single = json.dumps(
            {
                "action": "completed",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "check_run": {"pull_requests": [{"number": 81}]},
            }
        ).encode("utf-8")
        ev_single = parse_webhook_event(
            self._signed_headers(no_sha_single, delivery_id="d-nosha-1", event_type="check_run"),
            no_sha_single,
            secret=WEBHOOK_HMAC_FIXTURE,
        )
        self.assertEqual(ev_single.pr_number, 81)
        self.assertIsNone(ev_single.head_sha)

        no_sha_multi = json.dumps(
            {
                "action": "completed",
                "repository": {"id": 101, "full_name": "acme/widget"},
                "check_run": {"pull_requests": [{"number": 81}, {"number": 82}]},
            }
        ).encode("utf-8")
        ev_multi = parse_webhook_event(
            self._signed_headers(no_sha_multi, delivery_id="d-nosha-2", event_type="check_run"),
            no_sha_multi,
            secret=WEBHOOK_HMAC_FIXTURE,
        )
        self.assertIsNone(ev_multi.pr_number)
        self.assertIsNone(ev_multi.head_sha)

    def test_shadow_profile_aggregates_shared_head_verdicts_without_mutations(self) -> None:
        # Two open PRs share SHA_A: PR #1 passes, PR #2 is blocked.
        # Shadow profile MUST produce the exact same conservative aggregated verdict ('failure')
        # as active mode while issuing ZERO commit-status POST writes!
        server = FakeGitHubServer(profile_name="shadow", allow_actions_read=False)
        server.set_pr("acme/widget", 1, head_sha=SHA_A, labels=("builder:codex",))
        server.set_pr(
            "acme/widget",
            2,
            head_sha=SHA_A,
            labels=("builder:codex", "claude-audit-blocked"),
        )
        server.set_checks(
            "acme/widget",
            SHA_A,
            [
                {"name": "ci/unit", "status": "completed", "conclusion": "success"},
                {
                    "id": 901,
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
            profile_name="shadow",
            allow_actions_read=False,
            trusted_audit_app_slugs=("dedicated-reviewer-app",),
        )
        sweep = reconciler.poll_once()
        self.assertFalse(sweep.halted)
        self.assertEqual(server.posted_statuses, [])
        by_pr = {item.pr_number: item for item in sweep.repositories[0].pr_results}
        self.assertEqual(by_pr[1].status, "shadow_observed")
        self.assertEqual(by_pr[1].verdict.state, "failure")
        self.assertIn("shared_head_aggregated", by_pr[1].verdict.reasons)
        self.assertEqual(by_pr[2].status, "shadow_observed")
        self.assertEqual(by_pr[2].verdict.state, "failure")

    def test_gate_evaluator_module_exports_identity_parity_with_reconciler(self) -> None:
        from code_mower.github_app import gate_evaluator, models, reconciler, runtime

        exported = (
            "AUDIT_STATUS_PREFIX", "DEFAULT_TRUSTED_AUDIT_APP_SLUGS",
            "DEFAULT_TRUSTED_AUDIT_CREATORS", "FORBIDDEN_TRUSTED_AUDIT_APP_SLUGS", "FORBIDDEN_TRUSTED_AUDIT_CREATORS",
            "RECOGNIZED_BUILDER_LANES", "NON_TERMINAL_CHECK_STATUSES", "PASSING_CHECK_CONCLUSIONS",
            "FAILING_CHECK_CONCLUSIONS", "_OWNER_HOLD_LABELS", "_INTERNAL_HOUSEKEEPING_CHECK_RE",
            "_INTERNAL_HOUSEKEEPING_WORKFLOW_RE", "_PULL_REQUEST_HOUSEKEEPING_WORKFLOW_RE", "_ACTIONS_RUN_URL_RE",
            "_extract_actions_run_id", "_is_internal_code_mower_check", "_has_external_bot_label",
            "_resolve_builder_vendor", "_verified_external_bot_pr_author", "_verified_external_bot_commit_author",
            "_has_recognized_agent_builder_provenance", "_builder_vendors", "_build_canonical_lane_aliases",
            "_AUDIT_LANE_ALIASES", "_CANONICAL_LANE_SUFFIXES", "_normalize_audit_product_lane",
            "_normalize_audit_lane", "_merge_lane_state",
            "_is_trusted_audit_check_run",
            "validate_trusted_audit_identities",
            "_DECISIVE_REVIEW_STATES", "has_exact_head_owner_approval",
            "_has_owner_changes_requested", "_allow_solo_org",
            "has_exact_head_owner_gate_override", "_snapshot_changed_paths",
            "_pr_size_guardrail",
            "extract_exact_head_audit_verdicts", "_evaluate_optional_auto_approve",
            "_compute_p2_cap_context", "_count_p2_rounds_for_telemetry",
            "_evaluate_p2_cap_override",
            "default_metadata_gate_evaluator", "_evaluate_metadata_gate_core",
        )
        for name in exported:
            self.assertIs(getattr(reconciler, name), getattr(gate_evaluator, name), name)
        import typing

        for model_name in (
            "PrReconcileResult", "WebhookHandleResult", "RepoPollResult", "PollSweepReport", "_HeadMoved",
        ):
            cls = getattr(models, model_name)
            self.assertIs(getattr(reconciler, model_name), cls, model_name)
            self.assertIsInstance(typing.get_type_hints(cls), dict, model_name)
        for rt_name in (
            "ReconcilerRuntime",
            "_RefCountedLock",
            "MAX_HEAD_RACE_RETRIES",
            "_FATAL_AUTH_ERRORS",
            "_transient_error_label",
        ):
            self.assertIs(getattr(reconciler, rt_name), getattr(runtime, rt_name), rt_name)
        from code_mower.github_app import audit_dispatch, gate_decisions, poller, snapshot_builder, steward

        for snap_name in (
            "_MAX_PUBLICATION_RUNS_PER_PR",
            "_MAX_WORKFLOW_META_CACHE_ENTRIES",
            "_WORKFLOW_META_404_TTL_SECONDS",
            "GITHUB_PULL_FILES_API_CAP",
            "_pr_metadata_fingerprint",
        ):
            self.assertIs(getattr(reconciler, snap_name), getattr(snapshot_builder, snap_name), snap_name)
        for snap_fn in (
            "fetch_authoritative_open_pulls",
            "collect_live_shared_head_peer_verdicts",
            "build_snapshot",
            "fetch_cached_workflow_run",
        ):
            self.assertTrue(callable(getattr(snapshot_builder, snap_fn)), snap_fn)
        for steward_fn in (
            "reconcile_pr_steward_branch_update",
            "reconcile_pr_steward_ci_comments",
            "summarize_snapshot_ci_for_steward",
            "maybe_auto_merge_pr",
        ):
            self.assertTrue(callable(getattr(steward, steward_fn)), steward_fn)
        for poller_name in (
            "ESTIMATED_REQUESTS_PER_PR",
            "DEFAULT_INSTALLATION_HOURLY_LIMIT",
            "POLL_QUOTA_BUDGET_RATIO",
            "POLL_WEBHOOK_RESERVE_RATIO",
            "DEFAULT_WORKER_HEARTBEAT_INTERVAL_SECONDS",
            "MAX_WORKER_HEARTBEAT_THROTTLE_ENTRIES",
            "MAX_ADAPTIVE_POLL_INTERVAL_SECONDS",
            "_public_worker_id",
        ):
            self.assertIs(getattr(reconciler, poller_name), getattr(poller, poller_name), poller_name)
        for poller_fn in (
            "recommended_poll_interval_seconds",
            "compute_sweep_pr_budget",
            "has_housekeeping_lookup_headroom",
            "poll_once",
            "emit_worker_heartbeats",
            "_active_installation_ids",
        ):
            self.assertTrue(callable(getattr(poller, poller_fn)), poller_fn)
        for dispatch_fn in ("reconcile_active_pr_ops", "run_post_gate_ops"):
            self.assertTrue(callable(getattr(audit_dispatch, dispatch_fn)), dispatch_fn)
        self.assertFalse(hasattr(steward, "_reconciler_mod"))
        self.assertFalse(hasattr(gate_decisions, "_reconciler_mod"))

        import ast
        import os
        import subprocess
        import sys

        gh_app_dir = Path(__file__).resolve().parents[1] / "src" / "code_mower" / "github_app"
        for mod_file in ("snapshot_builder.py", "steward.py", "poller.py", "audit_dispatch.py", "gate_decisions.py"):
            tree = ast.parse((gh_app_dir / mod_file).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn("reconciler", alias.name.split("."), mod_file)
                elif isinstance(node, ast.ImportFrom):
                    mod_parts = (node.module or "").split(".")
                    self.assertNotIn("reconciler", mod_parts, mod_file)
                    for alias in node.names:
                        self.assertNotEqual(alias.name, "reconciler", mod_file)

        acyclic_cmd = [
            sys.executable,
            "-c",
            (
                "import pathlib, sys, types; "
                "root = pathlib.Path(sys.argv[1]); "
                "pkg = types.ModuleType('code_mower.github_app'); "
                "pkg.__path__ = [str(root)]; "
                "import code_mower; "
                "sys.modules['code_mower.github_app'] = pkg; "
                "import code_mower.github_app.audit_dispatch, code_mower.github_app.gate_decisions, "
                "code_mower.github_app.poller, code_mower.github_app.snapshot_builder, code_mower.github_app.steward; "
                "assert 'code_mower.github_app.reconciler' not in sys.modules"
            ),
            str(gh_app_dir),
        ]
        acyclic_env = dict(os.environ)
        acyclic_env["PYTHONPATH"] = os.path.pathsep.join(
            [str(Path(__file__).resolve().parents[1] / "src"), acyclic_env.get("PYTHONPATH", "")]
        ).rstrip(os.path.pathsep)
        proc = subprocess.run(acyclic_cmd, env=acyclic_env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"circular import detected: {proc.stderr}")
        for helper_name in (
            "_evaluate_ci_evidence",
            "_resolve_builder_and_needed_lanes",
            "_evaluate_audit_verdicts_and_p2_cap",
            "_evaluate_changed_files_guardrails",
        ):
            self.assertTrue(callable(getattr(gate_evaluator, helper_name)), helper_name)
        for removed in (
            "DEFAULT_TRUSTED_AUDIT_AUTHORS", "_AUDIT_RUN_MARKER_RE", "_PUBLICATION_WORKFLOW_LINE_RE",
            "_parse_publication_comment_binding", "_is_publication_comment_attested",
            "_has_unattested_publication_comment_without_actions_read", "_is_trusted_audit_status",
        ):
            self.assertFalse(hasattr(gate_evaluator, removed), removed)
            self.assertFalse(hasattr(reconciler, removed), removed)
        self.assertEqual(gate_evaluator._normalize_audit_lane("codex-audit"), "codex")
        self.assertEqual(gate_evaluator._merge_lane_state("pass", "blocked"), "blocked")
        self.assertTrue(gate_evaluator._is_internal_code_mower_check(GATE_STATUS_CONTEXT, is_check_run=False))
        slugs, creators = gate_evaluator.validate_trusted_audit_identities(
            trusted_audit_app_slugs=("Reviewer-App",), trusted_audit_creators=("Reviewer-Bot",)
        )
        self.assertEqual((slugs, creators), (frozenset({"reviewer-app"}), frozenset({"reviewer-bot"})))
        with self.assertRaises(ValueError):
            gate_evaluator.validate_trusted_audit_identities(trusted_audit_app_slugs=("github-actions",))
        self.assertTrue(
            gate_evaluator.has_exact_head_owner_approval(
                [{"user": {"login": "owner"}, "state": "APPROVED", "commit_id": SHA_A}],
                head_sha=SHA_A,
                owner_logins=("owner",),
            )
        )
        self.assertTrue(
            gate_evaluator._has_owner_changes_requested(
                [{"user": {"login": "owner"}, "state": "CHANGES_REQUESTED"}],
                owner_logins=("owner",),
            )
        )
        empty_snap = PullRequestSnapshot(
            repo="acme/widget", repo_id=1, pr_number=1, head_sha=SHA_A, state="open",
            draft=False, author="dev", labels=(), head_ref="feat", base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
        )
        self.assertEqual(gate_evaluator.extract_exact_head_audit_verdicts(empty_snap), {})
        self.assertIsNone(
            gate_evaluator._count_p2_rounds_for_telemetry(
                empty_snap, label_set=set(), blocked_head_lanes=(), p2_entries=(), passing_checks=True
            )
        )
        self.assertIsNone(
            gate_evaluator._evaluate_p2_cap_override(
                empty_snap, label_set=set(), blocked_head_lanes=(), pub_blocked_lanes=frozenset(),
                exact_head_verdicts={}, p2_entries=(), require_changed_files=True,
                protected_paths=(), has_test_integrity_approval=False, trusted_audit_creators=frozenset(),
            )
        )

    def test_test_integrity_decision_waiver_isolated_from_protected_path(self) -> None:
        from code_mower import decisions

        def _snap(
            changed_files: tuple[ChangedFileMetadata, ...],
            *,
            comments: tuple[dict[str, Any], ...] = (),
            owner_changes_requested: bool = False,
        ) -> PullRequestSnapshot:
            return PullRequestSnapshot(
                repo="owner/widget",
                repo_id=1,
                pr_number=42,
                head_sha=SHA_A,
                state="open",
                draft=False,
                author="owner",
                labels=("builder:antigravity", "needs-claude-audit"),
                head_ref="feat",
                base_ref="main",
                updated_at="2026-12-07T00:00:00Z",
                changed_files=changed_files,
                check_runs=(
                    {"name": "unit-tests", "head_sha": SHA_A, "status": "completed", "conclusion": "success"},
                    {
                        "name": "code-mower/audit/claude",
                        "head_sha": SHA_A,
                        "status": "completed",
                        "conclusion": "success",
                        "app": {"slug": "code-mower-reviewer"},
                    },
                ),
                comments=comments,
                owner_logins=("owner",),
                decision_authorities=("owner",),
                owner_changes_requested=owner_changes_requested,
            )

        test_waiver = {
            "id": 101,
            "user": {"login": "owner"},
            "body": decisions.render_decision_comment(
                decisions.DecisionRecord(
                    id=f"D-TEST-42-{SHA_A[:7]}",
                    scope="topic",
                    resolves="test_integrity",
                    by="owner",
                    head_sha=SHA_A,
                    ref=SHA_A,
                )
            ),
        }
        stale_test_waiver = {
            "id": 102,
            "user": {"login": "owner"},
            "body": decisions.render_decision_comment(
                decisions.DecisionRecord(
                    id=f"D-TEST-42-{SHA_B[:7]}",
                    scope="topic",
                    resolves="test_integrity",
                    by="owner",
                    head_sha=SHA_B,
                    ref=SHA_B,
                )
            ),
        }
        prot_waiver = {
            "id": 103,
            "user": {"login": "owner"},
            "body": decisions.render_decision_comment(
                decisions.DecisionRecord(
                    id=f"D-PROT-42-{SHA_A[:7]}",
                    scope="topic",
                    resolves="protected_path",
                    by="owner",
                    head_sha=SHA_A,
                    ref=SHA_A,
                )
            ),
        }
        intruder_waiver = {"id": 104, "user": {"login": "intruder"}, "body": test_waiver["body"]}

        deleted_test = (ChangedFileMetadata("tests/test_legacy.py", "removed", 0, 40),)
        protected_edit = (ChangedFileMetadata(".github/workflows/ci.yml", "modified", 2, 1),)
        both_files = deleted_test + protected_edit

        def _eval(snap: PullRequestSnapshot) -> Any:
            return default_metadata_gate_evaluator(
                snap, trusted_audit_app_slugs=("code-mower-reviewer",)
            )

        self.assertEqual(_eval(_snap(deleted_test)).reasons, ("test_integrity_guard_triggered",))
        self.assertEqual(_eval(_snap(deleted_test, comments=(test_waiver,))).state, "success")
        self.assertEqual(_eval(_snap(deleted_test, comments=(stale_test_waiver,))).reasons, ("test_integrity_guard_triggered",))
        self.assertEqual(_eval(_snap(deleted_test, comments=(intruder_waiver,))).reasons, ("test_integrity_guard_triggered",))
        self.assertEqual(
            _eval(_snap(deleted_test, comments=(test_waiver,), owner_changes_requested=True)).reasons,
            ("test_integrity_guard_triggered",),
        )
        # Missing PR author fails closed for non-solo owner waivers (cannot prove commenter != PR author).
        non_solo_snap = PullRequestSnapshot(
            repo="org/widget",
            repo_id=1,
            pr_number=42,
            head_sha=SHA_A,
            state="open",
            draft=False,
            author="",
            labels=("builder:antigravity", "needs-claude-audit"),
            head_ref="feat",
            base_ref="main",
            updated_at="2026-12-07T00:00:00Z",
            changed_files=deleted_test,
            check_runs=(
                {"name": "unit-tests", "head_sha": SHA_A, "status": "completed", "conclusion": "success"},
                {
                    "name": "code-mower/audit/claude",
                    "head_sha": SHA_A,
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"slug": "code-mower-reviewer"},
                },
            ),
            comments=(test_waiver,),
            owner_logins=("owner", "co-owner"),
            decision_authorities=("owner", "co-owner"),
        )
        self.assertEqual(_eval(non_solo_snap).reasons, ("test_integrity_guard_triggered",))

        # Strict isolation: test_integrity waiver never satisfies protected_path, and vice versa.
        self.assertEqual(_eval(_snap(protected_edit, comments=(test_waiver,))).reasons, ("protected_path_owner_approval_required",))
        self.assertEqual(_eval(_snap(deleted_test, comments=(prot_waiver,))).reasons, ("test_integrity_guard_triggered",))
        self.assertEqual(_eval(_snap(both_files, comments=(test_waiver, prot_waiver))).state, "success")


if __name__ == "__main__":
    unittest.main()
