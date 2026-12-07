import unittest

from code_mower.clear_stale import (
    latest_trusted_terminal_comment,
    resolve_stale_clear_decision,
)
from code_mower.lane_configs import load_lane_config


CURRENT_SHA = "a" * 40
OLD_SHA = "b" * 40


def _comment(author: str, body: str, created_at: str = "2026-06-17T00:00:00Z") -> dict:
    return {
        "user": {"login": author},
        "body": body,
        "created_at": created_at,
    }


def _devin_body(label: str, head_sha: str | None = CURRENT_SHA) -> str:
    lines = ["Devin Audit Result: PASS"]
    if head_sha:
        lines.append(f"Head SHA: `{head_sha}`")
    lines.append(f"<!-- DEVIN_AUDIT_STATE: {label} -->")
    return "\n".join(lines)


class ClearStaleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_lane_config("devin")

    def test_grok_build_lane_config_loads(self) -> None:
        config = load_lane_config("grok-build")

        self.assertEqual(config.name, "grok_build")
        self.assertEqual(config.needs_label, "needs-grok-audit")
        self.assertEqual(config.done_label, "grok-audit-done")
        self.assertEqual(config.blocked_label, "grok-audit-blocked")

    def test_muse_cli_lane_config_loads(self) -> None:
        config = load_lane_config("muse-cli")

        self.assertEqual(config.name, "muse_cli")
        self.assertEqual(config.needs_label, "needs-muse-audit")
        self.assertEqual(config.done_label, "muse-audit-done")
        self.assertEqual(config.blocked_label, "muse-audit-blocked")

    def test_no_terminal_labels_returns_no_decision(self) -> None:
        result = resolve_stale_clear_decision(
            issue_number=123,
            current_head_sha=CURRENT_SHA,
            labels=["needs-devin-audit"],
            comments=[],
            config=self.config,
        )

        self.assertIsNone(result.decision)
        self.assertIn("no terminal", result.reason)

    def test_current_trusted_terminal_comment_preserves_labels(self) -> None:
        result = resolve_stale_clear_decision(
            issue_number=123,
            current_head_sha=CURRENT_SHA,
            labels=["devin-audit-done"],
            comments=[
                _comment(
                    "devin-ai-integration[bot]",
                    _devin_body("devin-audit-done", CURRENT_SHA),
                )
            ],
            config=self.config,
        )

        self.assertIsNone(result.decision)
        self.assertIn("terminal label is current", result.reason)
        self.assertEqual(result.trusted_terminal_status, "done")
        self.assertEqual(result.trusted_terminal_sha, CURRENT_SHA)
        self.assertEqual(result.trusted_terminal_author, "devin-ai-integration[bot]")

    def test_current_blocked_comment_repairs_stale_done_label(self) -> None:
        result = resolve_stale_clear_decision(
            issue_number=123,
            current_head_sha=CURRENT_SHA,
            labels=["devin-audit-done"],
            comments=[
                _comment(
                    "devin-ai-integration[bot]",
                    _devin_body("devin-audit-blocked", CURRENT_SHA),
                )
            ],
            config=self.config,
        )

        self.assertIsNotNone(result.decision)
        assert result.decision is not None
        self.assertEqual(result.decision.add_label, "devin-audit-blocked")
        self.assertEqual(
            result.decision.remove_labels,
            ("needs-devin-audit", "devin-audit-done"),
        )
        self.assertFalse(result.requeue_added)

    def test_stale_terminal_comment_requeues_and_clears_terminal_labels(self) -> None:
        result = resolve_stale_clear_decision(
            issue_number=123,
            current_head_sha=CURRENT_SHA,
            labels=["devin-audit-done"],
            comments=[
                _comment(
                    "devin-ai-integration[bot]",
                    _devin_body("devin-audit-done", OLD_SHA),
                )
            ],
            config=self.config,
        )

        self.assertIsNotNone(result.decision)
        assert result.decision is not None
        self.assertEqual(result.decision.add_label, "needs-devin-audit")
        self.assertEqual(
            result.decision.remove_labels,
            ("devin-audit-done", "devin-audit-blocked"),
        )
        self.assertEqual(result.decision.reviewed_sha, OLD_SHA)
        self.assertTrue(result.requeue_added)
        self.assertEqual(result.trusted_terminal_status, "done")
        self.assertEqual(result.trusted_terminal_sha, OLD_SHA)

    def test_existing_needs_label_avoids_duplicate_requeue_dispatch_signal(self) -> None:
        result = resolve_stale_clear_decision(
            issue_number=123,
            current_head_sha=CURRENT_SHA,
            labels=["needs-devin-audit", "devin-audit-blocked"],
            comments=[
                _comment(
                    "devin-ai-integration[bot]",
                    _devin_body("devin-audit-blocked", OLD_SHA),
                )
            ],
            config=self.config,
        )

        self.assertIsNotNone(result.decision)
        self.assertFalse(result.requeue_added)

    def test_no_sha_fallback_comment_does_not_preserve_terminal_label(self) -> None:
        result = resolve_stale_clear_decision(
            issue_number=123,
            current_head_sha=CURRENT_SHA,
            labels=["devin-audit-done"],
            comments=[
                _comment(
                    "devin-ai-integration[bot]",
                    _devin_body("devin-audit-done", None),
                    created_at="2026-06-17T00:02:00Z",
                )
            ],
            config=self.config,
        )

        self.assertIsNotNone(result.decision)
        assert result.decision is not None
        self.assertEqual(result.decision.add_label, "needs-devin-audit")
        self.assertIsNone(result.decision.reviewed_sha)

    def test_newer_no_sha_terminal_comment_blocks_older_matching_approval(self) -> None:
        result = resolve_stale_clear_decision(
            issue_number=123,
            current_head_sha=CURRENT_SHA,
            labels=["devin-audit-done"],
            comments=[
                _comment(
                    "devin-ai-integration[bot]",
                    _devin_body("devin-audit-done", CURRENT_SHA),
                    created_at="2026-06-17T00:01:00Z",
                ),
                _comment(
                    "devin-ai-integration[bot]",
                    _devin_body("devin-audit-done", None),
                    created_at="2026-06-17T00:02:00Z",
                ),
            ],
            config=self.config,
        )

        self.assertIsNotNone(result.decision)
        assert result.decision is not None
        self.assertEqual(result.decision.add_label, "needs-devin-audit")
        self.assertIsNone(result.decision.reviewed_sha)

    def test_untrusted_comment_does_not_preserve_terminal_label(self) -> None:
        result = resolve_stale_clear_decision(
            issue_number=123,
            current_head_sha=CURRENT_SHA,
            labels=["devin-audit-done"],
            comments=[_comment("random-user", _devin_body("devin-audit-done", CURRENT_SHA))],
            config=self.config,
        )

        self.assertIsNotNone(result.decision)

    def test_latest_trusted_terminal_comment_uses_newest_sha_bound_comment(self) -> None:
        latest = latest_trusted_terminal_comment(
            [
                _comment(
                    "devin-ai-integration[bot]",
                    _devin_body("devin-audit-done", OLD_SHA),
                    created_at="2026-06-17T00:01:00Z",
                ),
                _comment(
                    "devin-ai-integration[bot]",
                    _devin_body("devin-audit-done", CURRENT_SHA),
                    created_at="2026-06-17T00:02:00Z",
                ),
            ],
            config=self.config,
        )

        self.assertIsNotNone(latest)
        assert latest is not None
        self.assertEqual(latest.reviewed_sha, CURRENT_SHA)

    def test_repository_dispatch_fires_after_requeue_for_same_repo_default_branch_pr(self) -> None:
        import io
        import json
        import os
        from contextlib import redirect_stdout
        from pathlib import Path
        from unittest import mock

        from code_mower import clear_stale

        calls: list[tuple[str, object]] = []
        base_pr = {
            "state": "open",
            "head": {"sha": CURRENT_SHA, "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main", "repo": {"default_branch": "main"}},
        }

        def fake_apply(repo, decision, tokens):
            calls.append(("apply", decision.add_label))

        def fake_dispatch(repo, event_type, *, client_payload, tokens):
            calls.append(("dispatch", (repo, event_type, client_payload)))

        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_TOKEN": "tok",
                "GITHUB_EVENT_NAME": "pull_request_target",
                "GITHUB_RUN_ATTEMPT": "1",
            },
            clear=False,
        ), \
                mock.patch.object(clear_stale, "fetch_pull_request", return_value=base_pr), \
                mock.patch.object(clear_stale, "fetch_issue_labels", return_value=["codex-audit-done"]), \
                mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                mock.patch.object(clear_stale, "apply_label_decision", side_effect=fake_apply), \
                mock.patch.object(clear_stale, "dispatch_repository_event", side_effect=fake_dispatch):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = clear_stale.main([
                    "--lane", "codex",
                    "--repo", "owner/repo",
                    "--pr", "42",
                    "--head-sha", CURRENT_SHA,
                    "--repository-dispatch-event", "code-mower-local-review",
                    "--json",
                ])
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["requeue_added"])
        self.assertTrue(payload["dispatch_requested"])
        # Ordering invariant: label requeue happens strictly before repository_dispatch.
        self.assertEqual(
            calls,
            [
                ("apply", "needs-codex-audit"),
                ("dispatch", ("owner/repo", "code-mower-local-review", {"pr_number": 42, "head_sha": CURRENT_SHA})),
            ],
        )

        # Fork PR, non-default base, closed PR, or already-queued needs-* must not dispatch.
        for label, pr_override, labels in (
            ("fork", {**base_pr, "head": {"sha": CURRENT_SHA, "repo": {"full_name": "fork/repo"}}}, ["codex-audit-done"]),
            ("non_default_base", {**base_pr, "base": {"ref": "release", "repo": {"default_branch": "main"}}}, ["codex-audit-done"]),
            ("closed", {**base_pr, "state": "closed"}, ["codex-audit-done"]),
            ("already_needs", base_pr, ["codex-audit-done", "needs-codex-audit"]),
        ):
            with self.subTest(case=label):
                calls.clear()
                with mock.patch.dict(
                    os.environ,
                    {
                        "GITHUB_TOKEN": "tok",
                        "GITHUB_EVENT_NAME": "pull_request_target",
                        "GITHUB_RUN_ATTEMPT": "1",
                    },
                    clear=False,
                ), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr_override), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=labels), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                        mock.patch.object(clear_stale, "apply_label_decision", side_effect=fake_apply), \
                        mock.patch.object(clear_stale, "dispatch_repository_event", side_effect=fake_dispatch):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = clear_stale.main([
                            "--lane", "codex",
                            "--repo", "owner/repo",
                            "--pr", "42",
                            "--head-sha", CURRENT_SHA,
                            "--repository-dispatch-event", "code-mower-local-review",
                            "--json",
                        ])
                self.assertEqual(rc, 0)
                self.assertFalse(json.loads(out.getvalue())["dispatch_requested"])
                self.assertEqual([kind for kind, _ in calls], ["apply"])

        # Retry recovery: if a prior dispatch failed after swapping labels to needs-*,
        # rerunning the workflow (attempt > 1) or running via workflow_dispatch re-sends
        # repository_dispatch, whereas a fresh synchronize with only needs-* does not duplicate.
        for label, extra_env, current_labels, expect_dispatch, expect_calls in (
            ("rerun_attempt_2", {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "2"}, ["needs-codex-audit"], True, ["dispatch"]),
            ("rerun_partial_label_cleanup", {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "2"}, ["needs-codex-audit", "codex-audit-done"], True, ["apply", "dispatch"]),
            ("manual_dispatch", {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1"}, ["needs-codex-audit"], True, ["dispatch"]),
            ("fresh_synchronize", {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "1"}, ["needs-codex-audit"], False, []),
        ):
            with self.subTest(recovery=label):
                calls.clear()
                with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok", **extra_env}, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=base_pr), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=current_labels), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                        mock.patch.object(clear_stale, "apply_label_decision", side_effect=fake_apply), \
                        mock.patch.object(clear_stale, "dispatch_repository_event", side_effect=fake_dispatch):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = clear_stale.main([
                            "--lane", "codex",
                            "--repo", "owner/repo",
                            "--pr", "42",
                            "--head-sha", CURRENT_SHA,
                            "--repository-dispatch-event", "code-mower-local-review",
                            "--json",
                        ])
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(out.getvalue())["dispatch_requested"], expect_dispatch)
                self.assertEqual([kind for kind, _ in calls], expect_calls)

        root = Path(__file__).resolve().parents[1]
        from code_mower import config as cm_config, init as cm_init

        template_text = (
            root / "src/code_mower/templates/workflows/review-clear-stale.yml.j2"
        ).read_text(encoding="utf-8")
        self.assertIn("vars.__LOCAL_AUDIT_RUNNER_ENABLED_VAR__", template_text)
        rendered_custom = cm_init._render_stale_workflow_template(
            template_text,
            lane="codex",
            local_audit_runner_enabled_var="CUSTOM_LOCAL_RUNNER_FLAG",
        )
        self.assertIn("vars.CUSTOM_LOCAL_RUNNER_FLAG", rendered_custom)
        self.assertNotIn("__LOCAL_AUDIT_RUNNER_ENABLED_VAR__", rendered_custom)

        starter = root / "src/code_mower/templates/code-mower.example.yml"
        cfg = cm_config.load_config(starter)
        cfg["owner_surface"]["local_audit_runner_enabled_var"] = "CUSTOM_LOCAL_RUNNER_FLAG"
        plan = cm_init.render_init_plan(cfg, config_path=str(starter))
        stale_entry = next(
            row for row in plan.data["generated_files"] if row.get("source") == "shared-stale-label-template"
        )
        self.assertEqual(stale_entry["local_audit_runner_enabled_var"], "CUSTOM_LOCAL_RUNNER_FLAG")

        for rel_path in (
            ".github/workflows/codex-clear-stale.yml",
            ".github/workflows/claude-clear-stale.yml",
        ):
            text = (root / rel_path).read_text(encoding="utf-8")
            self.assertIn("contents: write", text, rel_path)
            self.assertIn("CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED", text, rel_path)
            self.assertIn('--repository-dispatch-event "code-mower-local-review"', text, rel_path)

        # Per-(PR, head_sha, lane) local audits must not cancel an in-flight audit of the same head
        # when multiple independent clear-stale lanes dispatch concurrently on the same push.
        for rel_path in (
            "src/code_mower/templates/workflows/self-hosted-local-audit.yml.j2",
            ".github/workflows/local-cli-audit.yml",
        ):
            text = (root / rel_path).read_text(encoding="utf-8")
            self.assertIn("cancel-in-progress: false", text, rel_path)
            self.assertNotIn("cancel-in-progress: true", text, rel_path)


if __name__ == "__main__":
    unittest.main()
