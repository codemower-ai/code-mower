"""Unit tests for PR Stewarding Loop client, durable cap & reconciler (v3.2.0 Track 2b-2)."""

from __future__ import annotations

import json, unittest  # noqa: E401
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from code_mower.github_app import GateVerdict, GitHubAppAuthError, GitHubAppClient, InstallationToken, InstallationTokenProvider, PermissionProfileError, PullRequestSnapshot, RawHttpResponse, Reconciler, policy_parity, steward
from code_mower.github_app.state_store import GateStateStore
from tests.test_github_app import FakeGitHubServer, _dummy_signer, _json_response, _make_config, _token_response

REPO, OTHER_REPO = "acme/widget", "acme/other"
SHA_A, SHA_B, SHA_C, SHA_D = "a" * 40, "b" * 40, "c" * 40, "d" * 40


class _StewardServer(FakeGitHubServer):
    def __init__(self) -> None:
        super().__init__(profile_name="active_pr_ops", allow_actions_read=True)
        self.update_calls: list[tuple[str, dict[str, Any]]] = []; self.posted_comments: list[tuple[str, str]] = []; self.patched_comments: list[tuple[int, str]] = []  # noqa: E702
        self.update_status, self.update_headers, self._next_cid = 202, {}, 500

    def auth_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        req = json.loads(body.decode("utf-8")) if body else {}
        exp, perms = datetime.fromtimestamp(self.clock() + 3600, tz=timezone.utc), req.get("permissions") or {}
        if perms.get("contents") == "write":
            return _json_response(201, {"token": "ghs_single_repo_steward", "expires_at": exp.strftime("%Y-%m-%dT%H:%M:%SZ"), "permissions": dict(perms), "repository_selection": "selected", "repositories": [{"full_name": f"acme/{r}"} for r in (req.get("repositories") or ())]})
        return _token_response(expires_at=exp, permissions=dict(self.profile.required_permissions) | {"actions": "read"})

    def api_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        path = url.split("https://api.github.com", 1)[1].partition("?")[0]
        tail, pl = path.strip("/").split("/")[3:], (json.loads(body.decode("utf-8")) if body else {})
        if method == "PUT" and len(tail) == 3 and tail[0] == "pulls" and tail[2] == "update-branch":
            self.update_calls.append((path, pl))
            return _json_response(202, {"message": "Updating pull request branch."}) if self.update_status == 202 else _json_response(self.update_status, {"message": "conflict"}, headers=self.update_headers)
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
            return _json_response(200, [] if tail[2] == "reviews" else [{"sha": self.prs[(REPO, int(tail[1]))]["head"]["sha"], "commit": {"message": "feat: x\n\nCODE_MOWER_BUILDER:cursor"}}])
        return super().api_transport(method, url, headers, body, timeout)

    def setup_pr(self, pr_num: int = 11, *, head_sha: str = SHA_A, mergeable: bool | None = True, mergeable_state: str | None = "behind", labels: tuple[str, ...] = ("builder:cursor",), files: list[dict[str, Any]] | None = None, checks: list[dict[str, Any]] | None = None) -> None:
        self.set_pr(REPO, pr_num, head_sha=head_sha, labels=labels)
        pr, fl = self.prs[(REPO, pr_num)], (files if files is not None else [{"filename": "src/app.py", "status": "modified", "additions": 3, "deletions": 1}])
        pr.update({"changed_files": len(fl), "mergeable": mergeable, "mergeable_state": mergeable_state})
        pr["head"].update({"ref": "cursor/steward-demo", "repo": {"id": 101, "full_name": REPO}})
        self.files[(REPO, pr_num)] = fl
        self.set_checks(REPO, head_sha, checks if checks is not None else [{"name": "ci/unit", "head_sha": head_sha, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])


def _make_client(srv: _StewardServer, *, profile_name: str = "active_pr_ops", allow_auto_merge: bool = True, repo_status_contexts: dict[str, str | None] | None = None) -> GitHubAppClient:
    cfg = _make_config(profile_name=profile_name, repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app")
    if allow_auto_merge and profile_name == "active_pr_ops": cfg = replace(cfg, allow_auto_merge=True)  # noqa: E701
    return GitHubAppClient(InstallationTokenProvider(cfg, transport=srv.auth_transport, signer=_dummy_signer, clock=srv.clock), transport=srv.api_transport, clock=srv.clock, sleep=srv.clock.sleep, allow_auto_merge=(allow_auto_merge and profile_name == "active_pr_ops"), repo_status_contexts=repo_status_contexts)


class PrStewardReconcilerTests(unittest.TestCase):
    def test_client_update_pr_branch_and_rolling_comment_policy(self) -> None:
        srv = _StewardServer(); cli = _make_client(srv)  # noqa: E702
        tok = cli.token_provider.mint_auto_merge_token(REPO)
        res = cli.update_pr_branch(REPO, 11, expected_head_sha=SHA_A, token_override=tok)
        self.assertEqual((res["message"], srv.update_calls), ("Updating pull request branch.", [(f"/repos/{REPO}/pulls/11/update-branch", {"expected_head_sha": SHA_A})]))
        self.assertRaises(PermissionProfileError, cli.update_pr_branch, REPO, 11, expected_head_sha=SHA_A)
        for bad_tok in (None, "raw", InstallationToken(token="t", expires_at=tok.expires_at, permissions={"contents": "write", "pull_requests": "write"}, repositories=(OTHER_REPO,)), InstallationToken(token="t", expires_at=tok.expires_at, permissions={"contents": "read", "pull_requests": "write"}, repositories=(REPO,))):
            self.assertRaises(PermissionProfileError, cli.update_pr_branch, REPO, 11, expected_head_sha=SHA_A, token_override=bad_tok)  # type: ignore[arg-type]
        for bad_cli in (_make_client(srv, allow_auto_merge=False), _make_client(srv, profile_name="shadow", allow_auto_merge=False), _make_client(srv, profile_name="active", allow_auto_merge=False), _make_client(srv, repo_status_contexts={REPO: None})):
            self.assertRaises(PermissionProfileError, bad_cli.update_pr_branch, REPO, 11, expected_head_sha=SHA_A, token_override=tok)
        self.assertRaises(PermissionProfileError, cli.request, "PUT", f"/repos/{REPO}/pulls/11/update-branch", body={"expected_head_sha": SHA_A, "extra": 1}, token_override=tok)
        posted = cli.post_managed_issue_comment(REPO, 11, steward.format_steward_ci_comment(pr_number=11, head_sha=SHA_A, failing_checks=[{"name": "ci/unit", "conclusion": "failure"}]))
        cli.update_managed_issue_comment(REPO, posted["id"], steward.format_steward_ci_comment(pr_number=11, head_sha=SHA_A, failing_checks=(), resolved=True))
        self.assertTrue(len(srv.patched_comments) == 1 and "CI Green" in srv.patched_comments[0][1])

    def test_reconciler_steward_durable_cap_rate_limit_and_live_revalidation(self) -> None:
        srv = _StewardServer()
        pol = policy_parity.RepoPolicy(steward_auto_update_branch=True, steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"cursor": "@cursor"}}})
        with GateStateStore(":memory:", clock=srv.clock) as store:
            rec = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            srv.setup_pr(11, head_sha=SHA_A, checks=[{"name": "ci/unit", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "html_url": "https://evil.example/run", "details_url": "https://github.com/acme/widget/actions/runs/77", "app": {"slug": "github-actions"}}])
            rec.reconcile_pr(REPO, 11); rec.reconcile_pr(REPO, 11)  # Idempotent on same SHA.  # noqa: E702
            self.assertEqual((len(srv.update_calls), len(srv.posted_comments), len(srv.patched_comments), "@cursor" in srv.posted_comments[0][1], "actions/runs/77" in srv.posted_comments[0][1]), (1, 1, 0, True, True))
            for sha in (SHA_B, SHA_C):
                srv.setup_pr(11, head_sha=sha, checks=[{"name": "ci/unit", "head_sha": sha, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}}])
                rec.reconcile_pr(REPO, 11)
            # Restarted reconciler shares durable SQLite cap: 4th update on SHA_D is blocked; CI Green PATCHes comment.
            rec_restarted = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            srv.setup_pr(11, head_sha=SHA_D, checks=[{"name": "ci/unit", "head_sha": SHA_D, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])
            rec_restarted.reconcile_pr(REPO, 11)
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 11), "CI Green" in srv.patched_comments[-1][1]), (3, (3, frozenset({SHA_A, SHA_B, SHA_C})), True))
            # Protected path + missing rename source path fail closed; 422 counts against cap and suppresses retry.
            srv.setup_pr(12, head_sha=SHA_A, files=[{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 1, "deletions": 0}])
            srv.setup_pr(14, head_sha=SHA_A, files=[{"filename": "src/new.py", "status": "renamed", "additions": 1, "deletions": 0}])
            rec_restarted.reconcile_pr(REPO, 12); rec_restarted.reconcile_pr(REPO, 14)  # noqa: E702
            self.assertEqual(len(srv.update_calls), 3)
            srv.update_status = 422; srv.setup_pr(13, head_sha=SHA_A)  # noqa: E702
            rec_restarted.reconcile_pr(REPO, 13); rec_restarted.reconcile_pr(REPO, 13)  # noqa: E702
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 13)), (4, (1, frozenset({SHA_A}))))
            # HTTP 429 rate-limited branch update does NOT burn cap or suppress retry!
            srv.update_status, srv.update_headers = 429, {"retry-after": "1"}
            srv.setup_pr(18, head_sha=SHA_A)
            rec_restarted.reconcile_pr(REPO, 18)
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 18)), (5, (0, frozenset())))
            srv.clock.sleep(2.0); srv.update_status, srv.update_headers = 202, {}  # noqa: E702
            rec_restarted.reconcile_pr(REPO, 18)
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 18)), (6, (1, frozenset({SHA_A}))))
            # Independent per-head reservations: releasing SHA_A never collides with or drops concurrent SHA_B!
            self.assertTrue(store.try_reserve_steward_branch_update(REPO, 25, head_sha=SHA_A, max_updates=3, now=srv.clock()))
            self.assertTrue(store.try_reserve_steward_branch_update(REPO, 25, head_sha=SHA_B, max_updates=3, now=srv.clock()))
            store.release_steward_branch_update(REPO, 25, head_sha=SHA_A)
            self.assertEqual(store.get_steward_branch_update(REPO, 25), (1, frozenset({SHA_B})))
            # Live default branch drift blocks branch update (even when confirmed_pr had stale default_branch="main").
            srv.setup_pr(16, head_sha=SHA_A)
            stale_confirmed = json.loads(json.dumps(srv.prs[(REPO, 16)]))
            srv.prs[(REPO, 16)]["base"]["repo"]["default_branch"] = "cursor/steward-demo"
            snap16 = PullRequestSnapshot(repo=REPO, repo_id=101, pr_number=16, head_sha=SHA_A, state="open", draft=False, author="dev", labels=(), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), repo_policy=pol)
            rec_restarted._reconcile_pr_steward(snap16, stale_confirmed, verdict=GateVerdict(repo=REPO, pr_number=16, head_sha=SHA_A, state="pending", description="p"), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(len(srv.update_calls), 6)
            # Custom mapped builder label alias (builder:custom-bot -> cursor) resolves @cursor without double-counting,
            # and unrelated PR events (e.g. edited without base change) preserve valid builder mentions!
            pol_alias = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"lanes": {"codex": {"author_lane": "codex"}}, "builder_identity": {"labels": {"builder:custom-bot": "cursor"}, "fix_round_mentions": {"cursor": "@cursor"}}})
            before_alias_c = len(srv.posted_comments)
            srv.setup_pr(20, head_sha=SHA_A, labels=("builder:custom-bot",), checks=[{"name": "ci/unit", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}}])
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol_alias}, state_store=store).reconcile_pr(REPO, 20, event_action="edited")
            self.assertEqual((len(srv.posted_comments), srv.posted_comments[-1][0], "@cursor" in srv.posted_comments[-1][1]), (before_alias_c + 1, f"/repos/{REPO}/issues/20/comments", True))
            # Missing live head.sha fails closed (never falls back to snapshot.head_sha); draft PR skips CI comment!
            srv.setup_pr(21, head_sha=SHA_A); stale21 = json.loads(json.dumps(srv.prs[(REPO, 21)]))  # noqa: E702
            srv.prs[(REPO, 21)]["head"].pop("sha", None)
            snap21 = PullRequestSnapshot(repo=REPO, repo_id=101, pr_number=21, head_sha=SHA_A, state="open", draft=False, author="dev", labels=(), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), repo_policy=pol)
            rec_restarted._reconcile_pr_steward(snap21, stale21, verdict=GateVerdict(repo=REPO, pr_number=21, head_sha=SHA_A, state="pending", description="p"), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(len(srv.update_calls), 6)
            # Stale evaluation (live head moved to SHA_B) or PR converted to draft must NOT post CI comment (even with failing live checks on SHA_A)!
            fail_a = [{"name": "ci/unit", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}}]
            srv.setup_pr(19, head_sha=SHA_B); srv.set_checks(REPO, SHA_A, fail_a)  # noqa: E702
            before_c = len(srv.posted_comments)
            snap19 = PullRequestSnapshot(repo=REPO, repo_id=101, pr_number=19, head_sha=SHA_A, state="open", draft=False, author="dev", labels=("builder:cursor",), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), check_runs=tuple(fail_a), repo_policy=pol)
            rec_restarted._reconcile_pr_steward(snap19, srv.prs[(REPO, 19)], verdict=GateVerdict(repo=REPO, pr_number=19, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, resolved_builder="cursor")
            srv.setup_pr(22, head_sha=SHA_A, checks=fail_a); confirmed22 = json.loads(json.dumps(srv.prs[(REPO, 22)])); srv.prs[(REPO, 22)]["draft"] = True  # noqa: E702
            snap22 = PullRequestSnapshot(repo=REPO, repo_id=101, pr_number=22, head_sha=SHA_A, state="open", draft=False, author="dev", labels=("builder:cursor",), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), check_runs=tuple(fail_a), repo_policy=pol)
            rec_restarted._reconcile_pr_steward(snap22, confirmed22, verdict=GateVerdict(repo=REPO, pr_number=22, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, resolved_builder="cursor")
            self.assertEqual(len(srv.posted_comments), before_c)
            # Post-mint live PR drift (converted to draft during token mint) aborts update and releases budget slot!
            srv.setup_pr(23, head_sha=SHA_A); confirmed23 = json.loads(json.dumps(srv.prs[(REPO, 23)]))  # noqa: E702
            rec_drift = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            orig_mint = rec_drift._client.token_provider.mint_auto_merge_token
            def _mint_and_drift(slug_arg: str) -> Any:
                srv.prs[(REPO, 23)]["draft"] = True
                return orig_mint(slug_arg)
            rec_drift._client.token_provider.mint_auto_merge_token = _mint_and_drift  # type: ignore[method-assign]
            snap23 = PullRequestSnapshot(repo=REPO, repo_id=101, pr_number=23, head_sha=SHA_A, state="open", draft=False, author="dev", labels=(), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), repo_policy=pol)
            rec_drift._reconcile_pr_steward(snap23, confirmed23, verdict=GateVerdict(repo=REPO, pr_number=23, head_sha=SHA_A, state="pending", description="p"), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 23)), (6, (0, frozenset())))
            # Automatic policy refresh disabling steward without bumping generation fails closed!
            srv.setup_pr(24, head_sha=SHA_A); confirmed24 = json.loads(json.dumps(srv.prs[(REPO, 24)]))  # noqa: E702
            rec_pol = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            rec_pol._repo_policies[REPO] = policy_parity.RepoPolicy(steward_auto_update_branch=False, steward_surface_ci_failures=False)
            snap24 = PullRequestSnapshot(repo=REPO, repo_id=101, pr_number=24, head_sha=SHA_A, state="open", draft=False, author="dev", labels=(), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), check_runs=({"name": "ci/unit", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}},), repo_policy=pol)
            rec_pol._reconcile_pr_steward(snap24, confirmed24, verdict=GateVerdict(repo=REPO, pr_number=24, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual((len(srv.update_calls), len(srv.posted_comments)), (6, before_c))
            # Cross-worker CI comment claim, live CI revalidation, and persisted comment-ID fallback prevent duplicates & stale overwrites!
            srv.setup_pr(26, head_sha=SHA_A, mergeable_state="clean", checks=[{"name": "ci/unit", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}}])
            tok26, _ = store.claim_steward_ci_comment(REPO, 26, now=srv.clock())
            self.assertIsNotNone(tok26)
            rec_restarted.reconcile_pr(REPO, 26)  # Active claim held by another worker -> skips POST!
            self.assertEqual(len(srv.posted_comments), before_c)
            store.finish_steward_ci_comment(REPO, 26, tok26 or "")
            rec_restarted.reconcile_pr(REPO, 26)  # Claim released -> posts once & persists comment_id!
            self.assertEqual(len(srv.posted_comments), before_c + 1)
            # Live CI already turned green on SHA_A -> stale failing snapshot updates to CI Green (never overwrites with stale failure)!
            srv.set_checks(REPO, SHA_A, [{"name": "ci/unit", "head_sha": SHA_A, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])
            snap26_stale = PullRequestSnapshot(repo=REPO, repo_id=101, pr_number=26, head_sha=SHA_A, state="open", draft=False, author="dev", labels=("builder:cursor",), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), check_runs=({"name": "ci/lint", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}},), comments=(), repo_policy=pol, app_bot_login="code-mower-app[bot]")
            before_patch = len(srv.patched_comments)
            rec_restarted._reconcile_pr_steward(snap26_stale, srv.prs[(REPO, 26)], verdict=GateVerdict(repo=REPO, pr_number=26, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "CI Green" in srv.patched_comments[-1][1]), (before_c + 1, before_patch + 1, True))
            # Truncated comment listing (list_issue_comments hides steward comment) falls back to persisted comment_id for BOTH failing updates AND CI Green resolution!
            saved26 = list(srv.comments[(REPO, 26)])
            srv.comments[(REPO, 26)] = []
            srv.comments[(REPO, 999)] = saved26  # Still reachable via GET /issues/comments/{id}, hidden from PR #26 list!
            srv.set_checks(REPO, SHA_A, [{"name": "ci/lint", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}}])
            rec_restarted._reconcile_pr_steward(snap26_stale, srv.prs[(REPO, 26)], verdict=GateVerdict(repo=REPO, pr_number=26, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "ci/lint" in srv.patched_comments[-1][1]), (before_c + 1, before_patch + 2, True))
            srv.set_checks(REPO, SHA_A, [{"name": "ci/lint", "head_sha": SHA_A, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])
            rec_restarted.reconcile_pr(REPO, 26)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "CI Green" in srv.patched_comments[-1][1]), (before_c + 1, before_patch + 3, True))
            before_u = len(srv.update_calls)
            srv.setup_pr(27, head_sha=SHA_A); srv.prs[(REPO, 27)]["base"]["ref"] = "release/v1"  # Non-default base fails closed!  # noqa: E702
            rec_restarted.reconcile_pr(REPO, 27)
            srv.setup_pr(25, head_sha=SHA_A)
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=None).reconcile_pr(REPO, 25)  # No durable store -> auto-update fails closed!
            self.assertEqual(len(srv.update_calls), before_u)
            # Ambiguous transport error during update_pr_branch preserves the reservation (never burns double updates)!
            srv.setup_pr(28, head_sha=SHA_A)
            rec_ambig = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            rec_ambig._client.update_pr_branch = lambda *a, **k: (_ for _ in ()).throw(GitHubAppAuthError("connection reset"))  # type: ignore[method-assign]
            rec_ambig.reconcile_pr(REPO, 28)
            self.assertEqual(store.get_steward_branch_update(REPO, 28), (1, frozenset({SHA_A})))
            # Distinct-case commit status contexts match gate semantics (never report CI Green while gate reports ci_failed)!
            srv.setup_pr(29, head_sha=SHA_A, mergeable_state="clean", checks=[])
            srv.statuses[(REPO, SHA_A)] = [{"context": "CI/Lint", "state": "success"}, {"context": "ci/lint", "state": "failure"}]
            before_c29 = len(srv.posted_comments)
            rec_restarted.reconcile_pr(REPO, 29)
            self.assertEqual((len(srv.posted_comments), "ci/lint" in srv.posted_comments[-1][1]), (before_c29 + 1, True))
            before_c30 = len(srv.posted_comments)
            # Live builder label drift, default-branch drift, OR base-ref drift before CI comment write fails closed;
            # lineage failure (resolved_builder=None) and conflicting alias mentions both omit @mention cleanly!
            pol_conflict = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"claude": "@claude-a", "claude_audit": "@claude-b"}}})
            srv.setup_pr(30, head_sha=SHA_A, mergeable_state="clean", labels=("builder:cursor",), checks=fail_a)
            confirmed30 = json.loads(json.dumps(srv.prs[(REPO, 30)]))
            snap30 = PullRequestSnapshot(repo=REPO, repo_id=101, pr_number=30, head_sha=SHA_A, state="open", draft=False, author="dev", labels=("builder:cursor",), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), check_runs=tuple(fail_a), repo_policy=pol)
            srv.prs[(REPO, 30)]["labels"] = [{"name": "builder:codex"}]
            rec_restarted._reconcile_pr_steward(snap30, confirmed30, verdict=GateVerdict(repo=REPO, pr_number=30, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            srv.prs[(REPO, 30)]["labels"] = [{"name": "builder:cursor"}]; srv.prs[(REPO, 30)]["base"]["repo"]["default_branch"] = "develop"  # noqa: E702
            rec_restarted._reconcile_pr_steward(snap30, confirmed30, verdict=GateVerdict(repo=REPO, pr_number=30, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            srv.prs[(REPO, 30)]["base"]["repo"]["default_branch"] = "main"; srv.prs[(REPO, 30)]["base"]["ref"] = "release/v2"  # noqa: E702
            rec_restarted._reconcile_pr_steward(snap30, confirmed30, verdict=GateVerdict(repo=REPO, pr_number=30, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(len(srv.posted_comments), before_c30)
            srv.prs[(REPO, 30)]["base"]["ref"] = "main"
            rec_restarted._reconcile_pr_steward(snap30, confirmed30, verdict=GateVerdict(repo=REPO, pr_number=30, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, resolved_labels=("builder:cursor",), resolved_builder=None)
            self.assertEqual((len(srv.posted_comments), "@cursor" in srv.posted_comments[-1][1]), (before_c30 + 1, False))
            srv.setup_pr(31, head_sha=SHA_A, mergeable_state="clean", labels=("builder:claude",), checks=fail_a)
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol_conflict}, state_store=store).reconcile_pr(REPO, 31)
            self.assertEqual((len(srv.posted_comments), "@claude" in srv.posted_comments[-1][1]), (before_c30 + 2, False))
            # Stale snapshot comment ID must NEVER overwrite a newer persisted comment_id when live verification aborts!
            persisted_id_26 = store.get_steward_ci_comment_id(REPO, 26)
            stale_cm = ({"id": 9999, "body": f"old\n{steward.STEWARD_CI_COMMENT_MARKER}", "user": {"login": "code-mower-app[bot]", "type": "Bot"}},)
            snap26_wrong_base = replace(snap26_stale, base_ref="other", comments=stale_cm)
            rec_restarted._reconcile_pr_steward(snap26_wrong_base, srv.prs[(REPO, 26)], verdict=GateVerdict(repo=REPO, pr_number=26, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)
            self.assertEqual(store.get_steward_ci_comment_id(REPO, 26), persisted_id_26)
            # Recorded builder lineage comment skips auto-update so head SHA never invalidates verified lineage!
            srv.setup_pr(32, head_sha=SHA_A); before_u32 = len(srv.update_calls)  # noqa: E702
            srv.comments[(REPO, 32)] = [{"id": 500, "body": "<!-- CODE_MOWER_BUILDER_LINEAGE: {} -->", "user": {"login": "owner", "type": "User"}}]
            rec_restarted.reconcile_pr(REPO, 32)
            self.assertEqual(len(srv.update_calls), before_u32)


if __name__ == "__main__":
    unittest.main()
