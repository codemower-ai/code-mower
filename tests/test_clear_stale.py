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
                mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=()), \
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
                ("dispatch", ("owner/repo", "code-mower-local-review", {"pr_number": 42, "head_sha": CURRENT_SHA, "lane": "codex"})),
            ],
        )

        # Fork PR, non-default base, and closed PR must not dispatch.
        for label, pr_override, labels in (
            ("fork", {**base_pr, "head": {"sha": CURRENT_SHA, "repo": {"full_name": "fork/repo"}}}, ["codex-audit-done"]),
            ("non_default_base", {**base_pr, "base": {"ref": "release", "repo": {"default_branch": "main"}}}, ["codex-audit-done"]),
            ("closed", {**base_pr, "state": "closed"}, ["codex-audit-done"]),
        ):
            with self.subTest(case=label):
                calls.clear()
                with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr_override), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=labels), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                        mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=()), \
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

        # On fresh pull_request_target attempt 1, already-pending needs-* skips duplicate
        # repository_dispatch (local-audit-request handles opened/reopened/synchronize once
        # under job-level concurrency), while rerun/workflow_dispatch recovery still dispatches.
        # Unlabeled or already-current terminal PRs never dispatch.
        current_pass_comment = [
            {
                "id": 99,
                "created_at": "2026-12-06T00:00:00Z",
                "user": {"login": "codex-audit-bot"},
                "body": f"Head SHA: `{CURRENT_SHA}`\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->",
            }
        ]
        import tempfile

        for label, env_extra, event_labels, current_labels, comments, expect_dispatch, expect_calls in (
            (
                "fresh_pr_push_while_needs_present_deduped",
                {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "1"},
                ["needs-codex-audit"],
                ["needs-codex-audit"],
                [],
                False,
                [],
            ),
            (
                "fresh_pr_event_lacked_needs_still_dispatches",
                {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "1"},
                ["codex-audit-done"],
                ["needs-codex-audit"],
                [],
                True,
                ["dispatch"],
            ),
            (
                "fresh_pr_already_needs_with_stale_terminal_deduped",
                {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "1"},
                ["needs-codex-audit", "codex-audit-done"],
                ["needs-codex-audit", "codex-audit-done"],
                [],
                False,
                ["apply"],
            ),
            (
                "rerun_while_needs_present",
                {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_RUN_ATTEMPT": "2"},
                ["needs-codex-audit"],
                ["needs-codex-audit"],
                [],
                True,
                ["dispatch"],
            ),
            (
                "manual_dispatch_already_needs_with_stale_terminal",
                {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1"},
                [],
                ["needs-codex-audit", "codex-audit-done"],
                [],
                True,
                ["apply", "dispatch"],
            ),
            (
                "unlabeled",
                {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1"},
                [],
                [],
                [],
                False,
                [],
            ),
            (
                "current_head_terminal",
                {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_RUN_ATTEMPT": "1"},
                ["codex-audit-done"],
                ["codex-audit-done"],
                current_pass_comment,
                False,
                [],
            ),
        ):
            with self.subTest(state=label), tempfile.TemporaryDirectory() as ev_tmp:
                calls.clear()
                ev_path = Path(ev_tmp) / "event.json"
                ev_path.write_text(
                    json.dumps({
                        "action": "synchronize",
                        "pull_request": {
                            "number": 42,
                            "head": {"sha": CURRENT_SHA},
                            "labels": [{"name": n} for n in event_labels],
                        },
                    }),
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok", **env_extra}, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=base_pr), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=current_labels), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=comments), \
                        mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=()), \
                        mock.patch.object(clear_stale, "apply_label_decision", side_effect=fake_apply), \
                        mock.patch.object(clear_stale, "dispatch_repository_event", side_effect=fake_dispatch):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = clear_stale.main([
                            "--lane", "codex",
                            "--repo", "owner/repo",
                            "--pr", "42",
                            "--head-sha", CURRENT_SHA,
                            "--event-path", str(ev_path),
                            "--repository-dispatch-event", "code-mower-local-review",
                            "--json",
                        ])
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(out.getvalue())["dispatch_requested"], expect_dispatch)
                self.assertEqual([kind for kind, _ in calls], expect_calls)

        # Real HTTP 204 No Content response handling for repository_dispatch (and strict default).
        class _FakeNoContentResponse:
            status = 204

            def read(self, _limit: int = -1) -> bytes:
                return b""

            def __enter__(self) -> "_FakeNoContentResponse":
                return self

            def __exit__(self, *_exc: object) -> bool:
                return False

        from code_mower import audit_labeler_lib as cm_api

        captured_requests: list[tuple[str, str, bytes | None]] = []

        def _fake_urlopen(req, timeout=30):
            captured_requests.append((req.get_method(), req.full_url, req.data))
            return _FakeNoContentResponse()

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            clear_stale.dispatch_repository_event(
                "owner/repo",
                "code-mower-local-review",
                client_payload={"pr_number": 42, "head_sha": CURRENT_SHA},
                tokens=(cm_api.GitHubToken(name="GITHUB_TOKEN", value="tok"),),
            )
            with self.assertRaises(cm_api.CommentHistoryError):
                cm_api.github_request("GET", "/repos/owner/repo/pulls/42", token="tok")
        self.assertEqual(captured_requests[0][0], "POST")
        self.assertEqual(captured_requests[0][1], "https://api.github.com/repos/owner/repo/dispatches")
        self.assertEqual(
            json.loads(captured_requests[0][2].decode("utf-8")),
            {
                "event_type": "code-mower-local-review",
                "client_payload": {"pr_number": 42, "head_sha": CURRENT_SHA},
            },
        )

        root = Path(__file__).resolve().parents[1]
        from code_mower import config as cm_config, init as cm_init

        template_text = (
            root / "src/code_mower/templates/workflows/review-clear-stale.yml.j2"
        ).read_text(encoding="utf-8")
        self.assertIn("contents: read", template_text)
        self.assertIn('CLEAR_STALE_LOCAL_REVIEW_DISPATCH_EVENT: ""', template_text)
        self.assertIn("vars.__LOCAL_AUDIT_RUNNER_ENABLED_VAR__ == 'true'", template_text)

        rendered_hosted = cm_init._render_stale_workflow_template(
            template_text,
            lane="devin",
            local_audit_runner_enabled_var="CUSTOM_LOCAL_RUNNER_FLAG",
            local_review_dispatch=False,
        )
        self.assertIn("contents: read", rendered_hosted)
        self.assertNotIn("contents: write", rendered_hosted)
        self.assertIn('CLEAR_STALE_LOCAL_REVIEW_DISPATCH_EVENT: ""', rendered_hosted)

        rendered_local = cm_init._render_stale_workflow_template(
            template_text,
            lane="codex",
            local_audit_runner_enabled_var="CUSTOM_LOCAL_RUNNER_FLAG",
            local_review_dispatch=True,
        )
        self.assertIn("vars.CUSTOM_LOCAL_RUNNER_FLAG == 'true'", rendered_local)
        self.assertNotIn("__LOCAL_AUDIT_RUNNER_ENABLED_VAR__", rendered_local)
        self.assertIn("contents: write", rendered_local)
        self.assertIn('CLEAR_STALE_LOCAL_REVIEW_DISPATCH_EVENT: "code-mower-local-review"', rendered_local)

        starter = root / "src/code_mower/templates/code-mower.example.yml"
        cfg = cm_config.load_config(starter)
        cfg["owner_surface"]["local_audit_runner_enabled_var"] = "CUSTOM_LOCAL_RUNNER_FLAG"
        plan = cm_init.render_init_plan(cfg, config_path=str(starter))
        stale_entries = {
            row["stale_lane"]: row
            for row in plan.data["generated_files"]
            if row.get("source") == "shared-stale-label-template"
        }
        self.assertEqual(stale_entries["codex"]["local_audit_runner_enabled_var"], "CUSTOM_LOCAL_RUNNER_FLAG")
        self.assertTrue(stale_entries["codex"]["local_review_dispatch"])
        self.assertTrue(stale_entries["claude"]["local_review_dispatch"])
        if "devin" in stale_entries:
            self.assertFalse(stale_entries["devin"]["local_review_dispatch"])

        for rel_path, authors_env in (
            (".github/workflows/codex-clear-stale.yml", "CODEX_BOT_AUTHORS"),
            (".github/workflows/claude-clear-stale.yml", "CLAUDE_AUDIT_BOT_AUTHORS"),
        ):
            text = (root / rel_path).read_text(encoding="utf-8")
            self.assertIn("contents: write", text, rel_path)
            self.assertIn("vars.CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED == 'true'", text, rel_path)
            self.assertIn('CLEAR_STALE_LOCAL_REVIEW_DISPATCH_EVENT: "code-mower-local-review"', text, rel_path)
            self.assertIn('--repository-dispatch-event "${CLEAR_STALE_LOCAL_REVIEW_DISPATCH_EVENT}"', text, rel_path)
            self.assertIn(f"{authors_env}: ${{{{ vars.{authors_env} || '' }}}}", text, rel_path)
            self.assertIn("CODE_MOWER_DECISION_AUTHORITIES: ", text, rel_path)
            self.assertIn("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE: ${{ vars.CODE_MOWER_DECISION_AUTHORITIES || '' }}", text, rel_path)
            self.assertIn("CODE_MOWER_AUTHOR_EXCLUSION_JSON: ", text, rel_path)
            self.assertNotIn("CODE_MOWER_AUTHOR_EXCLUSION_JSON_OVERRIDE", text, rel_path)
            self.assertNotIn("CODE_MOWER_OWNER_LOGIN", text, rel_path)
            self.assertIn("CODE_MOWER_DECISION_AUTHORITIES: ", rendered_local)
            self.assertIn("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE: ${{ vars.CODE_MOWER_DECISION_AUTHORITIES || '' }}", rendered_local)
            self.assertIn("CODE_MOWER_AUTHOR_EXCLUSION_JSON: ", rendered_local)
            self.assertNotIn("CODE_MOWER_AUTHOR_EXCLUSION_JSON_OVERRIDE", rendered_local)
            self.assertNotIn("CODE_MOWER_OWNER_LOGIN", rendered_local)
            self.assertIn("CODEX_BOT_AUTHORS: ${{ vars.CODEX_BOT_AUTHORS || '' }}", rendered_local)
            self.assertIn('\\"enabled\\":true', text, rel_path)

        # Per-(PR, head_sha, lane) local audits must not cancel an in-flight audit of the same head
        # when multiple independent clear-stale lanes dispatch concurrently on the same push.
        for rel_path in (
            "src/code_mower/templates/workflows/self-hosted-local-audit.yml.j2",
            ".github/workflows/local-cli-audit.yml",
        ):
            text = (root / rel_path).read_text(encoding="utf-8")
            self.assertIn("cancel-in-progress: false", text, rel_path)
            self.assertNotIn("cancel-in-progress: true", text, rel_path)

    def test_author_exclusion_clears_terminal_labels_for_trailers_branches_and_authors(self) -> None:
        from code_mower.builder_lineage import Chain, Episode, Target, render as render_lineage

        cfg = {
            "enabled": True,
            "labels": {"builder:devin": "devin", "builder:codex": "codex"},
            "authors": {"devin-ai-integration[bot]": "devin"},
            "branch_prefixes": {"devin/": "devin", "codex/": "codex"},
            "require_verified_lineage": True,
            "trailers": {"devin": "devin", "codex": "codex", "claude": "claude"},
        }
        comments = [_comment("devin-ai-integration[bot]", _devin_body("devin-audit-done", CURRENT_SHA))]
        for name, kw in (
            ("trailer_standard", {"commit_messages": ("Fix\n\nCODE_MOWER_BUILDER:devin",)}),
            ("trailer_separated", {"commit_messages": ("Fix\n\nCODE_MOWER_BUILDER:devin\n\nCo-Authored-By: Devin <d@example.invalid>",)}),
            ("branch_prefix", {"pr_branch": "devin/fix-1228"}),
            ("builder_label", {"labels": ["devin-audit-done", "builder:devin"]}),
            ("bot_author", {"pr_author": "devin-ai-integration[bot]"}),
            ("conflicting_with_self", {"commit_messages": ("C1\n\nCODE_MOWER_BUILDER:devin", "C2\n\nCODE_MOWER_BUILDER:claude")}),
        ):
            with self.subTest(case=name):
                res = resolve_stale_clear_decision(
                    issue_number=123, current_head_sha=CURRENT_SHA,
                    labels=kw.get("labels", ["devin-audit-done"]), comments=comments, config=self.config,
                    pr_author=kw.get("pr_author", ""), pr_branch=kw.get("pr_branch", ""),
                    commit_messages=kw.get("commit_messages", ()), author_exclusion_config=cfg,
                )
                self.assertTrue(res.author_excluded and res.author_exclusion_reason and res.dispatch_blocked)
                self.assertIn("author-excluded", res.reason)
                self.assertFalse(res.requeue_added)
                assert res.decision is not None
                self.assertEqual(res.decision.add_label, "")
                self.assertEqual(
                    res.decision.remove_labels,
                    ("devin-audit-done", "devin-audit-blocked", "needs-devin-audit", "devin-audit-dispatch-pending"),
                )

        # Unresolved conflict between other builders or malformed trailer requeues needs-* (plus dispatch-pending marker
        # when direct_workflow_dispatch=True) without permanently stripping non-excluded reviewers.
        for name, msgs in (
            ("unverified_other_conflict", ("C1\n\nCODE_MOWER_BUILDER:codex", "C2\n\nCODE_MOWER_BUILDER:claude")),
            ("invalid_trailer", ("Bad\n\nCODE_MOWER_BUILDER:mystery-bot",)),
        ):
            with self.subTest(case=name):
                res = resolve_stale_clear_decision(
                    issue_number=123, current_head_sha=CURRENT_SHA, labels=["devin-audit-done"],
                    comments=comments, config=self.config, commit_messages=msgs,
                    author_exclusion_config=cfg, direct_workflow_dispatch=True,
                )
                self.assertFalse(res.author_excluded)
                self.assertTrue(res.dispatch_blocked and res.requeue_added)
                assert res.decision is not None
                self.assertEqual(res.decision.add_label, "needs-devin-audit")
                self.assertEqual(res.extra_add_labels, ("devin-audit-dispatch-pending",))

        # When needs-* is ALREADY present alongside a stale terminal label on a moved head under any
        # deferred-dispatch branch, do NOT add <lane>-audit-dispatch-pending (avoid duplicate paid dispatches).
        codex_cfg = load_lane_config("codex")
        for case_name, extra_kw in (
            ("commit_inspection_error", {"commit_inspection_error": "timed out"}),
            ("lineage_history_incomplete", {"lineage_history_incomplete": True}),
            ("lineage_conflict", {"commit_messages": ("C1\n\nCODE_MOWER_BUILDER:devin", "C2\n\nCODE_MOWER_BUILDER:claude")}),
        ):
            with self.subTest(already_pending=case_name):
                res = resolve_stale_clear_decision(
                    issue_number=123, current_head_sha=CURRENT_SHA,
                    labels=["codex-audit-done", "needs-codex-audit"], comments=[], config=codex_cfg,
                    author_exclusion_config=cfg, direct_workflow_dispatch=True, **extra_kw,
                )
                self.assertFalse(res.requeue_added)
                self.assertTrue(res.dispatch_blocked)
                self.assertEqual(res.extra_add_labels, ())

        # Temporarily unresolved lineage_head_pending on synchronize does NOT suppress requeue/dispatch for
        # non-excluded reviewers (since commit trailers, branch, labels, and author were already verified), while
        # still excluding actual handoff contributors.
        stale_handoff = Chain.from_arrivals(
            Target("owner/repo", 123, "devin/fix-1228", OLD_SHA),
            [Episode(1, "owner/repo", 123, "devin/fix-1228", "devin", "codex", "c" * 40, OLD_SHA, "completed", "handoff")],
        )
        pending_comments = [_comment("owner", render_lineage(stale_handoff), created_at="2026-06-17T00:00:00Z")]
        claude_cfg = load_lane_config("claude")
        pending_needs = resolve_stale_clear_decision(
            issue_number=123, current_head_sha=CURRENT_SHA, labels=["needs-claude-audit"],
            comments=pending_comments, config=claude_cfg, repo="owner/repo",
            pr_branch="devin/fix-1228", commit_messages=("Fix\n\nCODE_MOWER_BUILDER:codex",),
            author_exclusion_config=cfg, lineage_authorities=("owner",), direct_workflow_dispatch=True,
        )
        self.assertIsNone(pending_needs.decision)
        self.assertFalse(pending_needs.author_excluded or pending_needs.dispatch_blocked)

        pending_terminal = resolve_stale_clear_decision(
            issue_number=123, current_head_sha=CURRENT_SHA, labels=["claude-audit-done"],
            comments=pending_comments, config=claude_cfg, repo="owner/repo",
            pr_branch="devin/fix-1228", commit_messages=("Fix\n\nCODE_MOWER_BUILDER:codex",),
            author_exclusion_config=cfg, lineage_authorities=("owner",), direct_workflow_dispatch=True,
        )
        self.assertFalse(pending_terminal.author_excluded or pending_terminal.dispatch_blocked)
        self.assertTrue(pending_terminal.requeue_added)
        assert pending_terminal.decision is not None
        self.assertEqual(pending_terminal.decision.add_label, "needs-claude-audit")
        self.assertEqual(pending_terminal.extra_add_labels, ())

        pending_contrib = resolve_stale_clear_decision(
            issue_number=123, current_head_sha=CURRENT_SHA, labels=["codex-audit-done"],
            comments=pending_comments, config=load_lane_config("codex"), repo="owner/repo",
            pr_branch="devin/fix-1228", commit_messages=("Fix\n\nCODE_MOWER_BUILDER:codex",),
            author_exclusion_config=cfg, lineage_authorities=("owner",), direct_workflow_dispatch=True,
        )
        self.assertTrue(pending_contrib.author_excluded and pending_contrib.dispatch_blocked)
        assert pending_contrib.decision is not None
        self.assertEqual(pending_contrib.decision.add_label, "")

        # Verified builder handoff (devin -> codex) preserves unrelated eligible reviewer (claude) and excludes contributors.
        handoff_chain = Chain.from_arrivals(
            Target("owner/repo", 123, "devin/fix-1228", CURRENT_SHA),
            [Episode(1, "owner/repo", 123, "devin/fix-1228", "devin", "codex", OLD_SHA, CURRENT_SHA, "completed", "handoff")],
        )
        handoff_comments = [
            _comment("owner", render_lineage(handoff_chain), created_at="2026-06-17T00:00:00Z"),
            _comment("claude-audit-bot", f"Head SHA: `{CURRENT_SHA}`\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->", created_at="2026-06-17T00:01:00Z"),
            _comment("codex-audit-bot", f"Head SHA: `{CURRENT_SHA}`\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->", created_at="2026-06-17T00:01:00Z"),
        ]
        claude_res = resolve_stale_clear_decision(
            issue_number=123, current_head_sha=CURRENT_SHA, labels=["claude-audit-done"],
            comments=handoff_comments, config=load_lane_config("claude"), repo="owner/repo",
            pr_branch="devin/fix-1228", commit_messages=("Fix\n\nCODE_MOWER_BUILDER:codex",),
            author_exclusion_config=cfg, lineage_authorities=("owner",),
        )
        self.assertIsNone(claude_res.decision)
        self.assertFalse(claude_res.author_excluded or claude_res.dispatch_blocked)
        self.assertIn("terminal label is current", claude_res.reason)

        codex_res = resolve_stale_clear_decision(
            issue_number=123, current_head_sha=CURRENT_SHA, labels=["codex-audit-done"],
            comments=handoff_comments, config=load_lane_config("codex"), repo="owner/repo",
            pr_branch="devin/fix-1228", commit_messages=("Fix\n\nCODE_MOWER_BUILDER:codex",),
            author_exclusion_config=cfg, lineage_authorities=("owner",),
        )
        self.assertTrue(codex_res.author_excluded and codex_res.dispatch_blocked)
        assert codex_res.decision is not None
        self.assertEqual(codex_res.decision.add_label, "")

        # Cross-vendor builder does NOT exclude devin lane.
        preserved = resolve_stale_clear_decision(
            issue_number=123, current_head_sha=CURRENT_SHA, labels=["devin-audit-done"], comments=comments,
            config=self.config, pr_branch="codex/feature", commit_messages=("Fix\n\nCODE_MOWER_BUILDER:codex",),
            author_exclusion_config=cfg,
        )
        self.assertIsNone(preserved.decision)
        self.assertFalse(preserved.author_excluded)
        self.assertIn("terminal label is current", preserved.reason)

        # Reviewer identity floor enforces own builder label and known reviewer accounts even when omitted from config.
        for floor_cfg in ({"enabled": True}, {"enabled": False}):
            for name, kw in (
                ("floor_builder_label", {"labels": ["devin-audit-done", "builder:devin"]}),
                ("floor_reviewer_account", {"pr_author": "devin-ai-integration[bot]"}),
            ):
                with self.subTest(case=name, cfg=floor_cfg):
                    res = resolve_stale_clear_decision(
                        issue_number=123, current_head_sha=CURRENT_SHA,
                        labels=kw.get("labels", ["devin-audit-done"]), comments=comments, config=self.config,
                        pr_author=kw.get("pr_author", ""), author_exclusion_config=floor_cfg,
                    )
                    self.assertTrue(res.author_excluded and res.dispatch_blocked)
                    assert res.decision is not None
                    self.assertEqual(res.decision.add_label, "")

    def test_main_enforces_author_exclusion_on_push_and_deletes_without_dispatch(self) -> None:
        import io
        import json
        import os
        from contextlib import redirect_stdout
        from unittest import mock
        from code_mower import clear_stale

        requests: list[tuple[str, str]] = []
        pr = {
            "state": "open", "user": {"login": "human-dev"},
            "head": {"sha": CURRENT_SHA, "ref": "feat/push", "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main", "repo": {"default_branch": "main"}},
        }
        comments = [{"id": 99, "created_at": "2026-12-06T00:00:00Z", "user": {"login": "codex-audit-bot"},
                     "body": f"Head SHA: `{CURRENT_SHA}`\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->"}]
        env = {"GITHUB_TOKEN": "tok", "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps(
            {"enabled": True, "branch_prefixes": {"codex/": "codex"}, "trailers": {"codex": "codex"}}
        )}
        argv = [
            "--lane", "codex", "--repo", "owner/repo", "--pr", "42", "--head-sha", CURRENT_SHA,
            "--repository-dispatch-event", "code-mower-local-review", "--json",
        ]

        # Both terminal and already-pending needs-* lanes inspect commit trailers and clear without dispatching.
        for case_name, initial_labels in (("terminal_label", ["codex-audit-done"]), ("pending_needs_only", ["needs-codex-audit"])):
            with self.subTest(case=case_name):
                requests.clear()
                with mock.patch.dict(os.environ, env, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=initial_labels), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=comments), \
                        mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=("Work\n\nCODE_MOWER_BUILDER:codex",)), \
                        mock.patch.object(clear_stale, "github_request_with_fallback", side_effect=lambda m, p, **_: requests.append((m, p))), \
                        mock.patch.object(clear_stale, "dispatch_repository_event") as dispatch_mock:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = clear_stale.main(argv)
                payload = json.loads(out.getvalue())
                self.assertEqual((rc, payload["author_excluded"], payload["dispatch_requested"]), (0, True, False))
                self.assertIn("codex lane excluded", payload["author_exclusion_reason"])
                dispatch_mock.assert_not_called()
                self.assertEqual(requests, [
                    ("DELETE", "/repos/owner/repo/issues/42/labels/codex-audit-done"),
                    ("DELETE", "/repos/owner/repo/issues/42/labels/codex-audit-blocked"),
                    ("DELETE", "/repos/owner/repo/issues/42/labels/needs-codex-audit"),
                    ("DELETE", "/repos/owner/repo/issues/42/labels/codex-audit-dispatch-pending"),
                ])

        # Transient commit inspection errors preserve provably-current matching terminal labels, clear stale or
        # mismatched/conflicting terminal labels (requeuing needs-* without dispatching), preserve pending needs-*,
        # and exit non-zero.
        blocked_comments = [{"id": 100, "created_at": "2026-12-06T00:01:00Z", "user": {"login": "codex-audit-bot"},
                             "body": f"Head SHA: `{CURRENT_SHA}`\n<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"}]
        applied: list[str] = []
        for case_name, initial_labels, case_comments, exc_obj, expect_applied in (
            ("current_head_preserved_on_error", ["codex-audit-done"], comments, RuntimeError("transient 503"), []),
            ("current_head_network_oserror", ["codex-audit-done"], comments, OSError("timed out"), []),
            ("moved_head_clears_stale_on_error", ["codex-audit-done"], [], OSError("timed out"), ["needs-codex-audit"]),
            ("mismatched_done_vs_blocked_comment_cleared_on_error", ["codex-audit-done"], blocked_comments, OSError("timed out"), ["needs-codex-audit"]),
            ("conflicting_done_and_blocked_labels_cleared_on_error", ["codex-audit-done", "codex-audit-blocked"], comments, OSError("timed out"), ["needs-codex-audit"]),
            ("pending_needs_preserved", ["needs-codex-audit"], comments, RuntimeError("transient 503"), []),
        ):
            with self.subTest(case=case_name):
                applied.clear()
                with mock.patch.dict(os.environ, env, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=initial_labels), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=case_comments), \
                        mock.patch.object(clear_stale, "fetch_pr_commit_messages", side_effect=exc_obj), \
                        mock.patch.object(clear_stale, "apply_label_decision", side_effect=lambda _r, d, **_: applied.append(d.add_label)), \
                        mock.patch.object(clear_stale, "dispatch_repository_event") as dispatch_mock:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = clear_stale.main(argv)
                payload = json.loads(out.getvalue())
                self.assertEqual((rc, payload["commit_inspection_error"], payload["dispatch_requested"]), (1, str(exc_obj), False))
                self.assertEqual(applied, expect_applied)
                dispatch_mock.assert_not_called()

        # Malformed CODE_MOWER_AUTHOR_EXCLUSION_JSON and non-scalar YAML fail closed (preserving current head, clearing moved head).
        for bad_raw, case_comments, expect_applied in (
            ("{not-json", comments, []),
            ('{"enabled": "yes"}', [], ["needs-codex-audit"]),
            ('{"enabled": true, "unknown": 1}', comments, []),
        ):
            with self.subTest(bad_env=bad_raw):
                applied.clear()
                bad_env = {"GITHUB_TOKEN": "tok", "CODE_MOWER_AUTHOR_EXCLUSION_JSON": bad_raw}
                with mock.patch.dict(os.environ, bad_env, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=["codex-audit-done"]), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=case_comments), \
                        mock.patch.object(clear_stale, "apply_label_decision", side_effect=lambda _r, d, **_: applied.append(d.add_label)), \
                        mock.patch.object(clear_stale, "dispatch_repository_event") as dispatch_mock:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = clear_stale.main(argv)
                payload = json.loads(out.getvalue())
                self.assertEqual((rc, payload["dispatch_requested"], applied), (1, False, expect_applied))
                self.assertTrue(payload["policy_error"])
                dispatch_mock.assert_not_called()

        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            bad_cfg = Path(tmp) / "code-mower.yml"
            bad_cfg.write_text("merge_authority_excludes_author: true\nbuilder_identity:\n  labels:\n    builder:codex: [codex]\n", encoding="utf-8")
            applied.clear()
            real_load_policy = clear_stale._load_clear_stale_policy
            with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok", "CODE_MOWER_AUTHOR_EXCLUSION_JSON": ""}, clear=False), \
                    mock.patch.object(clear_stale, "_load_clear_stale_policy", side_effect=lambda: real_load_policy(bad_cfg)), \
                    mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                    mock.patch.object(clear_stale, "fetch_issue_labels", return_value=["codex-audit-done"]), \
                    mock.patch.object(clear_stale, "fetch_issue_comments", return_value=comments), \
                    mock.patch.object(clear_stale, "apply_label_decision", side_effect=lambda _r, d, **_: applied.append(d.add_label)), \
                    mock.patch.object(clear_stale, "dispatch_repository_event") as dispatch_mock:
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = clear_stale.main(argv)
            payload = json.loads(out.getvalue())
            self.assertEqual((rc, payload["dispatch_requested"], applied), (1, False, []))
            self.assertTrue(payload["policy_error"])
            dispatch_mock.assert_not_called()

        # Direct --dispatch-workflow 1-bit recovery lifecycle:
        # 1) Moved head + transient error replaces stale terminal label with needs-* + <lane>-audit-dispatch-pending (exit 1, zero dispatch).
        # 2) Retry once resolved dispatches ONCE and removes <lane>-audit-dispatch-pending (exit 0).
        # 3) Repeated run with only needs-* present fires ZERO duplicate paid dispatches (exit 0).
        wf_argv = [
            "--lane", "devin", "--repo", "owner/repo", "--pr", "42", "--head-sha", CURRENT_SHA,
            "--dispatch-workflow", "devin-audit-bridge.yml", "--dispatch-ref", "main",
            "--dispatch-input", "pr_number={pr}", "--json",
        ]
        wf_calls: list[tuple[str, str, dict[str, str]]] = []
        ordered_ops: list[tuple[str, object]] = []
        applied.clear()
        requests.clear()
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                mock.patch.object(clear_stale, "fetch_issue_labels", return_value=["devin-audit-done"]), \
                mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                mock.patch.object(clear_stale, "fetch_pr_commit_messages", side_effect=OSError("timed out")), \
                mock.patch.object(clear_stale, "apply_label_decision", side_effect=lambda _r, d, **_: (applied.append(d.add_label), ordered_ops.append(("apply", d.add_label)))), \
                mock.patch.object(clear_stale, "github_request_with_fallback", side_effect=lambda m, p, **kw: (requests.append((m, p, kw.get("body"))), ordered_ops.append((m, p, kw.get("body"))))), \
                mock.patch.object(clear_stale, "dispatch_workflow", side_effect=lambda r, w, *, ref, inputs, **_: wf_calls.append((r, w, inputs))):
            out = io.StringIO()
            with redirect_stdout(out):
                rc1 = clear_stale.main(wf_argv)
        self.assertEqual((rc1, json.loads(out.getvalue())["dispatch_requested"], applied, wf_calls), (1, False, ["needs-devin-audit"], []))
        # Recovery marker is persisted strictly BEFORE apply_label_decision removes terminal labels.
        self.assertEqual(ordered_ops, [
            ("POST", "/repos/owner/repo/issues/42/labels", {"labels": ["devin-audit-dispatch-pending"]}),
            ("apply", "needs-devin-audit"),
        ])

        # When both stale terminal label and recovery marker exist, marker is retained if dispatch_workflow raises
        # and deleted ONLY AFTER dispatch_workflow succeeds.
        ordered_ops.clear()
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                mock.patch.object(clear_stale, "fetch_issue_labels", return_value=["devin-audit-done", "devin-audit-dispatch-pending"]), \
                mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=("Work\n\nCODE_MOWER_BUILDER:claude",)), \
                mock.patch.object(clear_stale, "apply_label_decision", side_effect=lambda _r, d, **_: ordered_ops.append(("apply", d.remove_labels))), \
                mock.patch.object(clear_stale, "github_request_with_fallback", side_effect=lambda m, p, **_: ordered_ops.append((m, p))), \
                mock.patch.object(clear_stale, "dispatch_workflow", side_effect=RuntimeError("dispatch failed")):
            with self.assertRaises(RuntimeError):
                clear_stale.main(wf_argv)
        self.assertEqual(ordered_ops, [("apply", ("devin-audit-done", "devin-audit-blocked"))])

        ordered_ops.clear()
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                mock.patch.object(clear_stale, "fetch_issue_labels", return_value=["devin-audit-done", "devin-audit-dispatch-pending"]), \
                mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=("Work\n\nCODE_MOWER_BUILDER:claude",)), \
                mock.patch.object(clear_stale, "apply_label_decision", side_effect=lambda _r, d, **_: ordered_ops.append(("apply", d.remove_labels))), \
                mock.patch.object(clear_stale, "github_request_with_fallback", side_effect=lambda m, p, **_: ordered_ops.append((m, p))), \
                mock.patch.object(clear_stale, "dispatch_workflow", side_effect=lambda r, w, *, ref, inputs, **_: ordered_ops.append(("dispatch", w))):
            out = io.StringIO()
            with redirect_stdout(out):
                rc_both = clear_stale.main(wf_argv)
        self.assertEqual(rc_both, 0)
        self.assertEqual(ordered_ops, [
            ("apply", ("devin-audit-done", "devin-audit-blocked")),
            ("dispatch", "devin-audit-bridge.yml"),
            ("DELETE", "/repos/owner/repo/issues/42/labels/devin-audit-dispatch-pending"),
        ])

        requests.clear()
        wf_calls.clear()
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                mock.patch.object(clear_stale, "fetch_issue_labels", return_value=["needs-devin-audit", "devin-audit-dispatch-pending"]), \
                mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=("Work\n\nCODE_MOWER_BUILDER:claude",)), \
                mock.patch.object(clear_stale, "github_request_with_fallback", side_effect=lambda m, p, **_: requests.append((m, p))), \
                mock.patch.object(clear_stale, "dispatch_workflow", side_effect=lambda r, w, *, ref, inputs, **_: wf_calls.append((r, w, inputs))):
            out = io.StringIO()
            with redirect_stdout(out):
                rc2 = clear_stale.main(wf_argv)
        payload2 = json.loads(out.getvalue())
        self.assertEqual((rc2, payload2["dispatch_requested"], payload2["dispatch_recovery"]), (0, True, True))
        self.assertEqual(wf_calls, [("owner/repo", "devin-audit-bridge.yml", {"pr_number": "42"})])
        self.assertEqual(requests, [("DELETE", "/repos/owner/repo/issues/42/labels/devin-audit-dispatch-pending")])

        wf_calls.clear()
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                mock.patch.object(clear_stale, "fetch_issue_labels", return_value=["needs-devin-audit"]), \
                mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=("Work\n\nCODE_MOWER_BUILDER:claude",)), \
                mock.patch.object(clear_stale, "dispatch_workflow", side_effect=lambda r, w, *, ref, inputs, **_: wf_calls.append((r, w, inputs))):
            out = io.StringIO()
            with redirect_stdout(out):
                rc3 = clear_stale.main(wf_argv)
        self.assertEqual((rc3, json.loads(out.getvalue())["dispatch_requested"], wf_calls), (0, False, []))

        # Incomplete comment history (CommentHistoryError from lineage_history or IssueCommentPaginationLimitExceeded)
        # clears stale labels conservatively while setting lineage_history_incomplete=True and blocking dispatch.
        for exc_name, history_exc in (
            ("comment_history_error", clear_stale.CommentHistoryError("GitHub comment history exceeds request-page budget")),
            ("pagination_limit", clear_stale.IssueCommentPaginationLimitExceeded("cap exceeded")),
        ):
            with self.subTest(case=exc_name):
                applied.clear()
                with mock.patch.dict(os.environ, env, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=["codex-audit-done"]), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", side_effect=history_exc), \
                        mock.patch.object(clear_stale, "apply_label_decision", side_effect=lambda _r, d, **_: applied.append(d.add_label)), \
                        mock.patch.object(clear_stale, "dispatch_repository_event") as dispatch_mock:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc_cap = clear_stale.main(argv)
                payload_cap = json.loads(out.getvalue())
                self.assertEqual((rc_cap, payload_cap["lineage_history_incomplete"], payload_cap["dispatch_requested"]), (0, True, False))
                self.assertEqual(applied, ["needs-codex-audit"])
                dispatch_mock.assert_not_called()

    def test_authority_override_precedence_and_generated_workflow_policy_defaults(self) -> None:
        import json
        import os
        from pathlib import Path
        import tempfile
        from unittest import mock
        from code_mower import clear_stale, config as cm_config, init as cm_init

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "code-mower.yml"
            cfg_path.write_text(
                "owner_surface:\n  owner_login: yaml-owner\n"
                "decisions:\n  authorities: [yaml-auth]\n"
                "merge_authority_excludes_author: true\n"
                "builder_identity:\n  trailers:\n    CODE_MOWER_BUILDER:codex: codex\n",
                encoding="utf-8",
            )
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in {
                    "CODE_MOWER_DECISION_AUTHORITIES",
                    "CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE",
                    "CODE_MOWER_OWNER_LOGIN",
                    "CODE_MOWER_OWNER_LOGIN_OVERRIDE",
                    "CODE_MOWER_AUTHOR_EXCLUSION_JSON",
                    "CODE_MOWER_AUTHOR_EXCLUSION_JSON_OVERRIDE",
                }
            }
            # Absent env vars -> falls back to code-mower.yml.
            with mock.patch.dict(os.environ, clean_env, clear=True):
                exc_cfg, auths, err = clear_stale._load_clear_stale_policy(cfg_path)
            self.assertIsNone(err)
            self.assertTrue(exc_cfg["enabled"])
            self.assertEqual(auths, ("yaml-owner", "yaml-auth"))

            # Explicitly empty CODE_MOWER_DECISION_AUTHORITIES="" preserves () without falling back to code-mower.yml.
            with mock.patch.dict(os.environ, {**clean_env, "CODE_MOWER_DECISION_AUTHORITIES": ""}, clear=True):
                _, auths, err = clear_stale._load_clear_stale_policy(cfg_path)
            self.assertEqual((err, auths), (None, ()))

            # CODE_MOWER_DECISION_AUTHORITIES replaces code-mower.yml authorities instead of unioning.
            with mock.patch.dict(os.environ, {**clean_env, "CODE_MOWER_DECISION_AUTHORITIES": "env-auth"}, clear=True):
                _, auths, err = clear_stale._load_clear_stale_policy(cfg_path)
            self.assertEqual((err, auths), (None, ("env-auth",)))

            # CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE replaces baked-in authorities (matching code-mower-gate.yml.j2:473-481)
            # and CODE_MOWER_OWNER_LOGIN / CODE_MOWER_OWNER_LOGIN_OVERRIDE do NOT alter lineage authorities (matching gate:588).
            with mock.patch.dict(
                os.environ,
                {
                    **clean_env,
                    "CODE_MOWER_DECISION_AUTHORITIES": "baked-owner,baked-auth",
                    "CODE_MOWER_OWNER_LOGIN": "baked-owner",
                    "CODE_MOWER_OWNER_LOGIN_OVERRIDE": "other-owner",
                    "CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE": "override-auth",
                },
                clear=True,
            ):
                _, auths, err = clear_stale._load_clear_stale_policy(cfg_path)
            self.assertEqual((err, auths), (None, ("override-auth",)))

            with mock.patch.dict(
                os.environ,
                {
                    **clean_env,
                    "CODE_MOWER_DECISION_AUTHORITIES": "baked-owner,baked-auth",
                    "CODE_MOWER_OWNER_LOGIN_OVERRIDE": "new-owner",
                },
                clear=True,
            ):
                _, auths, err = clear_stale._load_clear_stale_policy(cfg_path)
            self.assertEqual((err, auths), (None, ("baked-owner", "baked-auth")))

            # CODE_MOWER_AUTHOR_EXCLUSION_JSON matches code-mower-gate.yml.j2 verbatim (no *_OVERRIDE divergence).
            with mock.patch.dict(
                os.environ,
                {
                    **clean_env,
                    "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps({"enabled": False}),
                    "CODE_MOWER_AUTHOR_EXCLUSION_JSON_OVERRIDE": json.dumps({"enabled": True, "labels": {"builder:devin": "devin"}}),
                },
                clear=True,
            ):
                exc_cfg, _, err = clear_stale._load_clear_stale_policy(cfg_path)
            self.assertIsNone(err)
            self.assertEqual(exc_cfg, {"enabled": False})

            # Omitting require_verified_lineage in exclusion JSON preserves Identity's exact default (False),
            # so branch_prefixes alone do not activate branch exclusion without explicit require_verified_lineage=True.
            from code_mower.builder_lineage import Identity

            branch_only_cfg = {"enabled": True, "branch_prefixes": {"devin/": "devin"}}
            self.assertEqual(
                clear_stale._identity_from_exclusion_config(branch_only_cfg, include_branch_prefixes=True).require_verified_lineage,
                Identity(branch_only_cfg).require_verified_lineage,
            )
            self.assertFalse(Identity(branch_only_cfg).require_verified_lineage)
            branch_res = resolve_stale_clear_decision(
                issue_number=123, current_head_sha=CURRENT_SHA, labels=["devin-audit-done"],
                comments=[_comment("devin-ai-integration[bot]", _devin_body("devin-audit-done", CURRENT_SHA))],
                config=self.config, repo="owner/repo", pr_branch="devin/fix-1228",
                author_exclusion_config=branch_only_cfg, lineage_authorities=(),
            )
            self.assertIsNone(branch_res.decision)
            self.assertFalse(branch_res.author_excluded or branch_res.dispatch_blocked)

            # Malformed code-mower.yml propagates policy_error when authorities still depend on config (env key absent),
            # even when CODE_MOWER_AUTHOR_EXCLUSION_JSON is supplied via env; an explicit env key or override clears it.
            bad_cfg_path = Path(tmp) / "bad-code-mower.yml"
            bad_cfg_path.write_text("- not-a-mapping\n", encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {**clean_env, "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps({"enabled": True})},
                clear=True,
            ):
                _, auths, err = clear_stale._load_clear_stale_policy(bad_cfg_path)
            self.assertEqual(auths, ())
            self.assertIsNotNone(err)
            with mock.patch.dict(
                os.environ,
                {
                    **clean_env,
                    "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps({"enabled": True}),
                    "CODE_MOWER_DECISION_AUTHORITIES": "",
                },
                clear=True,
            ):
                _, auths, err = clear_stale._load_clear_stale_policy(bad_cfg_path)
            self.assertEqual((err, auths), (None, ()))
            with mock.patch.dict(
                os.environ,
                {
                    **clean_env,
                    "CODE_MOWER_AUTHOR_EXCLUSION_JSON": json.dumps({"enabled": True}),
                    "CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE": "override-auth",
                },
                clear=True,
            ):
                _, auths, err = clear_stale._load_clear_stale_policy(bad_cfg_path)
            self.assertEqual((err, auths), (None, ("override-auth",)))

            # Malformed decision authorities in code-mower.yml (e.g., scalar integer) or env fail closed via policy_error.
            bad_auth_cfg = Path(tmp) / "bad-auth-code-mower.yml"
            bad_auth_cfg.write_text("decisions:\n  authorities: 123\n", encoding="utf-8")
            with mock.patch.dict(os.environ, clean_env, clear=True):
                _, auths, err = clear_stale._load_clear_stale_policy(bad_auth_cfg)
            self.assertEqual(auths, ())
            self.assertIsNotNone(err)
            with mock.patch.dict(
                os.environ,
                {**clean_env, "CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE": "bad login with spaces"},
                clear=True,
            ):
                _, auths, err = clear_stale._load_clear_stale_policy(cfg_path)
            self.assertEqual(auths, ())
            self.assertIsNotNone(err)

            # Generated clear-stale workflows embed configured exclusion & authority defaults alongside *_OVERRIDE vars
            # so repos initialized from external config without committed code-mower.yml preserve their policy.
            starter = Path(__file__).resolve().parents[1] / "src/code_mower/templates/code-mower.example.yml"
            cfg = cm_config.load_config(starter)
            cfg["owner_surface"]["owner_login"] = "repo-owner"
            cfg["decisions"]["authorities"] = ["release-lead"]
            cfg["merge_authority_excludes_author"] = True
            plan = cm_init.render_init_plan(cfg, config_path=str(starter))
            out_dir = Path(tmp) / "generated"
            cm_init.apply_init_plan(plan, out_dir)
            generated_wf = (out_dir / ".github/workflows/codex-clear-stale.yml").read_text(encoding="utf-8")
            generated_claude_wf = (out_dir / ".github/workflows/claude-clear-stale.yml").read_text(encoding="utf-8")
            self.assertIn("CODEX_BOT_AUTHORS: ${{ vars.CODEX_BOT_AUTHORS || '' }}", generated_wf)
            self.assertIn("CLAUDE_AUDIT_BOT_AUTHORS: ${{ vars.CLAUDE_AUDIT_BOT_AUTHORS || '' }}", generated_claude_wf)
            self.assertIn('CODE_MOWER_DECISION_AUTHORITIES: "repo-owner,release-lead"', generated_wf)
            self.assertIn("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE: ${{ vars.CODE_MOWER_DECISION_AUTHORITIES || '' }}", generated_wf)
            self.assertIn('\\"enabled\\":true', generated_wf)
            self.assertNotIn("CODE_MOWER_OWNER_LOGIN", generated_wf)
            self.assertNotIn("CODE_MOWER_AUTHOR_EXCLUSION_JSON_OVERRIDE", generated_wf)

    def test_human_author_in_bot_authors_emits_loud_warning_and_stays_fail_closed(self) -> None:
        import io
        import json
        import os
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock
        from code_mower import clear_stale

        exclusion_json = json.dumps({
            "enabled": True,
            "labels": {"builder:antigravity": "antigravity", "builder:claude": "claude", "builder:codex": "codex"},
        })
        cases = (
            (
                "claude_human_only_fallback_body",
                "claude",
                "Human-Owner",
                ["builder:antigravity", "needs-claude-audit"],
                {"CLAUDE_AUDIT_BOT_AUTHORS": "human-owner"},
                True,
                "identity_branch_conflict",
                "CLAUDE_AUDIT_BOT_AUTHORS",
            ),
            (
                "codex_human_preserves_remaining_bot",
                "codex",
                "human-owner",
                ["builder:antigravity", "needs-codex-audit"],
                {"CODEX_BOT_AUTHORS": "human-owner,custom-codex-bot"},
                True,
                "identity_branch_conflict",
                "CODEX_BOT_AUTHORS",
            ),
            (
                "identity_matched_same_lane_also_warns",
                "claude",
                "human-owner",
                ["needs-claude-audit"],
                {"CLAUDE_AUDIT_BOT_AUTHORS": "human-owner"},
                True,
                "identity_matched",
                "CLAUDE_AUDIT_BOT_AUTHORS",
            ),
            (
                "genuine_bot_account_no_warning",
                "codex",
                "github-actions[bot]",
                ["builder:antigravity", "needs-codex-audit"],
                {"CODEX_BOT_AUTHORS": "github-actions[bot]"},
                False,
                "",
                "",
            ),
            (
                "default_bot_not_in_env_no_warning",
                "claude",
                "claude-audit-bot",
                ["builder:antigravity", "needs-claude-audit"],
                {"CLAUDE_AUDIT_BOT_AUTHORS": ""},
                False,
                "",
                "",
            ),
        )
        for name, lane, pr_author, labels, extra_env, expect_flag, expect_reason, expect_env_var in cases:
            with self.subTest(case=name):
                pr = {
                    "state": "open",
                    "user": {"login": pr_author},
                    "head": {"sha": CURRENT_SHA, "ref": "feat/work", "repo": {"full_name": "owner/repo"}},
                    "base": {"ref": "main", "repo": {"default_branch": "main"}},
                }
                requests: list[tuple[str, str]] = []
                env = {
                    "GITHUB_TOKEN": "tok",
                    "CODE_MOWER_AUTHOR_EXCLUSION_JSON": exclusion_json,
                    **extra_env,
                }
                with mock.patch.dict(os.environ, env, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=labels), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                        mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=()), \
                        mock.patch.object(clear_stale, "github_request_with_fallback", side_effect=lambda m, p, _r=requests, **_: _r.append((m, p))), \
                        mock.patch.object(clear_stale, "dispatch_repository_event") as dispatch_mock:
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        rc = clear_stale.main([
                            "--lane", lane, "--repo", "owner/repo", "--pr", "42",
                            "--head-sha", CURRENT_SHA,
                            "--repository-dispatch-event", "code-mower-local-review",
                            "--json",
                        ])
                payload = json.loads(out.getvalue())
                stderr_text = err.getvalue()
                self.assertEqual((rc, payload["author_excluded"], payload["dispatch_requested"]), (0, True, False))
                self.assertEqual(payload["human_author_in_bot_authors"], expect_flag)
                dispatch_mock.assert_not_called()
                self.assertTrue(any(method == "DELETE" and path.endswith(f"/needs-{lane}-audit") for method, path in requests))
                if expect_flag:
                    self.assertIn("::warning::", stderr_text)
                    self.assertIn(expect_reason, stderr_text)
                    self.assertIn(expect_env_var, stderr_text)
                    self.assertIn(f"needs-{lane}-audit", stderr_text)
                    self.assertIn("excludes this reviewer lane for this PR and clears any matching lane labels", stderr_text)
                    self.assertIn("not a dedicated reviewer account", stderr_text)
                    self.assertIn("check all inheriting repositories and each listed account's role across them", stderr_text)
                    self.assertIn("preserving existing visibility and other trusted reviewer accounts", stderr_text)
                    self.assertNotIn("gh variable set", stderr_text)
                else:
                    self.assertNotIn("::warning::", stderr_text)

        dry_msg = clear_stale._format_human_author_in_bot_authors_warning(
            config=load_lane_config("claude"), pr_author="Human-Owner", lineage_reason="identity_matched", dry_run=True,
        )
        self.assertIn("would exclude this reviewer lane and clear any matching lane labels", dry_msg)

    def test_custom_repository_dispatch_event_preserves_lane_in_payload(self) -> None:
        import io
        import json
        import os
        from contextlib import redirect_stdout
        from unittest import mock
        from code_mower import clear_stale

        pr = {
            "state": "open",
            "user": {"login": "human-dev"},
            "head": {"sha": CURRENT_SHA, "ref": "feat/work", "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main", "repo": {"default_branch": "main"}},
        }
        for event_type in ("code-mower-local-review", "custom-review-event"):
            with self.subTest(event_type=event_type):
                dispatched: list[tuple[str, str, dict[str, object]]] = []
                with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok", "CODE_MOWER_AUTHOR_EXCLUSION_JSON": '{"enabled": false}'}, clear=False), \
                        mock.patch.object(clear_stale, "fetch_pull_request", return_value=pr), \
                        mock.patch.object(clear_stale, "fetch_issue_labels", return_value=["claude-audit-done"]), \
                        mock.patch.object(clear_stale, "fetch_issue_comments", return_value=[]), \
                        mock.patch.object(clear_stale, "fetch_pr_commit_messages", return_value=()), \
                        mock.patch.object(clear_stale, "apply_label_decision"), \
                        mock.patch.object(
                            clear_stale,
                            "dispatch_repository_event",
                            side_effect=lambda repo, ev, *, client_payload, tokens, _d=dispatched: _d.append((repo, ev, client_payload)),
                        ):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = clear_stale.main([
                            "--lane", "claude", "--repo", "owner/repo", "--pr", "42",
                            "--head-sha", CURRENT_SHA,
                            "--repository-dispatch-event", event_type,
                            "--json",
                        ])
                self.assertEqual((rc, json.loads(out.getvalue())["dispatch_requested"]), (0, True))
                self.assertEqual(dispatched, [("owner/repo", event_type, {"pr_number": 42, "head_sha": CURRENT_SHA, "lane": "claude"})])


if __name__ == "__main__":
    unittest.main()
