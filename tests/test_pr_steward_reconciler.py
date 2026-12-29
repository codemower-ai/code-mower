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
        self.commits_override: dict[int, list[dict[str, Any]]] = {}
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
            hit = next((it for items in self.comments.values() for it in items if it.get("id") == int(tail[2])), None)
            if hit is None:
                return _json_response(404, {"message": "Not Found"})
            if method == "PATCH":
                hit["body"] = pl["body"]
                self.patched_comments.append((int(tail[2]), pl["body"]))
            return _json_response(200, hit)
        if method == "GET" and len(tail) == 3 and tail[0] == "pulls" and tail[2] in {"commits", "reviews"}:
            pr_n = int(tail[1])
            return _json_response(200, [] if tail[2] == "reviews" else self.commits_override.get(pr_n, [{"sha": self.prs[(REPO, pr_n)]["head"]["sha"], "commit": {"message": self.commit_messages.get(pr_n, "feat: x")}}]))
        return super().api_transport(method, url, headers, body, timeout)

    def setup_pr(self, pr_num: int, *, head_sha: str = SHA_A, labels: tuple[str, ...] = ("builder:cursor",), checks: list[dict[str, Any]] | None = None, commits: int | None = 1) -> None:
        self.set_pr(REPO, pr_num, head_sha=head_sha, labels=labels)
        if commits is not None:
            self.prs[(REPO, pr_num)]["commits"] = commits
        self.prs[(REPO, pr_num)]["head"].update({"ref": "cursor/steward-demo", "repo": {"id": 101, "full_name": REPO}})
        self.files[(REPO, pr_num)] = [{"filename": "src/app.py", "status": "modified", "additions": 3, "deletions": 1}]
        self.set_checks(REPO, head_sha, checks if checks is not None else [{"name": "ci/unit", "head_sha": head_sha, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])


def _make_client(srv: _StewardCommentServer) -> GitHubAppClient:
    cfg = _make_config(profile_name="active_pr_ops", repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app")
    return GitHubAppClient(InstallationTokenProvider(cfg, transport=srv.auth_transport, signer=_dummy_signer, clock=srv.clock), transport=srv.api_transport, clock=srv.clock, sleep=srv.clock.sleep)


def _snap(pr_num: int, pol: policy_parity.RepoPolicy, **kw: Any) -> PullRequestSnapshot:
    return PullRequestSnapshot(**{**dict(repo=REPO, repo_id=101, pr_number=pr_num, head_sha=SHA_A, state="open", draft=False, author="contributor", labels=("builder:cursor",), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), check_runs=tuple(FAIL_A), repo_policy=pol, app_bot_login="code-mower-app[bot]"), **kw})


def _run(rec: Reconciler, snap: PullRequestSnapshot, pr: dict[str, Any], **kw: Any) -> str:
    return rec._reconcile_pr_steward_ci_comments(snap, pr, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, **kw)


class PrStewardCiCommentsTests(unittest.TestCase):
    def test_rolling_lifecycle_alias_and_mention_guards(self) -> None:
        srv = _StewardCommentServer()
        pol = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"cursor": "@cursor"}}})
        with GateStateStore(":memory:", clock=srv.clock) as store:
            rec = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store, trusted_audit_app_slugs=("code-mower-app",))
            srv.setup_pr(11, head_sha=SHA_A, checks=FAIL_A)
            rec.reconcile_pr(REPO, 11)
            rec.reconcile_pr(REPO, 11)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "@cursor" in srv.posted_comments[0][1], "actions/runs/77" in srv.posted_comments[0][1]), (1, 0, True, True))
            srv.setup_pr(11, head_sha=SHA_B, checks=[{"name": "ci/unit", "head_sha": SHA_B, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])
            rec.reconcile_pr(REPO, 11)
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "CI Green" in srv.patched_comments[-1][1]), (1, 1, True))
            pol_alias = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"lanes": {"codex": {"author_lane": "codex"}}, "builder_identity": {"labels": {"builder:custom-bot": "cursor"}, "fix_round_mentions": {"cursor": "@cursor", "codex": "@codex"}}})
            srv.setup_pr(20, head_sha=SHA_A, labels=("builder:cursor",), checks=FAIL_A)
            srv.prs[(REPO, 20)]["head"]["ref"] = "feat/label-only-with-lanes"
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol_alias}, state_store=store).reconcile_pr(REPO, 20, event_action="edited")
            self.assertEqual((len(srv.posted_comments), srv.posted_comments[-1][0], "@cursor" in srv.posted_comments[-1][1]), (2, f"/repos/{REPO}/issues/20/comments", True))
            pol_conflict = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"claude": "@claude-a", "claude_audit": "@claude-b"}}})
            srv.setup_pr(21, head_sha=SHA_A, labels=("builder:claude",), checks=FAIL_A)
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol_conflict}, state_store=store).reconcile_pr(REPO, 21)
            self.assertEqual((len(srv.posted_comments), "@claude" in srv.posted_comments[-1][1]), (3, False))
            srv.setup_pr(22, head_sha=SHA_A, checks=FAIL_A)
            srv.commit_messages[22] = "feat: x\n\nCODE_MOWER_BUILDER:codex"
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol_alias}, state_store=store).reconcile_pr(REPO, 22, event_action="edited")
            self.assertEqual((len(srv.posted_comments), "@codex" in srv.posted_comments[-1][1], "@cursor" in srv.posted_comments[-1][1]), (4, True, False))
            srv.setup_pr(24, head_sha=SHA_A, labels=(), checks=FAIL_A)
            srv.commit_messages[24] = "feat: y\n\nCODE_MOWER_BUILDER:cursor"
            rec.reconcile_pr(REPO, 24)
            self.assertEqual((len(srv.posted_comments), "@cursor" in srv.posted_comments[-1][1]), (5, True))

    def test_fail_closed_drift_claims_deleted_recovery_and_housekeeping(self) -> None:
        srv = _StewardCommentServer()
        pol = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"cursor": "@cursor"}}})
        with GateStateStore(":memory:", clock=srv.clock) as store:
            rec = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store, trusted_audit_app_slugs=("code-mower-app",))
            srv.setup_pr(19, head_sha=SHA_B)
            _run(rec, _snap(19, pol), srv.prs[(REPO, 19)])
            srv.setup_pr(23, head_sha=SHA_A, checks=FAIL_A)
            confirmed23 = json.loads(json.dumps(srv.prs[(REPO, 23)]))
            for mut in (lambda p: p.__setitem__("draft", True), lambda p: p.pop("draft", None), lambda p: p.__setitem__("labels", [{"name": "builder:codex"}]), lambda p: p["base"].__setitem__("ref", "release/v2"), lambda p: p["base"]["repo"].__setitem__("default_branch", "develop"), lambda p: p["head"].__setitem__("ref", "codex/renamed")):
                srv.prs[(REPO, 23)] = json.loads(json.dumps(confirmed23))
                mut(srv.prs[(REPO, 23)])
                _run(rec, _snap(23, pol), confirmed23)
            srv.prs[(REPO, 23)] = json.loads(json.dumps(confirmed23))
            rec_pol = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            rec_pol._repo_policies[REPO] = policy_parity.RepoPolicy(steward_surface_ci_failures=False)
            _run(rec_pol, _snap(23, pol), confirmed23)
            self.assertEqual(len(srv.posted_comments), 0)
            srv.setup_pr(26, head_sha=SHA_A, checks=FAIL_A)
            srv.comments[(REPO, 26)] = [{"id": 500, "body": "<!-- CODE_MOWER_BUILDER_LINEAGE {\"v\":1} -->", "user": {"login": "owner"}}]
            _run(rec, _snap(26, pol, comments=()), srv.prs[(REPO, 26)])
            self.assertEqual(len(srv.posted_comments), 0)
            srv.comments[(REPO, 26)] = []
            tok26, _ = store.claim_steward_ci_comment(REPO, 26, min_snapshot_ts=srv.clock() - 2.0, now=srv.clock())
            rec.reconcile_pr(REPO, 26)
            self.assertEqual((len(srv.posted_comments), store.verify_steward_ci_comment_claim(REPO, 26, tok26 or "", now=srv.clock()), rec._pr_poll_freshness[f"{REPO}#26"][2]), (0, False, "code-mower/gate:steward_ci_comment_retry"))
            store.finish_steward_ci_comment(REPO, 26, tok26 or "")
            rec.reconcile_pr(REPO, 26)
            persisted_26 = store.get_steward_ci_comment_id(REPO, 26)
            self.assertEqual((len(srv.posted_comments), persisted_26 is not None), (1, True))
            stale_cm = ({"id": 9999, "body": f"old\n{steward.STEWARD_CI_COMMENT_MARKER}", "user": {"login": "code-mower-app[bot]", "type": "Bot"}},)
            _run(rec, _snap(26, pol, base_ref="other", comments=stale_cm), srv.prs[(REPO, 26)])
            self.assertEqual(store.get_steward_ci_comment_id(REPO, 26), persisted_26)
            saved_26 = list(srv.comments[(REPO, 26)])
            srv.comments[(REPO, 999)], srv.comments[(REPO, 26)] = saved_26, []
            older_ts = srv.clock() - 5.0
            lint_fail = ({"name": "ci/lint", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}},)
            _run(rec, _snap(26, pol, check_runs=lint_fail, comments=()), srv.prs[(REPO, 26)])
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "ci/lint" in srv.patched_comments[-1][1]), (1, 1, True))
            hk_pass = ({"name": "labeler", "head_sha": SHA_A, "status": "completed", "conclusion": "success", "details_url": "https://github.com/acme/widget/actions/runs/77", "app": {"slug": "github-actions"}},)
            _run(rec, _snap(26, pol, check_runs=hk_pass, comments=(), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 26)], snapshot_started_at=older_ts)
            self.assertEqual(len(srv.patched_comments), 1)
            _run(rec, _snap(26, pol, check_runs=hk_pass, comments=(), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 26)])
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), "CI Green" in srv.patched_comments[-1][1]), (1, 2, True))
            tok_clr, _ = store.claim_steward_ci_comment(REPO, 26, now=srv.clock())
            store.finish_steward_ci_comment(REPO, 26, tok_clr or "", clear_comment_id=True, now=srv.clock())
            _run(rec, _snap(26, pol, check_runs=lint_fail, comments=tuple(saved_26)), srv.prs[(REPO, 26)])
            self.assertEqual((len(srv.posted_comments), len(srv.patched_comments), store.get_steward_ci_comment_id(REPO, 26)), (1, 3, persisted_26))
            srv.comments[(REPO, 999)] = []
            _run(rec, _snap(26, pol, comments=()), srv.prs[(REPO, 26)])
            newest_26 = store.get_steward_ci_comment_id(REPO, 26)
            self.assertEqual((len(srv.posted_comments), newest_26 != persisted_26), (2, True))
            older_cm = {"id": (newest_26 or 0) - 1, "body": f"stale\n{steward.STEWARD_CI_COMMENT_MARKER}", "issue_url": f"https://api.github.com/repos/{REPO}/issues/26", "user": {"login": "code-mower-app[bot]", "type": "Bot"}}
            srv.comments[(REPO, 26)].insert(0, older_cm)
            tok_sup, _ = store.claim_steward_ci_comment(REPO, 26, now=srv.clock())
            store.finish_steward_ci_comment(REPO, 26, tok_sup or "", comment_id=older_cm["id"])
            _run(rec, _snap(26, pol, check_runs=lint_fail, comments=(older_cm,)), srv.prs[(REPO, 26)])
            self.assertEqual((store.get_steward_ci_comment_id(REPO, 26), srv.patched_comments[-1][0]), (newest_26, newest_26))
            cli_cfg, cfg_reads = _make_client(srv), []
            cli_cfg._allow_single_file_config_read = True
            cli_cfg.get_default_branch_policy_text = lambda *a, **k: (cfg_reads.append(k.get("repo_private")), ("version: 2\nsteward:\n  surface_ci_failures: true\n", ".code-mower/policy.yml", SHA_A))[1]  # type: ignore[method-assign]
            rec_cfg = Reconciler(cli_cfg, clock=srv.clock, repo_policies={}, state_store=store)
            srv.prs[(REPO, 26)]["base"]["repo"]["private"] = False
            _run(rec_cfg, _snap(26, pol, check_runs=lint_fail, comments=tuple(srv.comments[(REPO, 26)])), srv.prs[(REPO, 26)])
            srv.prs[(REPO, 26)]["base"]["repo"].pop("private", None)
            _run(rec_cfg, _snap(26, pol, check_runs=hk_pass, comments=tuple(srv.comments[(REPO, 26)]), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 26)])
            self.assertEqual(cfg_reads, [])
            srv.setup_pr(27, head_sha=SHA_A)
            _run(rec, _snap(27, pol, check_runs=(), comments=()), srv.prs[(REPO, 27)], snapshot_started_at=srv.clock())
            _run(rec, _snap(27, pol, comments=()), srv.prs[(REPO, 27)], snapshot_started_at=srv.clock() - 5.0)
            self.assertEqual(len(srv.posted_comments), 2)
            srv.clock.advance(10.0)
            _run(rec, _snap(26, pol, check_runs=lint_fail, comments=tuple(srv.comments[(REPO, 26)])), srv.prs[(REPO, 26)], snapshot_started_at=srv.clock())
            patches_before = len(srv.patched_comments)
            _run(rec, _snap(26, pol, check_runs=hk_pass, comments=tuple(srv.comments[(REPO, 26)]), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 26)], snapshot_started_at=srv.clock() - 5.0)
            srv.clock.advance(5.0)
            pend_checks = ({"name": "ci/unit", "head_sha": SHA_A, "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}},)
            _run(rec, _snap(26, pol, check_runs=pend_checks, comments=tuple(srv.comments[(REPO, 26)])), srv.prs[(REPO, 26)], snapshot_started_at=srv.clock())
            _run(rec, _snap(26, pol, check_runs=hk_pass, comments=tuple(srv.comments[(REPO, 26)]), verified_non_housekeeping_workflows={77: 555}), srv.prs[(REPO, 26)], snapshot_started_at=srv.clock() - 2.0)
            self.assertEqual(len(srv.patched_comments), patches_before)
            dedup_snap = _snap(27, pol, check_runs=(), commit_statuses=({"context": "CI/Build", "state": "success"}, {"context": "ci/build", "state": "failure"}))
            self.assertEqual(len(rec._summarize_snapshot_ci_for_steward(dedup_snap)[0]), 1)
            srv.comments[(REPO, 26)] = []
            cli_list_err = _make_client(srv)
            cli_list_err.list_issue_comments = lambda *a, **k: (_ for _ in ()).throw(GitHubAPIError("GET", "/comments", 500, "err"))  # type: ignore[method-assign]
            srv.clock.advance(5.0)
            _run(Reconciler(cli_list_err, clock=srv.clock, repo_policies={REPO: pol}, state_store=store), _snap(26, pol, comments=()), srv.prs[(REPO, 26)], snapshot_started_at=srv.clock())
            _run(rec, _snap(26, pol, comments=()), srv.prs[(REPO, 26)], snapshot_started_at=srv.clock() - 2.0)
            self.assertEqual((len(srv.posted_comments), store.get_steward_ci_comment_id(REPO, 26)), (2, None))

    def test_incomplete_commit_history_withholds_mention_and_busy_claim_preserves_newer_observation(self) -> None:
        srv = _StewardCommentServer()
        pol = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"cursor": "@cursor"}}})
        with GateStateStore(":memory:", clock=srv.clock) as store:
            rec = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store, trusted_audit_app_slugs=("code-mower-app",))
            # Missing, zero, bool, empty, truncated, duplicate-SHA, invalid-SHA, and head-mismatch commit histories must withhold @mentions.
            msg = "feat: x\n\nCODE_MOWER_BUILDER:cursor"
            bad_cases: tuple[tuple[int, Any, list[dict[str, Any]]], ...] = (
                (31, None, [{"sha": SHA_A, "commit": {"message": msg}}]),
                (32, 0, []),
                (33, True, [{"sha": SHA_A, "commit": {"message": msg}}]),
                (34, 2, [{"sha": SHA_A, "commit": {"message": msg}}]),
                (35, 2, [{"sha": SHA_A, "commit": {"message": msg}}, {"sha": SHA_A, "commit": {"message": msg}}]),
                (36, 2, [{"sha": "not-a-sha", "commit": {"message": msg}}, {"sha": SHA_A, "commit": {"message": msg}}]),
                (37, 1, [{"sha": SHA_B, "commit": {"message": msg}}]),
            )
            for pr_n, cnt, rows in bad_cases:
                prev_n = len(srv.posted_comments)
                srv.setup_pr(pr_n, head_sha=SHA_A, checks=FAIL_A, commits=cnt)
                srv.commits_override[pr_n] = rows
                rec.reconcile_pr(REPO, pr_n)
                self.assertEqual((len(srv.posted_comments), srv.posted_comments[-1][0], "@cursor" in srv.posted_comments[-1][1]), (prev_n + 1, f"/repos/{REPO}/issues/{pr_n}/comments", False))
            # Positive control: complete distinct 2-commit history ending at head_sha resolves @cursor.
            prev_ok = len(srv.posted_comments)
            srv.setup_pr(38, head_sha=SHA_A, checks=FAIL_A, commits=2)
            srv.commits_override[38] = [{"sha": SHA_B, "commit": {"message": msg}}, {"sha": SHA_A, "commit": {"message": msg}}]
            rec.reconcile_pr(REPO, 38)
            self.assertEqual((len(srv.posted_comments), srv.posted_comments[-1][0], "@cursor" in srv.posted_comments[-1][1]), (prev_ok + 1, f"/repos/{REPO}/issues/38/comments", True))
            # Same fail-closed check applies directly in _reconcile_active_pr_ops when lanes + builder_identity are configured.
            pol_lanes = policy_parity.RepoPolicy(steward_surface_ci_failures=True, pr_ops_config={"lanes": {"codex": {"author_lane": "codex"}}, "builder_identity": {"fix_round_mentions": {"cursor": "@cursor"}}})
            rec_lanes = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol_lanes}, state_store=store)
            srv.setup_pr(39, head_sha=SHA_A, checks=FAIL_A, commits=None)
            srv.commits_override[39] = [{"sha": SHA_A, "commit": {"message": msg}}]
            ops_kw = dict(source="poll", delivery_id="", event_action="poll", previous_head_sha="", base_ref_changed=False, label_name="")
            self.assertIsNone(rec_lanes._reconcile_active_pr_ops(_snap(39, pol_lanes), srv.prs[(REPO, 39)], **ops_kw)[1])
            srv.prs[(REPO, 39)]["commits"] = 1
            self.assertEqual(rec_lanes._reconcile_active_pr_ops(_snap(39, pol_lanes), srv.prs[(REPO, 39)], **ops_kw)[1], "cursor")
            # Local inflight busy claim: newer observation fences local + store claim and returns retry; strictly older observation is a no-op.
            srv.setup_pr(40, head_sha=SHA_A, checks=FAIL_A)
            tok40, _ = store.claim_steward_ci_comment(REPO, 40, min_snapshot_ts=srv.clock() - 2.0, now=srv.clock())
            rec._steward_comment_inflight[(REPO, 40)] = srv.clock() - 2.0
            self.assertEqual(_run(rec, _snap(40, pol, comments=()), srv.prs[(REPO, 40)], snapshot_started_at=srv.clock() - 5.0), "done")
            self.assertTrue(store.verify_steward_ci_comment_claim(REPO, 40, tok40 or "", now=srv.clock()))
            self.assertEqual(_run(rec, _snap(40, pol, comments=()), srv.prs[(REPO, 40)], snapshot_started_at=srv.clock()), "retry")
            self.assertEqual((store.verify_steward_ci_comment_claim(REPO, 40, tok40 or "", now=srv.clock()), rec._steward_comment_inflight[(REPO, 40)]), (False, srv.clock()))
            rec._steward_comment_inflight.pop((REPO, 40), None)
            store.finish_steward_ci_comment(REPO, 40, tok40 or "", now=srv.clock())
            # After old claim releases, retry at the same timestamp succeeds and posts the comment.
            self.assertEqual(_run(rec, _snap(40, pol, comments=()), srv.prs[(REPO, 40)], snapshot_started_at=srv.clock()), "written")
            self.assertIn("@cursor", srv.posted_comments[-1][1])
            # Green snapshot arriving while an older first-POST claim is active advances watermark and returns retry instead of settling.
            srv.setup_pr(41, head_sha=SHA_B)
            [srv.add_attested_audit(REPO, SHA_B, lane=ln, verdict="PASS", pr_numbers=(41,)) for ln in ("codex", "claude")]
            tok41, _ = store.claim_steward_ci_comment(REPO, 41, min_snapshot_ts=srv.clock() - 2.0, now=srv.clock())
            rec.reconcile_pr(REPO, 41)
            self.assertEqual((store.verify_steward_ci_comment_claim(REPO, 41, tok41 or "", now=srv.clock()), rec._pr_poll_freshness[f"{REPO}#41"][2]), (False, "code-mower/gate:steward_ci_comment_retry"))
            store.finish_steward_ci_comment(REPO, 41, tok41 or "", now=srv.clock())
            rec.reconcile_pr(REPO, 41)
            self.assertEqual(rec._pr_poll_freshness[f"{REPO}#41"][2], "code-mower/gate:success")
            # A concurrent POST that completes between initial comment-ID read and noop check forces retry (never settles).
            srv.setup_pr(42, head_sha=SHA_B)
            orig_obs = store.record_steward_ci_observed
            def _finish_post_midway(r: str, n: int, *, observed_at: float) -> None:
                orig_obs(r, n, observed_at=observed_at)
                if n == 42:
                    t42, _ = store.claim_steward_ci_comment(r, n, min_snapshot_ts=observed_at, now=srv.clock())
                    store.finish_steward_ci_comment(r, n, t42 or "", comment_id=999, wrote_comment=True, now=srv.clock())
            store.record_steward_ci_observed = _finish_post_midway  # type: ignore[method-assign]
            self.assertEqual(_run(rec, _snap(42, pol, head_sha=SHA_B, check_runs=({"name": "ci/unit", "head_sha": SHA_B, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}},), comments=()), srv.prs[(REPO, 42)]), "retry")
            store.record_steward_ci_observed = orig_obs  # type: ignore[method-assign]
            # Permanent API errors (403) settle as done while transient 500s return retry; non-int live commits (bool/float) reject mentions.
            srv.setup_pr(43, head_sha=SHA_A, checks=FAIL_A)
            for status, exp_res in ((403, "done"), (500, "retry")):
                cli_e = _make_client(srv)
                cli_e.post_managed_issue_comment = lambda *a, s=status, **k: (_ for _ in ()).throw(GitHubAPIError("POST", "/comments", s, "err"))  # type: ignore[method-assign]
                self.assertEqual(_run(Reconciler(cli_e, clock=srv.clock, repo_policies={REPO: pol}, state_store=store), _snap(43, pol, comments=()), srv.prs[(REPO, 43)]), exp_res)
            for bad_live in (True, 1.0):
                srv.setup_pr(44, head_sha=SHA_A, checks=FAIL_A)
                conf44 = json.loads(json.dumps(srv.prs[(REPO, 44)]))
                srv.prs[(REPO, 44)]["commits"] = bad_live
                self.assertEqual(_run(rec, _snap(44, pol, comments=()), conf44), "retry")
            self.assertFalse(any(p.endswith("/issues/44/comments") for p, _ in srv.posted_comments))
            # Concurrent PATCH finishing after snapshot_started_at triggers retry on matching-body no-op; transient before_patch failure returns retry.
            srv.setup_pr(45, head_sha=SHA_A, checks=FAIL_A)
            rec.reconcile_pr(REPO, 45)
            snap45_ts = srv.clock()
            srv.clock.advance(2.0)
            t45, _ = store.claim_steward_ci_comment(REPO, 45, min_snapshot_ts=snap45_ts, now=srv.clock())
            store.finish_steward_ci_comment(REPO, 45, t45 or "", comment_id=srv.comments[(REPO, 45)][0]["id"], wrote_comment=True, now=srv.clock())
            self.assertEqual(_run(rec, _snap(45, pol, comments=tuple(srv.comments[(REPO, 45)])), srv.prs[(REPO, 45)], snapshot_started_at=snap45_ts), "retry")
            self.assertEqual(_run(rec, _snap(45, pol, comments=tuple(srv.comments[(REPO, 45)])), srv.prs[(REPO, 45)], snapshot_started_at=srv.clock()), "done")
            cli_bp = _make_client(srv)
            orig_get_bp, bp_calls = cli_bp.get_pull_request, [0]
            cli_bp.get_pull_request = lambda *a, **k: (bp_calls.__setitem__(0, bp_calls[0] + 1), (_ for _ in ()).throw(GitHubAPIError("GET", "/pulls/45", 500, "err")) if bp_calls[0] == 2 else orig_get_bp(*a, **k))[1]  # type: ignore[method-assign]
            self.assertEqual(_run(Reconciler(cli_bp, clock=srv.clock, repo_policies={REPO: pol}, state_store=store), _snap(45, pol, check_runs=({"name": "ci/unit", "head_sha": SHA_A, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}},), comments=tuple(srv.comments[(REPO, 45)])), srv.prs[(REPO, 45)], snapshot_started_at=srv.clock()), "retry")
