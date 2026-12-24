"""Unit tests for snapshot-driven PR Stewarding rolling CI comments (v3.2.0 Track 2b-2a)."""

from __future__ import annotations

import json
import unittest
from typing import Any

from code_mower.github_app import GitHubAPIError, GitHubAppClient, InstallationTokenProvider, PullRequestSnapshot, RawHttpResponse, Reconciler, policy_parity, steward
from code_mower.github_app.state_store import GateStateStore
from tests.test_github_app import FakeGitHubServer, _dummy_signer, _json_response, _make_config

REPO = "acme/widget"
SHA_A, SHA_B = "a" * 40, "b" * 40
FAIL_A = [{"name": "ci/unit", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "html_url": "https://evil.example/run", "details_url": "https://github.com/acme/widget/actions/runs/77", "app": {"slug": "github-actions"}}]


class _StewardCommentServer(FakeGitHubServer):
    def __init__(self) -> None:
        super().__init__(profile_name="active_pr_ops", allow_actions_read=True)
        self.posted_comments: list[tuple[str, str]] = []
        self.patched_comments: list[tuple[int, str]] = []
        self.commit_messages: dict[int, str] = {}
        self._next_cid = 200

    def api_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        path = url.split("https://api.github.com", 1)[1].partition("?")[0]
        tail = path.strip("/").split("/")[3:]
        pl = json.loads(body.decode("utf-8")) if body else {}
        if method == "POST" and len(tail) == 3 and tail[0] == "issues" and tail[2] == "comments":
            self._next_cid += 1
            cm = {"id": self._next_cid, "body": pl["body"], "issue_url": f"https://api.github.com/repos/{REPO}/issues/{int(tail[1])}", "user": {"login": "code-mower-app[bot]", "type": "Bot"}}
            self.posted_comments.append((path, pl["body"]))
            self.comments.setdefault((REPO, int(tail[1])), []).append(cm)
            return _json_response(201, cm)
        if method in {"GET", "PATCH"} and len(tail) == 3 and tail[0] == "issues" and tail[1] == "comments":
            cid = int(tail[2])
            hit = next((it for items in self.comments.values() for it in items if it.get("id") == cid), None)
            if hit is None:
                return _json_response(404, {"message": "Not Found"})
            if method == "PATCH":
                hit["body"] = pl["body"]
                self.patched_comments.append((cid, pl["body"]))
            return _json_response(200, hit)
        if method == "GET" and len(tail) == 3 and tail[0] == "pulls" and tail[2] in {"commits", "reviews"}:
            return _json_response(200, [] if tail[2] == "reviews" else [{"sha": self.prs[(REPO, int(tail[1]))]["head"]["sha"], "commit": {"message": self.commit_messages.get(int(tail[1]), "feat: x")}}])
        return super().api_transport(method, url, headers, body, timeout)

    def setup_pr(self, pr_num: int, *, head_sha: str = SHA_A, labels: tuple[str, ...] = ("builder:cursor",), checks: list[dict[str, Any]] | None = None) -> None:
        self.set_pr(REPO, pr_num, head_sha=head_sha, labels=labels)
        self.prs[(REPO, pr_num)]["head"].update({"ref": "cursor/steward-demo", "repo": {"id": 101, "full_name": REPO}})
        self.files[(REPO, pr_num)] = [{"filename": "src/app.py", "status": "modified", "additions": 3, "deletions": 1}]
        self.set_checks(REPO, head_sha, checks if checks is not None else [{"name": "ci/unit", "head_sha": head_sha, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])


def _make_client(srv: _StewardCommentServer) -> GitHubAppClient:
    cfg = _make_config(profile_name="active_pr_ops", repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app")
    return GitHubAppClient(InstallationTokenProvider(cfg, transport=srv.auth_transport, signer=_dummy_signer, clock=srv.clock), transport=srv.api_transport, clock=srv.clock, sleep=srv.clock.sleep)


def _snap(pr_num: int, pol: policy_parity.RepoPolicy, **kw: Any) -> PullRequestSnapshot:
    base: dict[str, Any] = dict(repo=REPO, repo_id=101, pr_number=pr_num, head_sha=SHA_A, state="open", draft=False, author="dev", labels=("builder:cursor",), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), check_runs=tuple(FAIL_A), repo_policy=pol, app_bot_login="code-mower-app[bot]")
    base.update(kw)
    return PullRequestSnapshot(**base)


class PrStewardCiCommentsTests(unittest.TestCase):
    def test_rolling_lifecycle_alias_and_mention_guards(self) -> None:
        srv = _StewardCommentServer()
        pol = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"cursor": "@cursor"}}})
        with GateStateStore(":memory:", clock=srv.clock) as store:
            rec = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            srv.setup_pr(11, head_sha=SHA_A, checks=FAIL_A)
            rec.reconcile_pr(REPO, 11)
            rec.reconcile_pr(REPO, 11)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "@cursor" in srv.posted_comments[0][1], "actions/runs/77" in srv.posted_comments[0][1]), (1, 0, True, True))
            srv.setup_pr(11, head_sha=SHA_B, checks=[{"name": "ci/unit", "head_sha": SHA_B, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])
            rec.reconcile_pr(REPO, 11)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "CI Green" in srv.patched_comments[-1][1]), (1, 1, True))
            # Custom builder label alias works on skipped `edited` event without commit trailer or cursor/ prefix.
            pol_alias = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"lanes": {"codex": {"author_lane": "codex"}}, "builder_identity": {"labels": {"builder:custom-bot": "cursor"}, "fix_round_mentions": {"cursor": "@cursor"}}})
            srv.setup_pr(20, head_sha=SHA_A, labels=("builder:custom-bot",), checks=FAIL_A)
            srv.prs[(REPO, 20)]["head"]["ref"] = "feat/custom-bot"
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol_alias}, state_store=store).reconcile_pr(REPO, 20, event_action="edited")
            self.assertEqual((len(srv.posted_comments), srv.posted_comments[-1][0], "@cursor" in srv.posted_comments[-1][1]), (2, f"/repos/{REPO}/issues/20/comments", True))
            # Conflicting canonical mentions and commit-trailer vs label conflicts omit @mention cleanly.
            pol_conflict = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"claude": "@claude-a", "claude_audit": "@claude-b"}}})
            srv.setup_pr(21, head_sha=SHA_A, labels=("builder:claude",), checks=FAIL_A)
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol_conflict}, state_store=store).reconcile_pr(REPO, 21)
            self.assertEqual((len(srv.posted_comments), "@claude" in srv.posted_comments[-1][1]), (3, False))
            srv.setup_pr(22, head_sha=SHA_A, checks=FAIL_A)
            srv.commit_messages[22] = "feat: x\n\nCODE_MOWER_BUILDER:codex"
            rec.reconcile_pr(REPO, 22)
            self.assertEqual((len(srv.posted_comments), "@cursor" in srv.posted_comments[-1][1]), (4, False))
            # Label-free PR still resolves @mention via commit-trailer lineage.
            srv.setup_pr(24, head_sha=SHA_A, labels=(), checks=FAIL_A)
            srv.commit_messages[24] = "feat: y\n\nCODE_MOWER_BUILDER:cursor"
            rec.reconcile_pr(REPO, 24)
            self.assertEqual((len(srv.posted_comments), "@cursor" in srv.posted_comments[-1][1]), (5, True))

    def test_fail_closed_drift_claims_deleted_recovery_and_housekeeping(self) -> None:
        srv = _StewardCommentServer()
        pol = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"cursor": "@cursor"}}})
        with GateStateStore(":memory:", clock=srv.clock) as store:
            rec = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            # Stale head, missing/True draft, base-ref/default-branch/builder-label drift, and policy refresh fail closed.
            srv.setup_pr(19, head_sha=SHA_B)
            rec._reconcile_pr_steward_ci_comments(_snap(19, pol), srv.prs[(REPO, 19)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            srv.setup_pr(23, head_sha=SHA_A, checks=FAIL_A)
            confirmed23 = json.loads(json.dumps(srv.prs[(REPO, 23)]))
            for mut in (
                lambda p: p.__setitem__("draft", True),
                lambda p: p.pop("draft", None),
                lambda p: p.__setitem__("labels", [{"name": "builder:codex"}]),
                lambda p: p["base"].__setitem__("ref", "release/v2"),
                lambda p: p["base"]["repo"].__setitem__("default_branch", "develop"),
            ):
                srv.prs[(REPO, 23)] = json.loads(json.dumps(confirmed23))
                mut(srv.prs[(REPO, 23)])
                rec._reconcile_pr_steward_ci_comments(_snap(23, pol), confirmed23, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            srv.prs[(REPO, 23)] = json.loads(json.dumps(confirmed23))
            rec_pol = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            rec_pol._repo_policies[REPO] = policy_parity.RepoPolicy(steward_surface_ci_failures=False)
            rec_pol._reconcile_pr_steward_ci_comments(_snap(23, pol), confirmed23, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(len(srv.posted_comments), 0)
            # Cross-worker claim blocks duplicate POST and a newer rejected snapshot invalidates the older claim; persisted comment_id recovers hidden comment, deleted 404 posts fresh, and missing suite-id housekeeping resolves CI Green.
            srv.setup_pr(26, head_sha=SHA_A, checks=FAIL_A)
            tok26, _ = store.claim_steward_ci_comment(REPO, 26, min_snapshot_ts=srv.clock() - 2.0, now=srv.clock())
            rec.reconcile_pr(REPO, 26)
            self.assertEqual((len(srv.posted_comments), store.verify_steward_ci_comment_claim(REPO, 26, tok26 or "", now=srv.clock())), (0, False))
            store.finish_steward_ci_comment(REPO, 26, tok26 or "")
            rec.reconcile_pr(REPO, 26)
            persisted_26 = store.get_steward_ci_comment_id(REPO, 26)
            self.assertEqual((len(srv.posted_comments), persisted_26 is not None), (1, True))
            # Stale snapshot comment ID must not overwrite newer persisted_26 on aborted live check.
            stale_cm = ({"id": 9999, "body": f"old\n{steward.STEWARD_CI_COMMENT_MARKER}", "user": {"login": "code-mower-app[bot]", "type": "Bot"}},)
            rec._reconcile_pr_steward_ci_comments(_snap(26, pol, base_ref="other", comments=stale_cm), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(store.get_steward_ci_comment_id(REPO, 26), persisted_26)
            # Truncated list hides comment -> newer failing snapshot recovers & PATCHes persisted_26, while older green snapshot is rejected!
            srv.comments[(REPO, 999)] = list(srv.comments[(REPO, 26)])
            srv.comments[(REPO, 26)] = []
            older_ts = srv.clock() - 5.0
            lint_fail = ({"name": "ci/lint", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}},)
            rec._reconcile_pr_steward_ci_comments(_snap(26, pol, check_runs=lint_fail, comments=()), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "ci/lint" in srv.patched_comments[-1][1]), (1, 1, True))
            hk_pass = ({"name": "labeler", "head_sha": SHA_A, "status": "completed", "conclusion": "success", "details_url": "https://github.com/acme/widget/actions/runs/77", "app": {"slug": "github-actions"}},)
            rec._reconcile_pr_steward_ci_comments(_snap(26, pol, check_runs=hk_pass, comments=(), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, snapshot_started_at=older_ts)
            self.assertEqual(len(srv.patched_comments), 1)  # Older green snapshot rejected!
            rec._reconcile_pr_steward_ci_comments(_snap(26, pol, check_runs=hk_pass, comments=(), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "CI Green" in srv.patched_comments[-1][1]), (1, 2, True))
            # Deleted persisted comment (404) clears stale ID and posts fresh instead of wedging!
            srv.comments[(REPO, 999)] = []
            rec._reconcile_pr_steward_ci_comments(_snap(26, pol, comments=()), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            newest_26 = store.get_steward_ci_comment_id(REPO, 26)
            self.assertEqual((len(srv.posted_comments), newest_26 != persisted_26), (2, True))
            # Newer steward comment supersedes older stored ID (and newer CI update still PATCHes when live comment body changed since snapshot; unchanged comment skips single-file reads; missing privacy fails closed)!
            older_cm = {"id": (newest_26 or 0) - 1, "body": f"stale\n{steward.STEWARD_CI_COMMENT_MARKER}", "issue_url": f"https://api.github.com/repos/{REPO}/issues/26", "user": {"login": "code-mower-app[bot]", "type": "Bot"}}
            srv.comments[(REPO, 26)].insert(0, older_cm)
            tok_sup, _ = store.claim_steward_ci_comment(REPO, 26, now=srv.clock())
            store.finish_steward_ci_comment(REPO, 26, tok_sup or "", comment_id=older_cm["id"])
            rec._reconcile_pr_steward_ci_comments(_snap(26, pol, check_runs=lint_fail, comments=(older_cm,)), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual((store.get_steward_ci_comment_id(REPO, 26), srv.patched_comments[-1][0]), (newest_26, newest_26))
            cli_cfg, cfg_reads = _make_client(srv), []
            cli_cfg._allow_single_file_config_read = True
            cli_cfg.get_default_branch_config_text = lambda *a, **k: (cfg_reads.append(k.get("repo_private")), "steward:\n  surface_ci_failures: true\n")[1]  # type: ignore[method-assign]
            rec_cfg = Reconciler(cli_cfg, clock=srv.clock, repo_policies={}, state_store=store)
            srv.prs[(REPO, 26)]["base"]["repo"]["private"] = False
            rec_cfg._reconcile_pr_steward_ci_comments(_snap(26, pol, check_runs=lint_fail, comments=tuple(srv.comments[(REPO, 26)])), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            srv.prs[(REPO, 26)]["base"]["repo"].pop("private", None)
            rec_cfg._reconcile_pr_steward_ci_comments(_snap(26, pol, check_runs=hk_pass, comments=tuple(srv.comments[(REPO, 26)]), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(cfg_reads, [])  # Unchanged comment skipped read (with private=False) AND missing live private failed closed!
            # Newer green snapshot with no prior comment blocks an older stale failure snapshot from posting!
            srv.setup_pr(27, head_sha=SHA_A)
            rec._reconcile_pr_steward_ci_comments(_snap(27, pol, check_runs=hk_pass, comments=(), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 27)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, snapshot_started_at=srv.clock())
            rec._reconcile_pr_steward_ci_comments(_snap(27, pol, comments=()), srv.prs[(REPO, 27)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, snapshot_started_at=srv.clock() - 5.0)
            self.assertEqual(len(srv.posted_comments), 2)
            # Unchanged existing steward comment still advances observed watermark so an older stale snapshot cannot overwrite it!
            srv.clock.advance(10.0)
            rec._reconcile_pr_steward_ci_comments(_snap(26, pol, check_runs=lint_fail, comments=tuple(srv.comments[(REPO, 26)])), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, snapshot_started_at=srv.clock())
            patches_before = len(srv.patched_comments)
            rec._reconcile_pr_steward_ci_comments(_snap(26, pol, check_runs=hk_pass, comments=tuple(srv.comments[(REPO, 26)]), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, snapshot_started_at=srv.clock() - 5.0)
            self.assertEqual(len(srv.patched_comments), patches_before)
            # Pending CI observation invalidates older green snapshots, and case-sensitive commit statuses match gate semantics.
            srv.clock.advance(5.0)
            pend_checks = ({"name": "ci/unit", "head_sha": SHA_A, "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}},)
            rec._reconcile_pr_steward_ci_comments(_snap(26, pol, check_runs=pend_checks, comments=tuple(srv.comments[(REPO, 26)])), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, snapshot_started_at=srv.clock())
            rec._reconcile_pr_steward_ci_comments(_snap(26, pol, check_runs=hk_pass, comments=tuple(srv.comments[(REPO, 26)]), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, snapshot_started_at=srv.clock() - 2.0)
            self.assertEqual(len(srv.patched_comments), patches_before)
            dedup_snap = _snap(27, pol, check_runs=(), commit_statuses=({"context": "CI/Build", "state": "success"}, {"context": "ci/build", "state": "failure"}))
            self.assertEqual(len(rec._summarize_snapshot_ci_for_steward(dedup_snap)[0]), 1)
            # Failed live comment listing + 404 persisted_cid clears stale ID without posting a duplicate comment, and preserves watermark against older snapshots!
            srv.comments[(REPO, 26)] = []
            cli_list_err = _make_client(srv)
            cli_list_err.list_issue_comments = lambda *a, **k: (_ for _ in ()).throw(GitHubAPIError("GET", "/comments", 500, "err"))  # type: ignore[method-assign]
            srv.clock.advance(5.0)
            Reconciler(cli_list_err, clock=srv.clock, repo_policies={REPO: pol}, state_store=store)._reconcile_pr_steward_ci_comments(_snap(26, pol, comments=()), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, snapshot_started_at=srv.clock())
            rec._reconcile_pr_steward_ci_comments(_snap(26, pol, comments=()), srv.prs[(REPO, 26)], repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, snapshot_started_at=srv.clock() - 2.0)
            self.assertEqual((len(srv.posted_comments), store.get_steward_ci_comment_id(REPO, 26)), (2, None))
