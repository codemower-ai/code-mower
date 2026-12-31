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
    RepositoryAllowlist, RepositoryNotAllowedError, cli as github_app_cli, compute_webhook_signature, execute_pr_ops_plan,
    gate_events, normalize_repo_slug, parse_repo_allowlist_modes,
)
from code_mower.github_app.audit_dispatch import AuditDispatchKey
from code_mower.github_app.state_store import GateStateStore, GateStateStoreValidationError
from tests.test_gate_events import GATE_HMAC_KEY, WEBHOOK_HMAC_KEY, _MockGateEventsServer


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

    def test_wildcard_and_installation_webhooks_emit_sync_before_events(self) -> None:
        server = FakeGitHubServer(profile_name="active", allow_actions_read=True)
        for repo, rid, pr_num in (("acme/new-app", 123456789, 1), ("acme/explicit", 987654321, 2)):
            server.set_pr(repo, pr_num, head_sha=SHA_A, labels=("builder:codex",))
            server.prs[(repo, pr_num)]["base"]["repo"] = {"id": rid, "full_name": repo, "default_branch": "main"}
            server.set_checks(repo, SHA_A, [{"name": "ci", "status": "completed", "conclusion": "success"}])
            server.add_attested_audit(repo, SHA_A, lane="claude")
        cfg = _make_config(profile_name="active", repos=("acme/*", "acme/explicit"), allow_actions_read=True, app_slug="cm-gate")
        prov = InstallationTokenProvider(cfg, transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
        cli = GitHubAppClient(prov, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep)

        def send(rec: Reconciler, ev_type: str, did: str, body: dict[str, Any]) -> Any:
            raw = json.dumps(body).encode("utf-8")
            return rec.handle_webhook({"X-GitHub-Event": ev_type, "X-GitHub-Delivery": did, "X-Hub-Signature-256": compute_webhook_signature(raw, WEBHOOK_HMAC_KEY)}, raw)

        with _MockGateEventsServer() as srv:
            em = gate_events.GateEventEmitter(srv.url, GATE_HMAC_KEY, clock=server.clock)
            rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_KEY, clock=server.clock, repo_modes={"acme/*": "shadow", "acme/explicit": "active"}, gate_event_emitter=em)
            # 1. First PR webhook on wildcard repo emits sync-installation BEFORE gate_evaluation + pr_lifecycle.
            pr_body = {"action": "opened", "installation": {"id": 789012}, "repository": {"id": 123456789, "full_name": "acme/new-app", "default_branch": "main", "owner": {"login": "acme", "type": "User"}}, "pull_request": {"number": 1, "created_at": "2026-12-31T06:20:00Z", "head": {"sha": SHA_A}}}
            self.assertEqual(send(rec, "pull_request", "d-wc-1", pr_body).status, "dispatched")
            # 2. Repeat PR webhook with identical metadata is deduplicated; default_branch change refreshes sync.
            self.assertEqual(send(rec, "pull_request", "d-wc-2", {**pr_body, "action": "synchronize"}).status, "dispatched")
            server.prs[("acme/new-app", 1)]["base"]["repo"]["default_branch"] = "develop"
            self.assertEqual(send(rec, "pull_request", "d-wc-2b", {**pr_body, "action": "synchronize", "repository": {**pr_body["repository"], "default_branch": "develop"}}).status, "dispatched")
            # 3. Concrete explicitly-listed repo does NOT emit wildcard sync on PR webhook.
            exp_body = {"action": "opened", "installation": {"id": 789012}, "repository": {"id": 987654321, "full_name": "acme/explicit", "default_branch": "main", "owner": {"login": "acme", "type": "User"}}, "pull_request": {"number": 2, "created_at": "2026-12-31T06:20:05Z", "head": {"sha": SHA_A}}}
            self.assertEqual(send(rec, "pull_request", "d-exp-1", exp_body).status, "dispatched")
            self.assertTrue(em.flush(timeout=3.0))
            syncs = [item for item in srv.received if item[0] == "/api/internal/gate/sync-installation"]
            self.assertEqual([s[3]["repositories"][0]["default_branch"] for s in syncs], ["main", "develop"])
            self.assertEqual(srv.received[0][0], "/api/internal/gate/sync-installation")
            self.assertEqual(srv.received[1][0], "/api/internal/gate/events")
            self.assertEqual((syncs[0][3]["action"], syncs[0][3]["account_login"], syncs[0][3]["account_type"], syncs[0][3]["repositories"]), ("upsert_repos", "acme", "User", [{"github_repository_id": 123456789, "full_name": "acme/new-app", "default_branch": "main", "enforcement_mode": "shadow"}]))

            # 4. installation_repositories added/removed filter to allowlist (including past index 500), ignore unpinned iids, preserve cache on unrelated removal, and evict on real removal.
            before = len(srv.received)
            padded_added = [{"id": 10000 + i, "full_name": f"other/noise-{i}"} for i in range(505)] + [{"id": 555, "full_name": "acme/added-repo"}]
            send(rec, "installation_repositories", "d-add", {"action": "added", "installation": {"id": 789012, "account": {"login": "acme", "type": "Organization"}}, "repositories_added": padded_added})
            send(rec, "installation_repositories", "d-unpinned", {"action": "added", "installation": {"id": 999999, "account": {"login": "acme", "type": "User"}}, "repositories_added": [{"id": 777, "full_name": "acme/rogue"}]})
            send(rec, "installation_repositories", "d-rem-other", {"action": "removed", "installation": {"id": 789012, "account": {"login": "acme", "type": "Organization"}}, "repositories_removed": [{"id": 666, "full_name": "other/secret-repo"}]})
            self.assertEqual(send(rec, "pull_request", "d-wc-2c", {**pr_body, "action": "synchronize", "repository": {**pr_body["repository"], "default_branch": "develop"}}).status, "dispatched")
            send(rec, "installation_repositories", "d-rem", {"action": "removed", "installation": {"id": 789012, "account": {"login": "acme", "type": "Organization"}}, "repositories_removed": [{"id": 123456789, "full_name": "acme/new-app"}, {"id": 666, "full_name": "other/secret-repo"}]})
            # Re-adding a repo while the installation slot is still halted still emits upsert_repos.
            send(rec, "installation_repositories", "d-readd", {"action": "added", "installation": {"id": 789012, "account": {"login": "acme", "type": "Organization"}}, "repositories_added": [{"id": 123456789, "full_name": "acme/new-app"}]})
            prov.reset_after_owner_recovery()
            # After removal evicted cache + owner recovery, next webhook for acme/new-app re-emits upsert_repos.
            self.assertEqual(send(rec, "pull_request", "d-wc-3", {**pr_body, "action": "reopened", "repository": {**pr_body["repository"], "default_branch": "develop"}}).status, "dispatched")
            send(rec, "installation", "d-created", {"action": "created", "installation": {"id": 789012, "account": {"login": "acme", "type": "User"}}, "repositories": []})
            send(rec, "installation", "d-susp", {"action": "suspend", "installation": {"id": 789012, "account": {"login": "acme", "type": "User"}}})
            prov.reset_after_owner_recovery()
            send(rec, "installation", "d-unsusp", {"action": "unsuspend", "installation": {"id": 789012, "account": {"login": "acme", "type": "User"}}})
            send(rec, "installation", "d-del", {"action": "deleted", "installation": {"id": 789012, "account": {"login": "acme", "type": "User"}}})
            self.assertTrue(em.flush(timeout=3.0))
            rec.close()
            tail_syncs = [item[3] for item in srv.received[before:] if item[0] == "/api/internal/gate/sync-installation"]
            self.assertEqual(
                [(s["action"], s.get("status"), [r["github_repository_id"] for r in s["repositories"]], s["removed_repository_ids"]) for s in tail_syncs],
                [("upsert_repos", None, [555], []), ("remove_repos", None, [], [123456789]), ("upsert_repos", None, [123456789], []), ("upsert_repos", None, [123456789], []), ("installation_status", "active", [], []), ("installation_status", "suspended", [], []), ("installation_status", "active", [], []), ("installation_status", "uninstalled", [], [])],
            )
            self.assertNotIn("secret-repo", json.dumps(tail_syncs))
            self.assertNotIn("rogue", json.dumps(tail_syncs))

        # 5. Failed upload recovers via polling (sync before evaluation) and retries on next webhook; discovery mode ignores unrelated installations.
        with _MockGateEventsServer(status=500) as fail_srv:
            em_f = gate_events.GateEventEmitter(fail_srv.url, GATE_HMAC_KEY, clock=server.clock)
            prov_u = InstallationTokenProvider(GitHubAppConfig(app_id="123", installation_id=None, private_key_pem="dummy", repository_allowlist=RepositoryAllowlist(("acme/*",)), profile=PROFILE_ACTIVE, allow_actions_read=True, app_slug="cm-gate"), transport=server.auth_transport, signer=_dummy_signer, clock=server.clock)
            rec_f = Reconciler(GitHubAppClient(prov_u, transport=server.api_transport, clock=server.clock, sleep=server.clock.sleep), webhook_secret=WEBHOOK_HMAC_KEY, clock=server.clock, repo_modes={"acme/*": "shadow"}, gate_event_emitter=em_f)
            self.assertEqual(send(rec_f, "pull_request", "d-fail-1", pr_body).status, "dispatched")
            self.assertTrue(em_f.flush(timeout=3.0))
            fail_srv.status = 200
            before_poll = len(fail_srv.received)
            rec_f.poll_once(force=True)
            self.assertTrue(em_f.flush(timeout=3.0))
            self.assertEqual([item[0] for item in fail_srv.received[before_poll:]], ["/api/internal/gate/sync-installation", "/api/internal/gate/events"])
            send(rec_f, "installation", "d-unrel-susp", {"action": "suspend", "installation": {"id": 999888, "account": {"login": "other", "type": "User"}}})
            send(rec_f, "installation", "d-unrel-del", {"action": "deleted", "installation": {"id": 999888, "account": {"login": "other", "type": "User"}}})
            self.assertTrue(em_f.flush(timeout=3.0))
            rec_f.close()
            self.assertFalse(any(item[3].get("installation_id") == 999888 for item in fail_srv.received))


if __name__ == "__main__":
    unittest.main()
