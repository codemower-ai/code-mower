"""Unit tests for PR Stewarding rolling CI-failure comments (v3.2.0 Track 2b-2a)."""

from __future__ import annotations

import json, unittest  # noqa: E401
from dataclasses import replace
from typing import Any

from code_mower.github_app import GitHubAppClient, InstallationTokenProvider, PullRequestSnapshot, RawHttpResponse, Reconciler, policy_parity, steward
from code_mower.github_app.state_store import GateStateStore
from tests.test_github_app import FakeGitHubServer, _dummy_signer, _json_response, _make_config

REPO = "acme/widget"
SHA_A, SHA_B = "a" * 40, "b" * 40


class _StewardCommentServer(FakeGitHubServer):
    def __init__(self) -> None:
        super().__init__(profile_name="active_pr_ops", allow_actions_read=True)
        self.posted_comments: list[tuple[str, str]] = []
        self.patched_comments: list[tuple[int, str]] = []
        self._next_cid = 200

    def api_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        path = url.split("https://api.github.com", 1)[1].partition("?")[0]
        tail, pl = path.strip("/").split("/")[3:], (json.loads(body.decode("utf-8")) if body else {})
        if method == "POST" and len(tail) == 3 and tail[0] == "issues" and tail[2] == "comments":
            self._next_cid += 1
            cm = {"id": self._next_cid, "body": pl["body"], "issue_url": f"https://api.github.com/repos/{REPO}/issues/{int(tail[1])}", "user": {"login": "code-mower-app[bot]", "type": "Bot"}}
            self.posted_comments.append((path, pl["body"])); self.comments.setdefault((REPO, int(tail[1])), []).append(cm)  # noqa: E702
            return _json_response(201, cm)
        if method in {"GET", "PATCH"} and len(tail) == 3 and tail[0] == "issues" and tail[1] == "comments":
            cid = int(tail[2])
            hit = next((it for items in self.comments.values() for it in items if it.get("id") == cid), None)
            if hit is None: return _json_response(404, {"message": "Not Found"})  # noqa: E701
            if method == "PATCH": hit["body"] = pl["body"]; self.patched_comments.append((cid, pl["body"]))  # noqa: E701, E702
            return _json_response(200, hit)
        if method == "GET" and len(tail) == 3 and tail[0] == "pulls" and tail[2] in {"commits", "reviews"}:
            return _json_response(200, [] if tail[2] == "reviews" else [{"sha": self.prs[(REPO, int(tail[1]))]["head"]["sha"], "commit": {"message": "feat: x"}}])
        return super().api_transport(method, url, headers, body, timeout)

    def setup_pr(self, pr_num: int, *, head_sha: str = SHA_A, labels: tuple[str, ...] = ("builder:cursor",), checks: list[dict[str, Any]] | None = None) -> None:
        self.set_pr(REPO, pr_num, head_sha=head_sha, labels=labels)
        pr = self.prs[(REPO, pr_num)]
        pr["head"].update({"ref": "cursor/steward-demo", "repo": {"id": 101, "full_name": REPO}})
        self.files[(REPO, pr_num)] = [{"filename": "src/app.py", "status": "modified", "additions": 3, "deletions": 1}]
        self.set_checks(REPO, head_sha, checks if checks is not None else [{"name": "ci/unit", "head_sha": head_sha, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])


def _make_client(srv: _StewardCommentServer) -> GitHubAppClient:
    cfg = _make_config(profile_name="active_pr_ops", repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app")
    return GitHubAppClient(InstallationTokenProvider(cfg, transport=srv.auth_transport, signer=_dummy_signer, clock=srv.clock), transport=srv.api_transport, clock=srv.clock, sleep=srv.clock.sleep)


class PrStewardCiCommentsTests(unittest.TestCase):
    def test_rolling_ci_comment_lifecycle_and_fail_closed_guards(self) -> None:
        srv = _StewardCommentServer()
        pol = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"cursor": "@cursor"}}})
        fail_a = [{"name": "ci/unit", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "html_url": "https://evil.example/run", "details_url": "https://github.com/acme/widget/actions/runs/77", "app": {"slug": "github-actions"}}]
        with GateStateStore(":memory:", clock=srv.clock) as store:
            rec = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            # Posts rolling CI comment once (falling back to safe details_url + @cursor), idempotent on repeat, PATCHes to CI Green!
            srv.setup_pr(11, head_sha=SHA_A, checks=fail_a)
            rec.reconcile_pr(REPO, 11); rec.reconcile_pr(REPO, 11)  # noqa: E702
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "@cursor" in srv.posted_comments[0][1], "actions/runs/77" in srv.posted_comments[0][1]), (1, 0, True, True))
            srv.setup_pr(11, head_sha=SHA_B, checks=[{"name": "ci/unit", "head_sha": SHA_B, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])
            rec.reconcile_pr(REPO, 11)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "CI Green" in srv.patched_comments[-1][1]), (1, 1, True))
            # Custom mapped builder label alias (builder:custom-bot -> cursor) works on unrelated PR event (edited)!
            pol_alias = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"lanes": {"codex": {"author_lane": "codex"}}, "builder_identity": {"labels": {"builder:custom-bot": "cursor"}, "fix_round_mentions": {"cursor": "@cursor"}}})
            before_alias = len(srv.posted_comments)
            srv.setup_pr(20, head_sha=SHA_A, labels=("builder:custom-bot",), checks=fail_a)
            srv.prs[(REPO, 20)]["head"]["ref"] = "feat/custom-bot"  # No trailer or cursor/ prefix -> only label alias identifies cursor!
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol_alias}, state_store=store).reconcile_pr(REPO, 20, event_action="edited")
            self.assertEqual((len(srv.posted_comments), srv.posted_comments[-1][0], "@cursor" in srv.posted_comments[-1][1]), (before_alias + 1, f"/repos/{REPO}/issues/20/comments", True))
            # Stale head, draft PR, and automatic policy refresh disabling steward fail closed!
            before_c = len(srv.posted_comments)
            srv.setup_pr(19, head_sha=SHA_B); srv.set_checks(REPO, SHA_A, fail_a)  # noqa: E702
            snap19 = PullRequestSnapshot(repo=REPO, repo_id=101, pr_number=19, head_sha=SHA_A, state="open", draft=False, author="dev", labels=("builder:cursor",), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), check_runs=tuple(fail_a), repo_policy=pol)
            rec._reconcile_pr_steward_ci_comments(snap19, srv.prs[(REPO, 19)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, resolved_builder="cursor")
            srv.setup_pr(22, head_sha=SHA_A, checks=fail_a); confirmed22 = json.loads(json.dumps(srv.prs[(REPO, 22)])); srv.prs[(REPO, 22)]["draft"] = True  # noqa: E702
            rec._reconcile_pr_steward_ci_comments(replace(snap19, pr_number=22), confirmed22, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, resolved_builder="cursor")
            srv.setup_pr(24, head_sha=SHA_A, checks=fail_a); confirmed24 = json.loads(json.dumps(srv.prs[(REPO, 24)]))  # noqa: E702
            rec_pol = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            rec_pol._repo_policies[REPO] = policy_parity.RepoPolicy(steward_surface_ci_failures=False)
            rec_pol._reconcile_pr_steward_ci_comments(replace(snap19, pr_number=24), confirmed24, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(len(srv.posted_comments), before_c)
            # Cross-worker claim, live CI revalidation, persisted comment_id fallback (failing + CI Green), and stale comment_id preservation!
            srv.setup_pr(26, head_sha=SHA_A, checks=fail_a)
            tok26, _ = store.claim_steward_ci_comment(REPO, 26, now=srv.clock())
            self.assertIsNotNone(tok26)
            rec.reconcile_pr(REPO, 26)
            self.assertEqual(len(srv.posted_comments), before_c)
            store.finish_steward_ci_comment(REPO, 26, tok26 or "")
            rec.reconcile_pr(REPO, 26)
            self.assertEqual(len(srv.posted_comments), before_c + 1)
            srv.set_checks(REPO, SHA_A, [{"name": "ci/unit", "head_sha": SHA_A, "status": "completed", "conclusion": "success", "details_url": "https://github.com/acme/widget/actions/runs/77", "app": {"slug": "github-actions"}}])
            snap26 = PullRequestSnapshot(repo=REPO, repo_id=101, pr_number=26, head_sha=SHA_A, state="open", draft=False, author="dev", labels=("builder:cursor",), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), check_runs=tuple(fail_a), comments=(), repo_policy=pol, app_bot_login="code-mower-app[bot]")
            before_p = len(srv.patched_comments)
            rec._reconcile_pr_steward_ci_comments(snap26, srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "CI Green" in srv.patched_comments[-1][1]), (before_c + 1, before_p + 1, True))
            saved26 = list(srv.comments[(REPO, 26)]); srv.comments[(REPO, 26)] = []; srv.comments[(REPO, 999)] = saved26  # noqa: E702
            lint_fail = [{"name": "ci/lint", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}}]
            srv.set_checks(REPO, SHA_A, lint_fail)
            rec._reconcile_pr_steward_ci_comments(replace(snap26, check_runs=tuple(lint_fail)), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "ci/lint" in srv.patched_comments[-1][1]), (before_c + 1, before_p + 2, True))
            srv.set_checks(REPO, SHA_A, [{"name": "ci/lint", "head_sha": SHA_A, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])
            rec.reconcile_pr(REPO, 26)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "CI Green" in srv.patched_comments[-1][1]), (before_c + 1, before_p + 3, True))
            persisted_26 = store.get_steward_ci_comment_id(REPO, 26)
            stale_cm = ({"id": 9999, "body": f"old\n{steward.STEWARD_CI_COMMENT_MARKER}", "user": {"login": "code-mower-app[bot]", "type": "Bot"}},)
            rec._reconcile_pr_steward_ci_comments(replace(snap26, base_ref="other", comments=stale_cm), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(store.get_steward_ci_comment_id(REPO, 26), persisted_26)
            # Distinct-case commit status matches gate; builder-label / default-branch / base-ref drift fail closed;
            # lineage failure (resolved_builder=None) and conflicting canonical mentions omit @mention cleanly!
            srv.setup_pr(29, head_sha=SHA_A, checks=[])
            srv.statuses[(REPO, SHA_A)] = [{"context": "CI/Lint", "state": "success"}, {"context": "ci/lint", "state": "failure"}]
            before_c29 = len(srv.posted_comments)
            rec.reconcile_pr(REPO, 29)
            self.assertEqual((len(srv.posted_comments), "ci/lint" in srv.posted_comments[-1][1]), (before_c29 + 1, True))
            before_c30 = len(srv.posted_comments)
            srv.setup_pr(30, head_sha=SHA_A, checks=fail_a); confirmed30 = json.loads(json.dumps(srv.prs[(REPO, 30)]))  # noqa: E702
            snap30 = replace(snap19, pr_number=30)
            srv.prs[(REPO, 30)]["labels"] = [{"name": "builder:codex"}]
            rec._reconcile_pr_steward_ci_comments(snap30, confirmed30, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            srv.prs[(REPO, 30)]["labels"] = [{"name": "builder:cursor"}]; srv.prs[(REPO, 30)]["base"]["repo"]["default_branch"] = "develop"  # noqa: E702
            rec._reconcile_pr_steward_ci_comments(snap30, confirmed30, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            srv.prs[(REPO, 30)]["base"]["repo"]["default_branch"] = "main"; srv.prs[(REPO, 30)]["base"]["ref"] = "release/v2"  # noqa: E702
            rec._reconcile_pr_steward_ci_comments(snap30, confirmed30, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(len(srv.posted_comments), before_c30)
            srv.prs[(REPO, 30)]["base"]["ref"] = "main"
            rec._reconcile_pr_steward_ci_comments(snap30, confirmed30, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, resolved_labels=("builder:cursor",), resolved_builder=None)
            self.assertEqual((len(srv.posted_comments), "@cursor" in srv.posted_comments[-1][1]), (before_c30 + 1, False))
            pol_conflict = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"claude": "@claude-a", "claude_audit": "@claude-b"}}})
            srv.setup_pr(31, head_sha=SHA_A, labels=("builder:claude",), checks=fail_a)
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol_conflict}, state_store=store).reconcile_pr(REPO, 31)
            self.assertEqual((len(srv.posted_comments), "@claude" in srv.posted_comments[-1][1]), (before_c30 + 2, False))
            # Newly appeared job within an existing Actions run_id (e.g. housekeeping job) OR uncached missing policy both fail closed!
            srv.setup_pr(32, head_sha=SHA_A, checks=[*fail_a, {"name": "labeler", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "details_url": "https://github.com/acme/widget/actions/runs/77", "app": {"slug": "github-actions"}}])
            before_c32 = len(srv.posted_comments)
            rec._reconcile_pr_steward_ci_comments(replace(snap19, pr_number=32, check_runs=tuple(fail_a)), srv.prs[(REPO, 32)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            srv.setup_pr(33, head_sha=SHA_A, checks=fail_a)
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={}, state_store=store)._reconcile_pr_steward_ci_comments(replace(snap19, pr_number=33), srv.prs[(REPO, 33)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(len(srv.posted_comments), before_c32)
            # Non-halting best-effort flags are forwarded on single-file policy read AND comment rediscovery (allow_retry=False)!
            cli_cfg = _make_client(srv); seen_cfg: list[tuple[bool, bool]] = []; seen_list: list[bool] = []  # noqa: E702
            cli_cfg._allow_single_file_config_read = True
            cli_cfg.get_default_branch_config_text = lambda r, b, **k: (seen_cfg.append((bool(k.get("halt_on_unauthorized", True)), bool(k.get("allow_retry", True)))), "steward:\n  surface_ci_failures: true\n")[1]  # type: ignore[method-assign]
            rec_cfg = Reconciler(cli_cfg, clock=srv.clock, repo_policies={}, state_store=store)
            rec_cfg._reconcile_pr_steward_ci_comments(replace(snap19, pr_number=33), srv.prs[(REPO, 33)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            orig_list = rec._client.list_issue_comments
            rec._client.list_issue_comments = lambda *a, **k: (seen_list.append(bool(k.get("allow_retry", True))), orig_list(*a, **k))[1]  # type: ignore[method-assign]
            srv.setup_pr(34, head_sha=SHA_A, checks=fail_a)
            self.assertTrue(rec._reconcile_pr_steward_ci_comments(replace(snap19, pr_number=34), srv.prs[(REPO, 34)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0))
            self.assertEqual((seen_cfg[:1], seen_list), ([(False, False)], [False]))
            # Explicit draft=False required (missing draft fails closed); deleted persisted comment (404) recovers & posts fresh;
            # housekeeping-named job with missing check_suite.id resolves CI Green when verified_non_housekeeping_workflows[run_id] matches!
            srv.setup_pr(35, head_sha=SHA_A, checks=fail_a); srv.prs[(REPO, 35)].pop("draft", None); before_c35 = len(srv.posted_comments)  # noqa: E702
            rec._reconcile_pr_steward_ci_comments(replace(snap19, pr_number=35), srv.prs[(REPO, 35)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(len(srv.posted_comments), before_c35)
            srv.comments[(REPO, 999)] = []  # Delete PR #26's persisted comment on GitHub (404) -> recovers by posting fresh!
            srv.set_checks(REPO, SHA_A, fail_a); before_c26_del = len(srv.posted_comments)  # noqa: E702
            rec._reconcile_pr_steward_ci_comments(snap26, srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual((len(srv.posted_comments), store.get_steward_ci_comment_id(REPO, 26) != persisted_26), (before_c26_del + 1, True))
            hk_pass = [{"name": "labeler", "head_sha": SHA_A, "status": "completed", "conclusion": "success", "details_url": "https://github.com/acme/widget/actions/runs/77", "app": {"slug": "github-actions"}}]
            srv.statuses[(REPO, SHA_A)] = []; srv.set_checks(REPO, SHA_A, hk_pass); before_p26 = len(srv.patched_comments)  # noqa: E702
            self.assertFalse(rec._reconcile_pr_steward_ci_comments(replace(snap26, check_runs=tuple(hk_pass), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0))
            self.assertEqual((len(srv.patched_comments), "CI Green" in srv.patched_comments[-1][1]), (before_p26 + 1, True))


if __name__ == "__main__":
    unittest.main()
