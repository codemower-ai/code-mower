"""Unit tests for PR-I2: opt-in Cloud Gate squash auto-merge (Ref #1420)."""
from __future__ import annotations

import json
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from unittest import mock

from code_mower.github_app import (DENIED_OPERATIONS, FORBIDDEN_PERMISSIONS, GATE_STATUS_CONTEXT, PROFILE_ACTIVE, PROFILE_ACTIVE_PR_OPS, PROFILE_SHADOW, GateVerdict, GitHubAPIError, GitHubAppAuthError, GitHubAppClient, InstallationTokenProvider, PermissionProfileError, RateLimitExceededError, RawHttpResponse, Reconciler, cli as github_app_cli, policy_parity, validate_granted_permissions)
from code_mower.policy_spec import AutoMergePolicy
from tests.test_github_app import FakeGitHubServer, _dummy_signer, _json_response, _make_config, _token_response

REPO, OTHER_REPO, SHA_A, MERGE_SHA = "acme/widget", "acme/other", "a" * 40, "f" * 40


class _AutoMergeServer(FakeGitHubServer):
    def __init__(self) -> None:
        super().__init__(profile_name="active_pr_ops", allow_actions_read=True)
        self.token_requests: list[dict[str, Any]] = []; self.merge_calls: list[tuple[str, dict[str, Any]]] = []; self.merge_status = 200; self.merge_headers: dict[str, str] = {}; self.override_token_payload: dict[str, Any] | None = None  # noqa: E702

    def auth_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        req = json.loads(body.decode("utf-8")) if body else {}; self.token_requests.append(req)  # noqa: E702
        exp = datetime.fromtimestamp(self.clock() + 3600, tz=timezone.utc)
        if self.override_token_payload is not None:
            return _json_response(201, {"token": "ghs_single_repo_merge", "expires_at": exp.strftime("%Y-%m-%dT%H:%M:%SZ"), **self.override_token_payload})
        req_perms = req.get("permissions") or {}
        if req_perms.get("contents") == "write":
            repos = [{"full_name": f"acme/{r}"} for r in (req.get("repositories") or ())]
            return _json_response(201, {"token": "ghs_single_repo_merge", "expires_at": exp.strftime("%Y-%m-%dT%H:%M:%SZ"), "permissions": dict(req_perms), "repository_selection": "selected", "repositories": repos})
        perms = dict(self.profile.required_permissions) | ({"actions": "read"} if self.allow_actions_read else {})
        return _token_response(expires_at=exp, permissions=perms)

    def api_transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> RawHttpResponse:
        path = url.split("https://api.github.com", 1)[1].partition("?")[0]
        tail = path.strip("/").split("/")[3:]
        if method == "PUT" and len(tail) == 3 and tail[0] == "pulls" and tail[2] == "merge":
            self.merge_calls.append((path, json.loads(body.decode("utf-8")) if body else {}))
            if self.merge_status == 200:
                return _json_response(200, {"sha": MERGE_SHA, "merged": True, "message": "Merged"})
            return _json_response(self.merge_status, {"message": "Merge failed"}, headers=self.merge_headers)
        if method == "POST" and len(tail) == 3 and tail[0] == "issues" and tail[2] in {"assignees", "comments"}:
            return _json_response(201, {"id": 999})
        return super().api_transport(method, url, headers, body, timeout)

    def setup_clean_pr(self, pr_num: int = 7, *, labels: tuple[str, ...] = ("builder:antigravity", "code-mower:auto-merge"), files: list[dict[str, Any]] | None = None, head_ref: str = "antigravity/feat-7", head_repo_full_name: str = REPO, draft: bool = False, title: str = "Add widget", mergeable: bool | None = True, mergeable_state: str | None = "clean", add_ci_and_audit: bool = True, owner_approved: bool = False) -> None:
        self.set_pr(REPO, pr_num, head_sha=SHA_A, labels=labels, draft=draft)
        pr = self.prs[(REPO, pr_num)]
        file_list = files if files is not None else [{"filename": "src/widget.py", "status": "modified", "additions": 5, "deletions": 1}]
        pr.update({"title": title, "changed_files": len(file_list), "mergeable": mergeable, "mergeable_state": mergeable_state})
        pr["head"].update({"ref": head_ref, "repo": {"id": 101 if head_repo_full_name == REPO else 999, "full_name": head_repo_full_name}})
        self.files[(REPO, pr_num)] = file_list
        if add_ci_and_audit:
            self.set_checks(REPO, SHA_A, [{"name": "ci/test", "head_sha": SHA_A, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])
            for lane in ("codex", "claude"):
                self.add_attested_audit(REPO, SHA_A, lane=lane, verdict="PASS", pr_numbers=(pr_num,))
        if owner_approved:
            self.reviews[(REPO, pr_num)] = [{"id": 501, "state": "APPROVED", "commit_id": SHA_A, "submitted_at": "2026-12-07T00:01:00Z", "user": {"login": "repo-owner"}}]


def _make_client(server: _AutoMergeServer, *, profile_name: str = "active_pr_ops", cfg_auto_merge: bool = True, client_auto_merge: bool = True, repos: tuple[str, ...] = (REPO,), repo_status_contexts: dict[str, str | None] | None = None) -> GitHubAppClient:
    cfg = _make_config(profile_name=profile_name, repos=repos, allow_actions_read=True, app_slug="code-mower-app")
    if cfg_auto_merge:
        cfg = replace(cfg, allow_auto_merge=True)
    return GitHubAppClient(InstallationTokenProvider(cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock), transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, allow_auto_merge=client_auto_merge, repo_status_contexts=repo_status_contexts)


def _policy(*, enabled: bool = True, require_label: str | None = "code-mower:auto-merge", delete_branch: bool = True, owner_logins: tuple[str, ...] = ("repo-owner",)) -> policy_parity.RepoPolicy:
    return policy_parity.RepoPolicy(owner_logins=owner_logins, auto_merge=AutoMergePolicy(enabled=enabled, method="squash", require_label=require_label, delete_branch=delete_branch))


class CloudGateAutoMergeTests(unittest.TestCase):
    def test_single_repo_uncached_token_profiles_and_cli_fail_closed(self) -> None:
        self.assertEqual((PROFILE_SHADOW.allows_merge, PROFILE_ACTIVE.allows_merge, PROFILE_ACTIVE_PR_OPS.allows_merge, "contents" in FORBIDDEN_PERMISSIONS, "merge_pull_request" in DENIED_OPERATIONS), (False, False, False, True, True))
        self.assertFalse(validate_granted_permissions(PROFILE_ACTIVE_PR_OPS, {**PROFILE_ACTIVE_PR_OPS.required_permissions, "contents": "write"}).valid)
        for frozen in (PROFILE_SHADOW, PROFILE_ACTIVE):
            self.assertRaises(GitHubAppAuthError, replace, _make_config(profile_name=frozen.name, repos=(REPO,), app_slug="code-mower-app"), allow_auto_merge=True)
        server = _AutoMergeServer()
        cfg = replace(_make_config(profile_name="active_pr_ops", repos=(REPO, OTHER_REPO), allow_actions_read=True, app_slug="code-mower-app"), allow_auto_merge=True)
        prov = InstallationTokenProvider(cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        # Control-plane get_token() NEVER requests or receives contents: write!
        cp_tok = prov.get_token(repo=REPO)
        self.assertNotIn("contents", server.token_requests[-1]["permissions"])
        self.assertNotIn("contents", cp_tok.permissions)
        # mint_auto_merge_token mints an uncached single-repo contents:write + pull_requests:write token.
        m_tok = prov.mint_auto_merge_token(REPO)
        self.assertEqual((server.token_requests[-1]["permissions"], server.token_requests[-1]["repositories"], m_tok.repositories, m_tok.permissions["contents"], m_tok.permissions["pull_requests"], prov._slots[789012].cached is cp_tok), ({"contents": "write", "pull_requests": "write", "metadata": "read"}, ["widget"], (REPO,), "write", "write", True))
        for bad_pl in (
            {"permissions": {"contents": "read", "pull_requests": "write"}, "repository_selection": "selected", "repositories": [{"full_name": REPO}]},
            {"permissions": {"contents": "write", "pull_requests": "read"}, "repository_selection": "selected", "repositories": [{"full_name": REPO}]},
            {"permissions": {"contents": "admin", "pull_requests": "write"}, "repository_selection": "selected", "repositories": [{"full_name": REPO}]},
            {"permissions": {"contents": "write", "pull_requests": "write", "issues": "write"}, "repository_selection": "selected", "repositories": [{"full_name": REPO}]},
            {"permissions": {"contents": "write", "pull_requests": "write"}, "repository_selection": "all", "repositories": [{"full_name": REPO}]},
            {"permissions": {"contents": "write", "pull_requests": "write"}, "repository_selection": "selected", "repositories": [{"full_name": REPO}, {"full_name": OTHER_REPO}]},
            {"permissions": {"contents": "write", "pull_requests": "write"}, "repository_selection": "selected", "repositories": [{"full_name": OTHER_REPO}]},
        ):
            server.override_token_payload = bad_pl
            self.assertRaises(GitHubAppAuthError, prov.mint_auto_merge_token, REPO)
        server.override_token_payload = None
        self.assertRaises(GitHubAppAuthError, InstallationTokenProvider(_make_config(profile_name="active_pr_ops", repos=(REPO,), app_slug="code-mower-app"), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock).mint_auto_merge_token, REPO)
        base_env = {github_app_cli.ENV_APP_ID: "123", github_app_cli.ENV_INSTALLATION_ID: "456", github_app_cli.ENV_APP_SLUG: "test-app", github_app_cli.ENV_PRIVATE_KEY: "dummy-pem", github_app_cli.ENV_REPO_ALLOWLIST: REPO, github_app_cli.ENV_PROFILE: "active_pr_ops"}
        parser = github_app_cli.build_parser()
        rec_off = github_app_cli._build_reconciler_from_args(parser.parse_args(["reconcile", "--once"]), env=base_env)
        rec_flag = github_app_cli._build_reconciler_from_args(parser.parse_args(["reconcile", "--once", "--allow-auto-merge"]), env=base_env)
        rec_env = github_app_cli._build_reconciler_from_args(parser.parse_args(["reconcile", "--once"]), env=base_env | {github_app_cli.ENV_ALLOW_AUTO_MERGE: "true"})
        self.assertEqual((rec_off.client.allow_auto_merge, rec_flag.client.allow_auto_merge, rec_env.client.allow_auto_merge), (False, True, True))
        for prof in ("shadow", "active"):
            self.assertRaises(GitHubAppAuthError, github_app_cli._build_reconciler_from_args, parser.parse_args(["reconcile", "--once", "--allow-auto-merge"]), env=base_env | {github_app_cli.ENV_PROFILE: prof})
            self.assertRaises(GitHubAppAuthError, github_app_cli._build_reconciler_from_args, parser.parse_args(["reconcile", "--once"]), env=base_env | {github_app_cli.ENV_PROFILE: prof, github_app_cli.ENV_ALLOW_AUTO_MERGE: "true"})

    def test_client_boundary_no_retries_and_no_ref_deletion(self) -> None:
        server = _AutoMergeServer()
        self.assertRaises(PermissionProfileError, _make_client, server, cfg_auto_merge=False, client_auto_merge=True)
        self.assertRaises(PermissionProfileError, _make_client, server, profile_name="active", cfg_auto_merge=False, client_auto_merge=True)
        cli_off = _make_client(server, cfg_auto_merge=False, client_auto_merge=False)
        self.assertRaises(PermissionProfileError, cli_off.merge_pull_request, REPO, 7, sha=SHA_A, commit_title="T (#7)", commit_message="M\n\nCODE_MOWER_BUILDER:antigravity")
        cli = _make_client(server, cfg_auto_merge=True, client_auto_merge=True)
        self.assertFalse(hasattr(cli, "delete_branch_ref"))
        res = cli.merge_pull_request(REPO, 7, sha=SHA_A, commit_title="T (#7)", commit_message="M\n\nCODE_MOWER_BUILDER:antigravity")
        self.assertEqual((res["merged"], res["sha"], len(server.merge_calls)), (True, MERGE_SHA, 1))
        # Raw PUT /merge without single-repo token_override is rejected; DELETE /git/refs/heads/... is ALWAYS denied!
        self.assertRaises(PermissionProfileError, cli.request, "PUT", f"/repos/{REPO}/pulls/7/merge", body={"sha": SHA_A, "commit_title": "T", "commit_message": "M", "merge_method": "squash"})
        self.assertRaises(PermissionProfileError, cli.merge_pull_request, REPO, 7, sha=SHA_A, commit_title="T (#7)", commit_message="M", merge_method="merge")
        self.assertRaises(PermissionProfileError, cli.request, "PUT", f"/repos/{REPO}/pulls/7/merge", body={"sha": SHA_A, "commit_title": "T", "commit_message": "M", "merge_method": "rebase"})
        for method, path, body in (("PUT", f"/repos/{REPO}/contents/README.md", {"message": "x", "content": "eA=="}), ("POST", f"/repos/{REPO}/git/commits", {"message": "x", "tree": SHA_A, "parents": []}), ("PATCH", f"/repos/{REPO}/git/refs/heads/feat/x", {"sha": SHA_A}), ("POST", f"/repos/{REPO}/releases", {"tag_name": "v1.0"}), ("DELETE", f"/repos/{REPO}/git/refs/heads/antigravity/feat-7", None), ("DELETE", f"/repos/{REPO}/git/refs/tags/v1.0", None), ("GET", f"/repos/{REPO}/git/ref/heads/antigravity/feat-7", None)):
            self.assertRaises(PermissionProfileError, cli.request, method, path, body=body)
        # Shadow-mode repo is denied BEFORE minting any contents:write token!
        before_tokens = len(server.token_requests)
        cli_shadow = _make_client(server, repo_status_contexts={REPO: None})
        self.assertRaises(PermissionProfileError, cli_shadow.merge_pull_request, REPO, 7, sha=SHA_A, commit_title="T (#7)", commit_message="M\n\nCODE_MOWER_BUILDER:antigravity")
        self.assertEqual(len(server.token_requests), before_tokens)
        # Zero blind retries on 502, 503, and 429 (both merge_pull_request and raw request with token_override).
        for status, exc_cls, hdrs in ((502, GitHubAPIError, {}), (503, GitHubAPIError, {}), (429, RateLimitExceededError, {"retry-after": "1"})):
            srv_r = _AutoMergeServer(); srv_r.merge_status = status; srv_r.merge_headers = hdrs; c_r = _make_client(srv_r)  # noqa: E702
            with self.assertRaises(exc_cls):
                c_r.merge_pull_request(REPO, 7, sha=SHA_A, commit_title="T (#7)", commit_message="M\n\nCODE_MOWER_BUILDER:antigravity")
            self.assertEqual(len(srv_r.merge_calls), 1, f"expected 1 attempt for HTTP {status}")
            if status in {502, 429}:
                srv_raw = _AutoMergeServer(); srv_raw.merge_status = status; srv_raw.merge_headers = hdrs; c_raw = _make_client(srv_raw)  # noqa: E702
                tok = c_raw.token_provider.mint_auto_merge_token(REPO)
                with self.assertRaises(exc_cls):
                    c_raw.request("PUT", f"/repos/{REPO}/pulls/7/merge", body={"sha": SHA_A, "commit_title": "T (#7)", "commit_message": "M", "merge_method": "squash"}, token_override=tok)
                self.assertEqual(len(srv_raw.merge_calls), 1, f"expected 1 raw attempt for HTTP {status}")
        for status in (405, 409):
            server.merge_status = status; out = cli.merge_pull_request(REPO, 7, sha=SHA_A, commit_title="T (#7)", commit_message="M\n\nCODE_MOWER_BUILDER:antigravity")  # noqa: E702
            self.assertEqual((out["merged"], out["status"], cli.token_provider.is_halted), (False, status, False))

    def test_reconciler_auto_merge_happy_path_alias_preservation_and_fail_closed_matrix(self) -> None:
        server = _AutoMergeServer(); server.setup_clean_pr(7)  # noqa: E702
        rec = Reconciler(_make_client(server), clock=server.clock, repo_policies={REPO: _policy()}, owner_logins=("repo-owner",), trusted_audit_app_slugs=("code-mower-app",))
        res = rec.reconcile_pr(REPO, 7)
        merge_path, merge_body = server.merge_calls[0]
        self.assertEqual((res.status, res.verdict.state if res.verdict else None, merge_path, merge_body["sha"], merge_body["merge_method"], merge_body["commit_title"], 7 in rec.checkpoint.open_prs_by_repo.get(REPO, ())), ("published", "success", f"/repos/{REPO}/pulls/7/merge", SHA_A, "squash", "Add widget (#7)", False))
        self.assertTrue(merge_body["commit_message"].endswith("\n\nCODE_MOWER_BUILDER:antigravity"))
        self.assertEqual(sum(1 for r in server.token_requests if (r.get("permissions") or {}).get("contents") == "write"), 1)
        # Aliased builder label preserves exact original token (builder:grok-bot -> CODE_MOWER_BUILDER:grok-bot, NOT cursor!).
        srv_alias = _AutoMergeServer(); srv_alias.setup_clean_pr(8, labels=("builder:grok-bot", "code-mower:auto-merge"))  # noqa: E702
        Reconciler(_make_client(srv_alias), clock=srv_alias.clock, repo_policies={REPO: _policy()}, trusted_audit_app_slugs=("code-mower-app",)).reconcile_pr(REPO, 8)
        self.assertTrue(srv_alias.merge_calls[0][1]["commit_message"].endswith("\n\nCODE_MOWER_BUILDER:grok-bot"))
        cases: list[tuple[str, dict[str, Any], policy_parity.RepoPolicy, Any]] = [
            ("disabled", {}, _policy(enabled=False), None),
            ("protected_workflow_owner_approved", {"files": [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 2, "deletions": 0}], "owner_approved": True}, _policy(), None),
            ("protected_policy_owner_approved", {"files": [{"filename": ".code-mower/policy.yml", "status": "modified", "additions": 2, "deletions": 0}], "owner_approved": True}, _policy(), None),
            ("gate_code_owner_approved", {"files": [{"filename": "src/code_mower/github_app/reconciler.py", "status": "modified", "additions": 2, "deletions": 0}], "owner_approved": True}, _policy(), None),
            ("owner_decision_hold", {"labels": ("builder:antigravity", "code-mower:auto-merge", "owner-decision")}, _policy(), None),
            ("custom_owner_hold", {"labels": ("builder:antigravity", "code-mower:auto-merge", "hold-for-owner")}, replace(_policy(), pr_ops_config={"owner_surface": {"needs_owner_label": "hold-for-owner"}}), None),
            ("missing_require_label", {"labels": ("builder:antigravity",)}, _policy(require_label="code-mower:auto-merge"), None),
            ("fork_pr", {"head_repo_full_name": "forker/widget"}, _policy(), None),
            ("draft_pr", {"draft": True}, _policy(), None),
            ("unclean_mergeable_state", {"mergeable_state": "dirty"}, _policy(), None),
            ("unknown_mergeability", {"mergeable": None, "mergeable_state": "unknown"}, _policy(), None),
            ("mergeable_false", {"mergeable": False}, _policy(), None),
            ("verdict_not_success", {"add_ci_and_audit": False}, _policy(), None),
            ("ambiguous_builders", {"labels": ("builder:antigravity", "builder:claude", "code-mower:auto-merge")}, _policy(), None),
            ("conflicting_alias_builders", {"labels": ("builder:grok-bot", "builder:cursor", "code-mower:auto-merge")}, _policy(), None),
            ("missing_builder_provenance", {"labels": ("code-mower:auto-merge",)}, _policy(), lambda s: GateVerdict(s.repo, s.pr_number, s.head_sha, "success", "forced", reasons=("gate_passed",))),
        ]
        for name, pr_kw, pol, custom_eval in cases:
            with self.subTest(case=name):
                srv = _AutoMergeServer(); srv.setup_clean_pr(9, **pr_kw)  # noqa: E702
                Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol}, owner_logins=("repo-owner",), evaluator=custom_eval, trusted_audit_app_slugs=("code-mower-app",)).reconcile_pr(REPO, 9)
                self.assertEqual((srv.merge_calls, sum(1 for r in srv.token_requests if (r.get("permissions") or {}).get("contents") == "write")), ([], 0), f"expected 0 merges & 0 write tokens for {name}")
        for status in (405, 409):
            with self.subTest(merge_status=status):
                srv = _AutoMergeServer(); srv.merge_status = status; srv.setup_clean_pr(10); c = _make_client(srv)  # noqa: E702
                out = Reconciler(c, clock=srv.clock, repo_policies={REPO: _policy()}, trusted_audit_app_slugs=("code-mower-app",)).reconcile_pr(REPO, 10)
                self.assertEqual((out.status, out.verdict.state if out.verdict else None, len(srv.merge_calls), c.token_provider.is_halted), ("published", "success", 1, False))
                self.assertEqual([(ctx, st["state"]) for _r, _sha, st in srv.posted_statuses if (ctx := st["context"]) == GATE_STATUS_CONTEXT], [(GATE_STATUS_CONTEXT, "success")])
        for hook in (
            lambda srv, _rec: srv.prs[(REPO, 12)].__setitem__("labels", [{"name": "builder:antigravity"}]),
            lambda srv, _rec: srv.prs[(REPO, 12)]["labels"].append({"name": "needs-gemini-audit"}),
            lambda srv, _rec: srv.reviews.__setitem__((REPO, 12), [{"id": 601, "state": "CHANGES_REQUESTED", "commit_id": SHA_A, "submitted_at": "2026-12-07T00:05:00Z", "user": {"login": "repo-owner"}}]),
            lambda _srv, rec: rec._policy_generations.__setitem__(REPO, rec._policy_generations.get(REPO, 0) + 1),
        ):
            srv_r = _AutoMergeServer(); srv_r.setup_clean_pr(12)  # noqa: E702
            rec_r = Reconciler(_make_client(srv_r), clock=srv_r.clock, repo_policies={REPO: _policy()}, owner_logins=("repo-owner",), trusted_audit_app_slugs=("code-mower-app",))
            with mock.patch.object(rec_r, "_reconcile_active_pr_ops", side_effect=lambda *_a, _h=hook, _s=srv_r, _r=rec_r, **_kw: _h(_s, _r)):
                rec_r.reconcile_pr(REPO, 12)
            self.assertEqual(srv_r.merge_calls, [])


        # Reviews are fetched BEFORE live_pr; mutations during review retrieval (label or updated_at drift) abort merge.
        for drift in (lambda s: s.prs[(REPO, 13)]["labels"].append({"name": "needs-owner"}), lambda s: s.prs[(REPO, 13)].__setitem__("updated_at", "2026-12-07T00:09:00Z")):
            srv_d = _AutoMergeServer(); srv_d.setup_clean_pr(13); c_d = _make_client(srv_d); order: list[str] = []  # noqa: E702
            orig_rev, orig_pr = c_d.list_pull_reviews, c_d.get_pull_request
            def _rev(r: str, n: int, _o=orig_rev, _d=drift, _s=srv_d, _ord=order) -> list[dict[str, Any]]:
                _ord.append("reviews")
                if _ord.count("reviews") == 2: _d(_s)  # noqa: E701
                return _o(r, n)
            def _pr(r: str, n: int, _o=orig_pr, _ord=order, **kw: Any) -> dict[str, Any] | None:
                _ord.append("pr")
                return _o(r, n, **kw)
            with mock.patch.object(c_d, "list_pull_reviews", side_effect=_rev), mock.patch.object(c_d, "get_pull_request", side_effect=_pr):
                Reconciler(c_d, clock=srv_d.clock, repo_policies={REPO: _policy()}, owner_logins=("repo-owner",), trusted_audit_app_slugs=("code-mower-app",)).reconcile_pr(REPO, 13)
            self.assertEqual((srv_d.merge_calls, order[-2:]), ([], ["reviews", "pr"]))


if __name__ == "__main__":
    unittest.main()
