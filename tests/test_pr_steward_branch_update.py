"""Unit tests for PR Stewarding behind-base branch auto-update (v3.2.0 Track 2b-2b)."""

from __future__ import annotations

import json
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from code_mower import builder_lineage as lineage_core
from code_mower.github_app import GitHubAppAuthError, GitHubAppClient, InstallationToken, InstallationTokenProvider, PermissionProfileError, PullRequestSnapshot, RawHttpResponse, Reconciler, policy_parity
from code_mower.github_app.state_store import GateStateStore
from tests.test_github_app import FakeGitHubServer, _dummy_signer, _json_response, _make_config, _token_response

REPO, OTHER_REPO = "acme/widget", "acme/other"
SHA_A, SHA_B, SHA_C, SHA_D = "a" * 40, "b" * 40, "c" * 40, "d" * 40


class _StewardBranchServer(FakeGitHubServer):
    def __init__(self) -> None:
        super().__init__(profile_name="active_pr_ops", allow_actions_read=True)
        self.update_calls: list[tuple[str, dict[str, Any]]] = []
        self.update_status, self.update_headers = 202, {}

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
        return super().api_transport(method, url, headers, body, timeout)

    def setup_pr(self, pr_num: int, *, head_sha: str = SHA_A, mergeable: bool | None = True, mergeable_state: str | None = "behind", files: list[dict[str, Any]] | None = None) -> None:
        self.set_pr(REPO, pr_num, head_sha=head_sha, labels=("builder:cursor",))
        pr, fl = self.prs[(REPO, pr_num)], (files if files is not None else [{"filename": "src/app.py", "status": "modified", "additions": 3, "deletions": 1}])
        pr.update({"changed_files": len(fl), "mergeable": mergeable, "mergeable_state": mergeable_state})
        pr["head"].update({"ref": "cursor/steward-demo", "repo": {"id": 101, "full_name": REPO}})
        self.files[(REPO, pr_num)] = fl
        self.set_checks(REPO, head_sha, [{"name": "ci/unit", "head_sha": head_sha, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])


def _make_client(srv: _StewardBranchServer, *, profile_name: str = "active_pr_ops", allow_auto_merge: bool = True) -> GitHubAppClient:
    cfg = _make_config(profile_name=profile_name, repos=(REPO,), allow_actions_read=True, app_slug="code-mower-app")
    if allow_auto_merge and profile_name == "active_pr_ops":
        cfg = replace(cfg, allow_auto_merge=True)
    return GitHubAppClient(InstallationTokenProvider(cfg, transport=srv.auth_transport, signer=_dummy_signer, clock=srv.clock), transport=srv.api_transport, clock=srv.clock, sleep=srv.clock.sleep, allow_auto_merge=(allow_auto_merge and profile_name == "active_pr_ops"))


def _lineage_body(pr_num: int, head_sha: str) -> str:
    ep = lineage_core.Episode(sequence=1, repo=REPO, pr_number=pr_num, branch="cursor/steward-demo", source_lane="cursor", destination_lane="codex", expected_head=SHA_B, resulting_head=head_sha, writer_state=next(iter(lineage_core.HANDOFF_WRITER_STATES)))
    return lineage_core.render(lineage_core.Chain.from_arrivals(lineage_core.Target(REPO, pr_num, "cursor/steward-demo", head_sha), [ep]))


def _snap(pr_num: int, pol: policy_parity.RepoPolicy, **kw: Any) -> PullRequestSnapshot:
    return PullRequestSnapshot(**{**dict(repo=REPO, repo_id=101, pr_number=pr_num, head_sha=SHA_A, state="open", draft=False, author="contributor", labels=("builder:cursor",), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), repo_policy=pol), **kw})


def _run_upd(rec: Reconciler, snap: PullRequestSnapshot, pr: dict[str, Any]) -> tuple[str, str | None]:
    return rec._reconcile_pr_steward_branch_update(snap, pr, repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0)


class PrStewardBranchUpdateTests(unittest.TestCase):
    def test_client_update_pr_branch_policy_and_token_enforcement(self) -> None:
        srv = _StewardBranchServer()
        ok = InstallationToken(token="ghs_ok", expires_at=srv.clock() + 3600, permissions={"contents": "write", "pull_requests": "write"}, repositories=(REPO,))
        bad_no_pr = InstallationToken(token="ghs_bad", expires_at=srv.clock() + 3600, permissions={"contents": "write"}, repositories=(REPO,))
        bad_repo = InstallationToken(token="ghs_bad2", expires_at=srv.clock() + 3600, permissions={"contents": "write", "pull_requests": "write"}, repositories=(OTHER_REPO,))
        with self.assertRaises(PermissionProfileError):
            _make_client(srv, allow_auto_merge=False).update_pr_branch(REPO, 7, expected_head_sha=SHA_A, token_override=ok)
        with self.assertRaises(PermissionProfileError):
            _make_client(srv, profile_name="active_status_only", allow_auto_merge=False).update_pr_branch(REPO, 7, expected_head_sha=SHA_A, token_override=ok)
        cli = _make_client(srv)
        for bad in (None, bad_no_pr, bad_repo):
            with self.assertRaises(PermissionProfileError):
                cli.update_pr_branch(REPO, 7, expected_head_sha=SHA_A, token_override=bad)
        with self.assertRaises(ValueError):
            cli.update_pr_branch(REPO, 7, expected_head_sha="bad", token_override=ok)
        self.assertEqual((cli.update_pr_branch(REPO, 7, expected_head_sha=SHA_A, token_override=ok)["message"], srv.update_calls), ("Updating pull request branch.", [(f"/repos/{REPO}/pulls/7/update-branch", {"expected_head_sha": SHA_A})]))

    def test_reconciler_behind_base_cap_lineage_and_pre_ops_ordering(self) -> None:
        srv = _StewardBranchServer()
        pol = policy_parity.RepoPolicy(steward_auto_update_branch=True, owner_logins=("owner",))
        with GateStateStore(":memory:", clock=srv.clock) as store:
            rec = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            ops_called: list[int] = []
            orig_ops = rec._reconcile_active_pr_ops
            rec._reconcile_active_pr_ops = lambda snap, *a, **k: (ops_called.append(snap.pr_number), orig_ops(snap, *a, **k))[1]  # type: ignore[method-assign]
            srv.setup_pr(11, head_sha=SHA_A)
            rec.reconcile_pr(REPO, 11)
            rec.reconcile_pr(REPO, 11)  # Pending 202 window still suppresses PR ops on pre-update head!
            self.assertEqual((len(srv.update_calls), ops_called), (1, []))
            srv.clock.sleep(61.0)
            rec.reconcile_pr(REPO, 11)  # Pending window expired -> PR ops resume cleanly!
            self.assertEqual((len(srv.update_calls), ops_called), (1, [11]))
            for sha in (SHA_B, SHA_C):
                srv.setup_pr(11, head_sha=sha)
                rec.reconcile_pr(REPO, 11)
            rec2 = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            srv.setup_pr(11, head_sha=SHA_D)
            rec2.reconcile_pr(REPO, 11)
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 11)), (3, (3, frozenset({SHA_A, SHA_B, SHA_C}))))
            srv.setup_pr(12, head_sha=SHA_A, files=[{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 1, "deletions": 0}])
            srv.setup_pr(14, head_sha=SHA_A, files=[{"filename": "src/new.py", "status": "renamed", "additions": 1, "deletions": 0}])
            srv.setup_pr(15, head_sha=SHA_A)
            srv.prs[(REPO, 15)]["base"]["ref"] = "release/v1"
            srv.setup_pr(16, head_sha=SHA_A)
            for pr_n in (12, 14, 15):
                rec2.reconcile_pr(REPO, pr_n)
            Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=None).reconcile_pr(REPO, 16)
            self.assertEqual(len(srv.update_calls), 3)
            # 422 counts against cap; HTTP 429 releases slot for retry; ambiguous transport error preserves slot!
            srv.update_status = 422
            srv.setup_pr(13, head_sha=SHA_A)
            rec2.reconcile_pr(REPO, 13)
            rec2.reconcile_pr(REPO, 13)
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 13)), (4, (1, frozenset({SHA_A}))))
            srv.update_status, srv.update_headers = 429, {"retry-after": "1"}
            srv.setup_pr(18, head_sha=SHA_A)
            rec2.reconcile_pr(REPO, 18)
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 18)), (5, (0, frozenset())))
            srv.clock.sleep(2.0)
            srv.update_status, srv.update_headers = 202, {}
            rec2.reconcile_pr(REPO, 18)
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 18)), (6, (1, frozenset({SHA_A}))))
            srv.setup_pr(28, head_sha=SHA_A)
            rec_ambig = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            ambig_ops: list[int] = []
            rec_ambig._reconcile_active_pr_ops = lambda snap, *a, **k: (ambig_ops.append(snap.pr_number), None)[1]  # type: ignore[method-assign]
            rec_ambig._client.update_pr_branch = lambda *a, **k: (_ for _ in ()).throw(GitHubAppAuthError("reset"))  # type: ignore[method-assign]
            rec_ambig.reconcile_pr(REPO, 28)
            self.assertEqual((store.get_steward_branch_update(REPO, 28), ambig_ops), ((1, frozenset({SHA_A})), []))
            # Prose mentioning CODE_MOWER_BUILDER_LINEAGE does NOT block branch update; parsed authority directive (even posted post-mint!) DOES!
            srv.setup_pr(31, head_sha=SHA_A)
            srv.comments[(REPO, 31)] = [{"id": 501, "body": "Just discussing `CODE_MOWER_BUILDER_LINEAGE` in prose.", "user": {"login": "random", "type": "User"}}]
            rec2.reconcile_pr(REPO, 31)
            self.assertEqual(len(srv.update_calls), 7)
            for pr_n, body, author in ((32, _lineage_body(32, SHA_A), "owner"), (37, '<!-- CODE_MOWER_BUILDER_LINEAGE {"v":1} -->', "random")):
                srv.setup_pr(pr_n, head_sha=SHA_A)
                confirmed = json.loads(json.dumps(srv.prs[(REPO, pr_n)]))
                rec_m = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
                orig_mint = rec_m._client.token_provider.mint_auto_merge_token
                rec_m._client.token_provider.mint_auto_merge_token = lambda slug_arg, n=pr_n, b=body, a=author, m=orig_mint: (srv.comments.__setitem__((REPO, n), [{"id": 500 + n, "body": b, "user": {"login": a, "type": "User"}}]), m(slug_arg))[1]  # type: ignore[method-assign]
                self.assertEqual(_run_upd(rec_m, _snap(pr_n, pol), confirmed), ("drifted", None))
            self.assertEqual((len(srv.update_calls), store.get_steward_branch_update(REPO, 32)), (7, (0, frozenset())))
            for pr_n, mut in ((33, lambda p: p["base"].__setitem__("sha", SHA_B)), (34, lambda p: p.__setitem__("draft", True)), (35, lambda p: p.__setitem__("labels", [{"name": "builder:codex"}])), (39, lambda p: p.__setitem__("changed_files", 2))):
                srv.setup_pr(pr_n, head_sha=SHA_A)
                srv.prs[(REPO, pr_n)]["base"]["sha"] = SHA_A
                confirmed = json.loads(json.dumps(srv.prs[(REPO, pr_n)]))
                mut(srv.prs[(REPO, pr_n)])
                self.assertEqual(_run_upd(rec2, _snap(pr_n, pol, base_sha=SHA_A), confirmed), ("drifted", SHA_A))
            srv.setup_pr(36, head_sha=SHA_A)
            confirmed36 = json.loads(json.dumps(srv.prs[(REPO, 36)]))
            rec_stale = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, state_store=store)
            orig_put = rec_stale._client.update_pr_branch
            def _move_head_and_422(*a: Any, **k: Any) -> dict[str, Any]:
                srv.prs[(REPO, 36)]["head"]["sha"] = SHA_B
                srv.update_status = 422
                return orig_put(*a, **k)
            rec_stale._client.update_pr_branch = _move_head_and_422  # type: ignore[method-assign]
            self.assertEqual(_run_upd(rec_stale, _snap(36, pol), confirmed36), ("drifted", SHA_B))
            srv.update_status = 202
            srv.setup_pr(38, head_sha=SHA_A, mergeable_state="clean")
            srv.prs[(REPO, 38)]["base"]["repo"]["private"] = False
            cli_cfg, cfg_reads = _make_client(srv), []
            cli_cfg._allow_single_file_config_read = True
            cli_cfg.get_default_branch_config_text = lambda *a, **k: (cfg_reads.append(a), (_ for _ in ()).throw(GitHubAppAuthError("transient")))[1]  # type: ignore[method-assign]
            rec_cfg = Reconciler(cli_cfg, clock=srv.clock, repo_policies={}, state_store=store)
            self.assertEqual(_run_upd(rec_cfg, _snap(38, pol), srv.prs[(REPO, 38)]), ("skipped", None))
            self.assertEqual(cfg_reads, [])
            srv.prs[(REPO, 38)]["mergeable_state"] = "behind"
            self.assertEqual(_run_upd(rec_cfg, _snap(38, pol), srv.prs[(REPO, 38)]), ("skipped", None))
            self.assertEqual(len(cfg_reads), 1)
            store.try_reserve_steward_branch_update(REPO, 38, head_sha=SHA_A, now=srv.clock())
            self.assertEqual(_run_upd(rec2, _snap(38, pol), srv.prs[(REPO, 38)]), ("ambiguous", None))
