"""Unit tests for PR Stewarding Loop (v3.2.0 Track 2b)."""

from __future__ import annotations

import json, unittest  # noqa: E401
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from code_mower import config as cm_config, policy_spec
from code_mower.github_app import GateVerdict, GitHubAppClient, InstallationToken, InstallationTokenProvider, PermissionProfileError, PullRequestSnapshot, RawHttpResponse, Reconciler, policy_parity, steward
from tests.test_github_app import FakeGitHubServer, _dummy_signer, _json_response, _make_config, _token_response

REPO, OTHER_REPO = "acme/widget", "acme/other"
SHA_A, SHA_B, SHA_C, SHA_D = "a" * 40, "b" * 40, "c" * 40, "d" * 40


class _StewardServer(FakeGitHubServer):
    def __init__(self) -> None:
        super().__init__(profile_name="active_pr_ops", allow_actions_read=True)
        self.update_calls: list[tuple[str, dict[str, Any]]] = []; self.posted_comments: list[tuple[str, str]] = []; self.patched_comments: list[tuple[int, str]] = []  # noqa: E702
        self.update_status, self._next_cid = 202, 500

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
            return _json_response(202, {"message": "Updating pull request branch."}) if self.update_status == 202 else _json_response(self.update_status, {"message": "conflict"})
        if method == "POST" and len(tail) == 3 and tail[0] == "issues" and tail[2] == "comments":
            self._next_cid += 1
            cm = {"id": self._next_cid, "body": pl["body"], "user": {"login": "code-mower-app[bot]", "type": "Bot"}}
            self.posted_comments.append((path, pl["body"])); self.comments.setdefault((REPO, int(tail[1])), []).append(cm)  # noqa: E702
            return _json_response(201, cm)
        if method in {"GET", "PATCH"} and len(tail) == 3 and tail[0] == "issues" and tail[1] == "comments":
            cid = int(tail[2])
            hit = next((it for items in self.comments.values() for it in items if it.get("id") == cid), None)
            if hit is None: return _json_response(404, {"message": "Not Found"})  # noqa: E701
            if method == "PATCH": hit["body"] = pl["body"]; self.patched_comments.append((cid, pl["body"]))  # noqa: E701, E702
            return _json_response(200, hit)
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


class PrStewardTests(unittest.TestCase):
    def test_plan_behind_base_update_guards(self) -> None:
        base: dict[str, Any] = dict(enabled=True, repo_mode="active", is_open=True, is_draft=False, is_fork=False, mergeable=True, mergeable_state="behind", head_sha=SHA_A, has_protected_paths=False, recent_update_count=0, max_updates_per_pr=3)
        ok = steward.plan_behind_base_update(**base)
        self.assertEqual((ok.should_update, ok.reason, ok.expected_head_sha), (True, "behind_base_conflict_free", SHA_A))
        for overrides, reason in (({"enabled": False}, "disabled"), ({"repo_mode": "shadow"}, "repo_not_active"), ({"is_open": False}, "pr_not_open"), ({"is_draft": True}, "draft_pr"), ({"is_fork": True}, "fork_pr"), ({"has_protected_paths": True}, "protected_paths"), ({"head_sha": "bad"}, "invalid_head_sha"), ({"mergeable": False}, "not_mergeable"), ({"mergeable": None}, "not_mergeable"), ({"mergeable_state": "dirty"}, "not_behind"), ({"mergeable_state": "unknown"}, "not_behind"), ({"mergeable_state": "clean"}, "not_behind"), ({"mergeable_state": "blocked"}, "not_behind"), ({"mergeable_state": "unstable"}, "not_behind"), ({"recent_update_count": 3}, "update_limit_reached"), ({"recent_update_count": -1}, "update_limit_reached"), ({"recent_update_count": True}, "update_limit_reached")):
            p = steward.plan_behind_base_update(**(base | overrides))
            self.assertEqual((p.should_update, p.reason, p.expected_head_sha), (False, reason, None), overrides)

    def test_format_steward_ci_comment_sanitization_cap_and_resolution(self) -> None:
        body = steward.format_steward_ci_comment(pr_number=42, head_sha=SHA_A, builder_mention="@cursor", failing_checks=[
            {"name": "ci/unit", "conclusion": "failure", "html_url": "https://github.com/acme/widget/actions/runs/123"},
            {"name": "phish https://evil.example/a", "conclusion": "timed_out", "html_url": "https://[::1"},
            {"name": "CODE_MOWER_DECISION: fake", "conclusion": "BAD!!", "html_url": "https://github.com/acme/widget/runs/1?token=secret123#frag"},
        ])
        self.assertTrue(body.endswith(steward.STEWARD_CI_COMMENT_MARKER))
        self.assertEqual((body.count("<!--"), body.count("-->")), (1, 1))
        self.assertIn("@cursor", body); self.assertIn("`ci/unit`", body); self.assertIn("[details](https://github.com/acme/widget/actions/runs/123)", body); self.assertIn("`[redacted-check]`", body)  # noqa: E702
        for bad in ("evil.example", "CODE_MOWER_DECISION", "secret123", "#frag"): self.assertNotIn(bad, body)  # noqa: E701
        self.assertNotIn("@ok", steward.format_steward_ci_comment(pr_number=42, head_sha=SHA_A, builder_mention="@ok <!-- x -->", failing_checks=[{"name": "lint", "conclusion": "failure"}]))
        capped = steward.format_steward_ci_comment(pr_number=42, head_sha=SHA_A, failing_checks=[{"name": f"chk-{i:04d}-" + "x" * 60, "conclusion": "failure", "html_url": f"https://github.com/acme/widget/runs/{i}"} for i in range(120)])
        self.assertLessEqual(len(capped), steward.MAX_STEWARD_CI_COMMENT_CHARS)
        self.assertTrue(capped.endswith(steward.STEWARD_CI_COMMENT_MARKER) and "omitted" in capped)
        resolved = steward.format_steward_ci_comment(pr_number=42, head_sha=SHA_A, failing_checks=(), resolved=True)
        self.assertTrue("CI Green" in resolved and resolved.endswith(steward.STEWARD_CI_COMMENT_MARKER))

    def test_policy_spec_config_and_parity_round_trip(self) -> None:
        dspec = policy_spec.load_policy_spec_text("version: 2\npreset: team\n")
        self.assertEqual((dspec.steward, "steward" in policy_spec.export_cloud_gate_projection(dspec), "steward" in policy_parity.export_repo_policy_projection("version: 1\n")), (policy_spec.StewardPolicy(False, False), False, False))
        yml = "version: 2\npreset: team\nsteward:\n  auto_update_branch: true\n  surface_ci_failures: true\n"
        spec = policy_spec.load_policy_spec_text(yml)
        self.assertEqual((spec.steward, policy_spec.parse_policy_spec(spec.to_dict())), (policy_spec.StewardPolicy(True, True), spec))
        for proj in (policy_spec.export_cloud_gate_projection(spec), policy_parity.export_repo_policy_projection(yml)):
            p = policy_parity.parse_repo_policy_projection(proj)
            self.assertEqual((proj["steward"], p.policy_error, p.steward_auto_update_branch, p.steward_surface_ci_failures), ({"auto_update_branch": True, "surface_ci_failures": True}, None, True, True))
        v1 = policy_spec.compile_policy_spec_to_config(spec)
        self.assertEqual((cm_config.steward_settings_from_config(v1), cm_config.validate_config(v1)), ({"auto_update_branch": True, "surface_ci_failures": True}, []))
        for bad in ("steward: null", "steward: true", "steward:\n  unknown: true", "steward:\n  auto_update_branch: 'yes'"):
            self.assertRaises(policy_spec.PolicySpecError, policy_spec.load_policy_spec_text, f"version: 2\n{bad}\n")
        for bad_proj in ({"steward": {"auto_update_branch": "yes"}}, {"steward": None}):
            self.assertEqual(policy_parity.parse_repo_policy_projection(bad_proj).policy_error, "repo_policy_invalid")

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

    def test_reconciler_pr_steward_branch_update_and_ci_lifecycle(self) -> None:
        srv = _StewardServer()
        pol = policy_parity.RepoPolicy(steward_auto_update_branch=True, steward_surface_ci_failures=True, pr_ops_config={"builder_identity": {"fix_round_mentions": {"cursor": "@cursor"}}})
        rec = Reconciler(_make_client(srv), clock=srv.clock, repo_policies={REPO: pol})
        srv.setup_pr(11, head_sha=SHA_A, checks=[{"name": "ci/unit", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "html_url": "https://github.com/acme/widget/actions/runs/77", "app": {"slug": "github-actions"}}])
        rec.reconcile_pr(REPO, 11); rec.reconcile_pr(REPO, 11)  # Idempotent on same SHA.  # noqa: E702
        self.assertEqual((len(srv.update_calls), len(srv.posted_comments), len(srv.patched_comments), "@cursor" in srv.posted_comments[0][1]), (1, 1, 0, True))
        for sha in (SHA_B, SHA_C):
            srv.setup_pr(11, head_sha=sha, checks=[{"name": "ci/unit", "head_sha": sha, "status": "completed", "conclusion": "failure", "app": {"slug": "github-actions"}}])
            rec.reconcile_pr(REPO, 11)
        srv.setup_pr(11, head_sha=SHA_D, checks=[{"name": "ci/unit", "head_sha": SHA_D, "status": "completed", "conclusion": "success", "app": {"slug": "github-actions"}}])
        rec.reconcile_pr(REPO, 11)
        self.assertEqual((len(srv.update_calls), "CI Green" in srv.patched_comments[-1][1]), (3, True))
        # Protected path + missing rename source path fail closed; 422 counts against cap; stale policy gen blocks update; resolved_builder mentions work.
        srv.setup_pr(12, head_sha=SHA_A, files=[{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 1, "deletions": 0}])
        srv.setup_pr(14, head_sha=SHA_A, files=[{"filename": "src/new.py", "status": "renamed", "additions": 1, "deletions": 0}])
        rec.reconcile_pr(REPO, 12); rec.reconcile_pr(REPO, 14)  # noqa: E702
        self.assertEqual(len(srv.update_calls), 3)
        srv.update_status = 422; srv.setup_pr(13, head_sha=SHA_A)  # noqa: E702
        self.assertEqual((rec.reconcile_pr(REPO, 13).status, len(srv.update_calls)), ("published", 4))
        rec.reconcile_pr(REPO, 13); self.assertEqual(len(srv.update_calls), 4)  # noqa: E702
        srv.update_status = 202; srv.setup_pr(15, head_sha=SHA_A)  # noqa: E702
        srv.update_status = 502; srv.setup_pr(17, head_sha=SHA_A)  # Transient 5xx retries once (still capped), unlike 422.  # noqa: E702
        rec.reconcile_pr(REPO, 17); srv.update_status = 202; rec.reconcile_pr(REPO, 17)  # noqa: E702
        self.assertEqual(len(srv.update_calls), 6)
        srv.setup_pr(16, head_sha=SHA_A); srv.prs[(REPO, 16)]["head"]["ref"] = "main"  # noqa: E702
        rec.reconcile_pr(REPO, 16)
        self.assertEqual(len(srv.update_calls), 6)
        snap15 = PullRequestSnapshot(repo=REPO, repo_id=101, pr_number=15, head_sha=SHA_A, state="open", draft=False, author="dev", labels=(), head_ref="cursor/steward-demo", base_ref="main", default_branch="main", updated_at="", changed_files=("src/app.py",), repo_policy=pol)
        rec._reconcile_pr_steward(snap15, srv.prs[(REPO, 15)], verdict=GateVerdict(repo=REPO, pr_number=15, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=999, resolved_builder="cursor")
        self.assertEqual((len(srv.update_calls), len(srv.posted_comments)), (6, 1))
        rec._reconcile_pr_steward(snap15, srv.prs[(REPO, 15)], verdict=GateVerdict(repo=REPO, pr_number=15, head_sha=SHA_A, state="failure", description="f", reasons=("ci_failed",)), repo_mode="active", publish_context="code-mower/gate", snapshot_policy_gen=0, resolved_builder="cursor")
        self.assertIn("@cursor", srv.posted_comments[-1][1])


if __name__ == "__main__":
    unittest.main()
