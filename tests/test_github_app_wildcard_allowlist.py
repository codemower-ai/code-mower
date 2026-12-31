"""Tests for owner-wildcard allowlists and poll-loop ContractError fault isolation."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

from tests._github_app_test_helpers import SHA_A, FakeGitHubServer, _dummy_signer, _json_response, _make_config
from code_mower import builder_lineage
from code_mower.doctor_checks.container import (
    GITHUB_APP_ID_ENV, GITHUB_APP_INSTALLATION_IDS_ENV, GITHUB_APP_PRIVATE_KEY_ENV,
    GITHUB_APP_REPO_ALLOWLIST_ENV, check_container_github_identity,
)
from code_mower.github_app import (
    GATE_SHADOW_STATUS_CONTEXT, GATE_STATUS_CONTEXT, PROFILE_ACTIVE, PROFILE_ACTIVE_PR_OPS, PROFILE_SHADOW,
    GitHubAppClient, GitHubAppConfig, InstallationTokenProvider, PermissionProfileError, PrOpsPlan, Reconciler,
    RepositoryAllowlist, RepositoryNotAllowedError, cli as github_app_cli, execute_pr_ops_plan,
    normalize_repo_slug, parse_repo_allowlist_modes,
)
from code_mower.github_app.audit_dispatch import AuditDispatchKey
from code_mower.github_app.state_store import GateStateStore, GateStateStoreValidationError


class WildcardAllowlistTests(unittest.TestCase):
    def test_valid_and_invalid_wildcard_entries(self) -> None:
        al = RepositoryAllowlist.from_csv("Acme/*,\n CodeMower-AI/code-mower\n, acme/*")
        self.assertEqual(al.repositories, ("acme/*", "codemower-ai/code-mower"))
        self.assertEqual(parse_repo_allowlist_modes("Acme/*,\n codemower-ai/code-mower\n", profile=PROFILE_ACTIVE)[0], ("acme/*", "codemower-ai/code-mower"))
        self.assertEqual((al.concrete_repositories, al.wildcard_owners, al.has_wildcards), (("codemower-ai/code-mower",), frozenset({"acme"}), True))
        self.assertTrue(al.contains("Acme/Any-Repo.1") and al.contains("codemower-ai/code-mower"))
        self.assertFalse(al.contains("codemower-ai/other") or al.contains("acme/*") or al.contains("other/repo"))
        self.assertEqual((al.assert_allowed("Acme/App"), al.assert_allowed_entry("Acme/*")), ("acme/app", "acme/*"))
        self.assertRaises(RepositoryNotAllowedError, al.assert_allowed, "acme/*")
        self.assertRaises(RepositoryNotAllowedError, al.assert_allowed_entry, "codemower-ai/*")
        self.assertRaises(RepositoryNotAllowedError, normalize_repo_slug, "acme/*")
        for bad in ("*/*", "a*/*", "owner/foo*", "owner/*foo", "owner/**", "*/repo", "*", "owner/", "/repo", "a/b/c", "../repo", "../*", "./*", "owner/..", "owner/.", "owner/a..b", "owner/*\nfoo", "owner/a\nb"):
            with self.subTest(bad=bad):
                self.assertRaises(RepositoryNotAllowedError, RepositoryAllowlist, (bad,))
                self.assertRaises(PermissionProfileError, parse_repo_allowlist_modes, bad, profile=PROFILE_ACTIVE)

    def test_mode_precedence_and_active_repos_wildcards(self) -> None:
        self.assertEqual(parse_repo_allowlist_modes("Acme/*:active,acme/sandbox:shadow", profile=PROFILE_ACTIVE)[:2], (("acme/*", "acme/sandbox"), {"acme/*": "active", "acme/sandbox": "shadow"}))
        self.assertEqual(parse_repo_allowlist_modes("acme/*", profile=PROFILE_ACTIVE, active_repos_csv="acme/code-mower", shadow_context=GATE_SHADOW_STATUS_CONTEXT), (("acme/*",), {"acme/*": "shadow", "acme/code-mower": "active"}, GATE_SHADOW_STATUS_CONTEXT))
        self.assertEqual(parse_repo_allowlist_modes("acme/*,codemower-ai/*", profile=PROFILE_ACTIVE, active_repos_csv="acme/*")[1], {"acme/*": "active", "codemower-ai/*": "shadow"})
        self.assertEqual(parse_repo_allowlist_modes("acme/*:shadow", profile=PROFILE_ACTIVE, active_repos_csv="acme/code-mower")[1], {"acme/*": "shadow", "acme/code-mower": "active"})
        for bad_kw in (
            {"raw_allowlist": "acme/app", "profile": PROFILE_ACTIVE, "active_repos_csv": "acme/*"},
            {"raw_allowlist": "acme/*", "profile": PROFILE_ACTIVE, "active_repos_csv": "other/app"},
            {"raw_allowlist": "acme/*:shadow", "profile": PROFILE_ACTIVE, "active_repos_csv": "acme/*"},
            {"raw_allowlist": "acme/*", "profile": PROFILE_SHADOW, "active_repos_csv": "acme/app"},
            {"raw_allowlist": "acme/*", "profile": PROFILE_ACTIVE, "active_repos_csv": "acme/foo*"},
        ):
            self.assertRaises(PermissionProfileError, parse_repo_allowlist_modes, **bad_kw)

    def test_reconciler_client_and_pr_ops_precedence(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        for repo, pr_num in (("acme/live", 1), ("acme/sandbox", 2)):
            server.set_pr(repo, pr_num, head_sha=SHA_A, labels=("builder:codex",))
            server.set_checks(repo, SHA_A, [{"name": "ci", "status": "completed", "conclusion": "success"}])
            server.add_attested_audit(repo, SHA_A, lane="claude")
        cfg = _make_config(profile_name="active", repos=("acme/*", "acme/sandbox"), allow_actions_read=True, app_slug="cm-gate")
        prov = InstallationTokenProvider(cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        cli = GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep, repo_status_contexts={"acme/*": GATE_STATUS_CONTEXT, "acme/sandbox": None})
        rec = Reconciler(cli, clock=server.clock, repo_modes={"acme/*": "active", "acme/sandbox": "shadow"})
        self.assertEqual((rec.repo_publish_mode("acme/live"), rec.repo_publish_mode("acme/sandbox")), ("active", "shadow"))
        self.assertEqual(rec.reconcile_pr("acme/sandbox", 2).status, "shadow_observed")
        self.assertRaises(PermissionProfileError, cli.publish_commit_status_idempotent, "acme/sandbox", SHA_A, state="success", description="x")
        self.assertEqual(rec.reconcile_pr("acme/live", 1).publish_result.context, GATE_STATUS_CONTEXT)
        plan = PrOpsPlan("ok", "acme/sandbox", 2, SHA_A, "opened", labels_to_add=("needs-claude-audit",))
        skipped = execute_pr_ops_plan(plan, profile=PROFILE_ACTIVE_PR_OPS, allowlist=RepositoryAllowlist(("acme/*",)), repo_modes={"acme/*": "active", "acme/sandbox": "shadow"})
        self.assertFalse(skipped.applied)
        self.assertIn("shadow", skipped.reason)
        rec_cli = github_app_cli._build_reconciler_from_args(github_app_cli.build_parser().parse_args(["reconcile", "--once"]), env={
            github_app_cli.ENV_APP_ID: "123", github_app_cli.ENV_INSTALLATION_ID: "456", github_app_cli.ENV_PRIVATE_KEY: "dummy-pem",
            github_app_cli.ENV_APP_SLUG: "cm-gate", github_app_cli.ENV_PROFILE: "active", github_app_cli.ENV_REPO_ALLOWLIST: "acme/*",
            github_app_cli.ENV_ACTIVE_REPOS: "acme/live", github_app_cli.ENV_SHADOW_CONTEXT: GATE_SHADOW_STATUS_CONTEXT,
        })
        self.assertEqual((rec_cli.repo_publish_mode("acme/live"), rec_cli.repo_publish_mode("acme/other")), ("active", "shadow"))

    def test_auth_token_scoping_and_halt_safety(self) -> None:
        bodies: list[dict[str, Any]] = []
        now = 1_770_000_000.0
        exp = datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(hours=1)

        def transport(method: str, url: str, _hdrs: Any, body: bytes | None, _t: float) -> Any:
            if method == "POST" and url.endswith("/access_tokens"):
                bodies.append(json.loads((body or b"{}").decode("utf-8")))
                return _json_response(201, {"token": f"ghs_{len(bodies)}", "expires_at": exp.strftime("%Y-%m-%dT%H:%M:%SZ"), "permissions": dict(PROFILE_SHADOW.required_permissions), "repository_selection": "all"})
            raise AssertionError(f"unexpected {method} {url}")

        cfg = GitHubAppConfig(app_id="123", installation_id=456789, private_key_pem="dummy", repository_allowlist=RepositoryAllowlist(("acme/*",)), profile=PROFILE_SHADOW)
        tp = InstallationTokenProvider(cfg, transport=transport, signer=_dummy_signer, clock=lambda: now)
        self.assertFalse(tp.is_halted)
        self.assertEqual((tp.get_token(repo="acme/code-mower").token, tp.get_token(repo="acme/second-repo").token, len(bodies)), ("ghs_1", "ghs_1", 1))
        self.assertNotIn("repositories", bodies[0])
        tp.record_auth_failure(403, endpoint="/app/installations/456789/access_tokens")
        self.assertTrue(tp.is_halted)
        multi_cfg = GitHubAppConfig(app_id="123", installation_ids=(111, 222), repo_installations={"other/only": 222}, private_key_pem="dummy", repository_allowlist=RepositoryAllowlist(("acme/*", "other/only")), profile=PROFILE_SHADOW)
        mtp = InstallationTokenProvider(multi_cfg, transport=transport, signer=_dummy_signer, clock=lambda: now)
        mtp.get_token(repo="other/only")
        self.assertEqual(bodies[-1].get("repositories"), ["only"])
        mtp.record_auth_failure(403, endpoint="/test", installation_id=111)
        self.assertEqual((mtp.is_halted, mtp.is_halted_for(installation_id=111)), (False, True))
        mtp.record_auth_failure(403, endpoint="/test", installation_id=222)
        self.assertTrue(mtp.is_halted)

    def test_state_store_wildcard_claim_and_legacy_purge(self) -> None:
        with GateStateStore(":memory:") as store:
            for repo in ("other/app", "myxorg/app", "acme/app", "my_org/app"):
                store.enqueue_job(AuditDispatchKey(repo, 1, SHA_A, "codex"))
            job1, draining, _ = store.wait_for_job_with_status("w-1", ["codex"], allowed_repos=("acme/*", "my_org/*"))
            job2, _, _ = store.wait_for_job_with_status("w-1", ["codex"], allowed_repos=("acme/*", "my_org/*"))
            job3, _, _ = store.wait_for_job_with_status("w-1", ["codex"], allowed_repos=("acme/*", "my_org/*"))
            self.assertEqual((draining, {job1["repo"], job2["repo"]}, job3), (False, {"acme/app", "my_org/app"}, None))
            self.assertRaises(GateStateStoreValidationError, store.wait_for_job_with_status, "w-1", ["codex"], allowed_repos=("*/*",))
            for r in ("acme/old", "acme/pinned", "other/old"):
                store.upsert_repo_policy(r, {"p2_round_limit": 3}, updated_by="policy-sync")
            self.assertEqual(store.purge_legacy_policy_sync_policies(("acme/*",), exclude_repos=("acme/pinned",)), 1)
            self.assertEqual(sorted(store.list_repo_policies()), ["acme/pinned", "other/old"])

    def test_poller_skips_literal_wildcard_and_isolates_contract_error(self) -> None:
        server = FakeGitHubServer(profile_name="shadow")
        api_calls: list[tuple[str, str]] = []
        recording_api = lambda m, u, h, b, t: (api_calls.append((m, u)) or server.api_transport(m, u, h, b, t))  # noqa: E731
        prov = InstallationTokenProvider(_make_config(profile_name="shadow", repos=("acme/*",)), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        rec = Reconciler(GitHubAppClient(prov, transport=recording_api, clock=server.clock, sleep=server.clock.sleep), clock=server.clock)
        empty_report = rec.poll_once()
        self.assertEqual((empty_report.halted, empty_report.repositories, api_calls), (False, (), []))
        self.assertGreaterEqual(rec.recommended_poll_interval_seconds(120), 120)
        self.assertEqual(github_app_cli.BackgroundPollStatus(clock=server.clock).record_sweep_report(empty_report), ("ok", 0))
        self.assertRaises(RepositoryNotAllowedError, rec.poll_once, repos=["acme/*"])
        for repo, pr_num in (("acme/a", 1), ("acme/a", 2), ("acme/b", 3)):
            server.set_pr(repo, pr_num, head_sha=SHA_A, labels=("builder:codex",))
        prov.register_repo_installation("acme/a", 789012)
        prov.register_repo_installation("acme/b", 789012)
        orig_reconcile = rec.reconcile_pr

        def flaky_reconcile(repo: str, pr_number: int, **kwargs: Any) -> Any:
            if repo == "acme/a" and pr_number == 1:
                raise builder_lineage.ContractError("malformed lineage marker")
            return orig_reconcile(repo, pr_number, **kwargs)

        rec.reconcile_pr = flaky_reconcile  # type: ignore[method-assign]
        with self.assertLogs("code_mower.github_app.poller", level="WARNING") as logs:
            report = rec.poll_once(force=True)
        by_repo = {r.repo: {p.pr_number: p for p in r.pr_results} for r in report.repositories}
        self.assertEqual(set(by_repo), {"acme/a", "acme/b"})
        self.assertEqual((by_repo["acme/a"][1].status, by_repo["acme/a"][1].error), ("quarantined", "lineage_contract_error"))
        self.assertEqual((by_repo["acme/a"][2].status, by_repo["acme/b"][3].status), ("shadow_observed", "shadow_observed"))
        self.assertTrue(any("acme/a#1" in msg for msg in logs.output))
        self.assertFalse(any("*" in url for _m, url in api_calls))
        poll_st = github_app_cli.BackgroundPollStatus(clock=server.clock)
        self.assertEqual(poll_st.record_sweep_report(report), ("ok", 0))
        self.assertEqual((poll_st.is_healthy, poll_st.is_ready, poll_st.has_degraded_repos, poll_st.to_dict(include_repositories=True)["quarantined_prs"]), (True, True, False, 1))

    def test_container_doctor_wildcard_allowlist_validation(self) -> None:
        base = {GITHUB_APP_ID_ENV: "123", GITHUB_APP_PRIVATE_KEY_ENV: "pem", GITHUB_APP_INSTALLATION_IDS_ENV: "acme/code-mower=456789"}
        self.assertEqual(check_container_github_identity(environ={**base, GITHUB_APP_REPO_ALLOWLIST_ENV: "acme/*,codemower-ai/*:shadow"}).status, "pass")
        self.assertEqual(check_container_github_identity(environ={**base, GITHUB_APP_REPO_ALLOWLIST_ENV: "*/*"}).status, "fail")
        self.assertEqual(check_container_github_identity(environ={**base, GITHUB_APP_REPO_ALLOWLIST_ENV: "codemower-ai/*"}).status, "fail")
        self.assertEqual(check_container_github_identity(environ={**base, GITHUB_APP_INSTALLATION_IDS_ENV: "acme/*=456789", GITHUB_APP_REPO_ALLOWLIST_ENV: "acme/*"}).status, "fail")


if __name__ == "__main__":
    unittest.main()
