"""Focused tests for versioned SQLite auto-read policy projections (Ref #1485)."""
from __future__ import annotations

import unittest
from unittest import mock

from code_mower.github_app import GATE_STATUS_CONTEXT, GitHubAPIError, Reconciler, policy_parity, worker_api
from code_mower.github_app.state_store import GateStateStore, GateStateStoreError
from tests.test_github_app_policy_auto_read import BLOB_1, POLICY_V1, POLICY_V2_A, REPO, SHA_A, _AutoReadServer, _make_client

POLICY_WITH_FINDINGS = POLICY_V2_A + "publication:\n  include_structured_findings: true\n"
POLICY_GH_ACTIONS = POLICY_V2_A.replace("gate_publisher: cloud_app", "gate_publisher: github_actions")


class PolicyProjectionCacheVersionTests(unittest.TestCase):
    def test_auto_read_actor_parsing(self) -> None:
        tag = Reconciler._branch_tag("main")
        self.assertEqual(policy_parity.POLICY_PROJECTION_VERSION, 2)
        self.assertEqual(Reconciler._auto_read_actor(tag), f"github_api_auto_read:v2:{tag}")
        self.assertEqual(Reconciler._auto_read_actor(tag, version=1), f"github_api_auto_read:v1:{tag}")
        self.assertEqual(Reconciler._auto_read_actor_tag("github_api_auto_read"), (True, "", 1))
        self.assertEqual(Reconciler._auto_read_actor_tag(f"github_api_auto_read:{tag}"), (True, tag, 1))
        self.assertEqual(Reconciler._auto_read_actor_tag(f"github_api_auto_read:v1:{tag}"), (True, tag, 1))
        self.assertEqual(Reconciler._auto_read_actor_tag(f"github_api_auto_read:v2:{tag}"), (True, tag, 2))
        self.assertEqual(Reconciler._auto_read_actor_tag(f"github_api_auto_read:v99:{tag}"), (True, tag, 99))
        for bad in ("github_api_auto_read:", "github_api_auto_read:bad", f"github_api_auto_read:v0:{tag}", f"github_api_auto_read:v02:{tag}", f"github_api_auto_read:v2:{tag}\n"):
            self.assertEqual(Reconciler._auto_read_actor_tag(bad), (True, "", None), bad)
        for non_auto in (None, 123, "", "operator", "policy-sync", f"GITHUB_API_AUTO_READ:v2:{tag}", f"github_api_auto_read_x:{tag}"):
            self.assertEqual(Reconciler._auto_read_actor_tag(non_auto), (False, "", None), repr(non_auto))

    def test_stale_and_malformed_auto_read_rows_miss_and_upgrade_to_v2(self) -> None:
        tag = Reconciler._branch_tag("main")
        expected_v2 = Reconciler._auto_read_actor(tag)
        stale_proj = policy_parity.export_repo_policy_projection(POLICY_V2_A)
        stale_actors = ("github_api_auto_read", f"github_api_auto_read:{tag}", f"github_api_auto_read:v1:{tag}", f"github_api_auto_read:v99:{tag}", "github_api_auto_read:bad")
        for stale_actor in stale_actors:
            server = _AutoReadServer()
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_WITH_FINDINGS, sha=BLOB_1)
            cli = _make_client(server, allow_private=True, default_branches={REPO: "main"})
            with GateStateStore(":memory:", clock=server.clock) as store:
                store.upsert_repo_policy(REPO, stale_proj, updated_by=stale_actor, now=server.clock())
                rec = Reconciler(cli, clock=server.clock, policy_auto_read_ttl_seconds=3600.0)
                worker_api.wire_state_store(rec, store, None)
                self.assertNotIn(REPO, rec._repo_policies, stale_actor)
                self.assertNotIn(REPO, rec._pinned_policy_repos, stale_actor)
                resolved = rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
                assert resolved is not None and resolved.policy_error is None
                row = store.get_repo_policy(REPO)
                assert row is not None
                self.assertEqual((resolved.include_structured_findings, len(server.content_calls), row["updated_by"], row["policy"].get("include_structured_findings")), (True, 1, expected_v2, True), stale_actor)

    def test_stale_v1_preserves_gate_publisher_guard_and_startup_concurrent_refresh(self) -> None:
        tag = Reconciler._branch_tag("main")
        v1_actor, v2_actor = f"github_api_auto_read:{tag}", Reconciler._auto_read_actor(tag)
        server = _AutoReadServer()
        server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_WITH_FINDINGS, sha=BLOB_1)
        cli = _make_client(server, allow_private=True, default_branches={REPO: "main"})
        cli._allow_checks_write = True
        with GateStateStore(":memory:", clock=server.clock) as store:
            rec = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0, trusted_audit_app_slugs=("code-mower-app",))
            self.assertTrue(worker_api._can_publish_verdict(rec, REPO))
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by=v1_actor, now=server.clock())
            pre = rec.get_repo_policy(REPO)
            assert pre is not None
            self.assertEqual((pre.gate_publisher, REPO in rec._repo_policies, rec._effective_publish_context(REPO, GATE_STATUS_CONTEXT, pre), worker_api._can_publish_verdict(rec, REPO)), ("actions", False, None, False))
            # Malformed auto-read tags must also preserve publication guards read-only while still refreshing on resolve.
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by="github_api_auto_read:bad", now=server.clock())
            pre_bad = rec.get_repo_policy(REPO)
            assert pre_bad is not None
            self.assertEqual((pre_bad.gate_publisher, REPO in rec._repo_policies, worker_api._can_publish_verdict(rec, REPO)), ("actions", False, False))
            # Refresh failures (403 policy_error and 503 exception, including public-only before repo_private is cached) must preserve gate_publisher guard.
            server.set_pr(REPO, 9, head_sha=SHA_A, labels=("builder:antigravity",), repo_private=False)
            for status_code, body in ((403, {"message": "Forbidden"}), (503, {"message": "Service Unavailable"})):
                server.files_by_key[(REPO, ".code-mower/policy.yml", "main")] = (status_code, body)
                server.posted_statuses.clear()
                store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by=v1_actor, now=server.clock())
                cli_pub = _make_client(server, allow_auto=True, allow_private=False, default_branches={REPO: "main"})
                rec_fail = Reconciler(cli_pub, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
                self.assertEqual((rec_fail.publish_context_for_repo(REPO), rec_fail.get_repo_policy(REPO)), (GATE_STATUS_CONTEXT, None))
                res = rec_fail.reconcile_pr(REPO, 9)
                self.assertEqual((res.publish_result, server.posted_statuses), (None, []), status_code)
            # Consecutive failed refreshes on TTL-expired (in-memory or SQLite-only) v1/v2 rows must keep SQLite intact and preserve publisher guards until refresh succeeds.
            for warm_mem in (True, False):
                for exp_actor in (v2_actor, v1_actor):
                    for exp_code, exp_body in ((403, {"message": "Forbidden"}), (503, {"message": "Service Unavailable"})):
                        server.files_by_key[(REPO, ".code-mower/policy.yml", "main")] = (exp_code, exp_body)
                        server.posted_statuses.clear()
                        store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by=exp_actor, now=server.clock())
                        rec_exp = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=60.0)
                        if warm_mem:
                            self.assertIsNotNone(rec_exp.get_repo_policy(REPO))
                        server.clock.sleep(120.0)
                        for _ in range(2):
                            res_exp = rec_exp.reconcile_pr(REPO, 9)
                            self.assertEqual((res_exp.publish_result, server.posted_statuses, store.get_repo_policy(REPO) is not None), (None, [], True), (warm_mem, exp_actor, exp_code))
            # Stale v1 projection from a confirmed previous branch must be evicted on resolve and must not suppress gate invalidation.
            server.posted_statuses.clear()
            server.files_by_key[(REPO, ".code-mower/policy.yml", "release")] = (503, {"message": "Service Unavailable"})
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by=v1_actor, now=server.clock())
            server.set_pr(REPO, 10, head_sha=SHA_A, labels=("builder:antigravity",), repo_private=True)
            server.prs[(REPO, 10)]["base"]["repo"]["default_branch"] = "release"
            rec_sw = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
            self.assertEqual((rec_sw.reconcile_pr(REPO, 10).status, len(server.posted_statuses), store.get_repo_policy(REPO)), ("error", 1, None))
            # Stale cached _known_repo_meta branch must not disable worker publication guard or evict SQLite v2 rows; explicit default_branch still filters read-only.
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by=v2_actor, now=server.clock())
            cli_stale_br = _make_client(server, allow_private=True, default_branches={REPO: "master"})
            cli_stale_br._allow_checks_write = True
            rec_ro = Reconciler(cli_stale_br, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0, trusted_audit_app_slugs=("code-mower-app",))
            self.assertEqual((rec_ro.get_repo_policy(REPO).gate_publisher, worker_api._can_publish_verdict(rec_ro, REPO), rec_ro.get_repo_policy(REPO, default_branch="release"), store.get_repo_policy(REPO) is not None), ("actions", False, None, True))
            cli._record_repo_meta(REPO, {"default_branch": "main", "private": True})
            # A successful refresh to cloud_app must take effect even if later snapshot collection fails.
            server.posted_statuses.clear()
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_WITH_FINDINGS, sha=BLOB_1)
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by=v1_actor, now=server.clock())
            rec_mid = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
            with mock.patch.object(cli, "list_pull_reviews", side_effect=GitHubAPIError("GET", "/reviews", 502, "bad gateway")):
                rec_mid._owner_logins = ("repo-owner",)
                res_mid = rec_mid.reconcile_pr(REPO, 9)
            self.assertEqual((res_mid.status, len(server.posted_statuses)), ("error", 1))
            # Snapshot recheck and mid-snapshot errors after resolving gate_publisher=github_actions (unpersisted) must preserve publisher guard.
            server.posted_statuses.clear()
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_GH_ACTIONS, sha=BLOB_1)
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_V2_A), updated_by=v1_actor, now=server.clock())
            rec_recheck = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0, trusted_audit_app_slugs=("code-mower-app",))
            orig_get_pr, pr_calls = cli.get_pull_request, [0]
            def _fail_recheck(r: str, n: int) -> dict[str, object] | None:
                pr_calls[0] += 1
                if pr_calls[0] == 3:
                    raise GitHubAPIError("GET", f"/repos/{r}/pulls/{n}", 503, "down")
                return orig_get_pr(r, n)
            with mock.patch.object(store, "upsert_repo_policy", side_effect=GateStateStoreError("busy")), mock.patch.object(cli, "get_pull_request", side_effect=_fail_recheck):
                res_recheck = rec_recheck.reconcile_pr(REPO, 9)
            self.assertEqual((rec_recheck.get_repo_policy(REPO).gate_publisher, worker_api._can_publish_verdict(rec_recheck, REPO), rec_recheck._policy_cached_at.get(REPO), store.get_repo_policy(REPO)["updated_by"]), ("actions", False, None, v1_actor))
            rec_mid_unpersisted = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
            rec_mid_unpersisted._owner_logins = ("repo-owner",)
            with mock.patch.object(store, "upsert_repo_policy", side_effect=GateStateStoreError("busy")), mock.patch.object(cli, "list_pull_reviews", side_effect=GitHubAPIError("GET", "/reviews", 503, "down")):
                res_mid_unpersisted = rec_mid_unpersisted.reconcile_pr(REPO, 9)
            self.assertEqual((res_recheck.status, res_recheck.publish_result, res_mid_unpersisted.status, res_mid_unpersisted.publish_result, server.posted_statuses), ("error", None, "error", None, []))
            # Double fault: if retry hits GitHub 503 while SQLite still holds stale v1 cloud_app, unpersisted github_actions stays in memory until a healthy refresh persists v2.
            server.files_by_key[(REPO, ".code-mower/policy.yml", "main")] = (503, {"message": "Service Unavailable"})
            res_retry_503 = rec_recheck.reconcile_pr(REPO, 9)
            self.assertEqual((res_retry_503.status, res_retry_503.publish_result, rec_recheck.get_repo_policy(REPO).gate_publisher, worker_api._can_publish_verdict(rec_recheck, REPO), server.posted_statuses), ("error", None, "actions", False, []))
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_GH_ACTIONS, sha=BLOB_1)
            # Once SQLite and GitHub recover, the very next resolve (at the same timestamp) retries and persists v2.
            retried = rec_recheck._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert retried is not None
            self.assertEqual((retried.gate_publisher, rec_recheck._policy_cached_at.get(REPO) is not None, store.get_repo_policy(REPO)["updated_by"]), ("actions", True, v2_actor))
            # Definitive missing policy (404) evicts stale auto-read cache from memory and SQLite so reconcile_pr and get_repo_policy align.
            server.files_by_key.pop((REPO, ".code-mower/policy.yml", "main"), None)
            server.files_by_key.pop((REPO, "code-mower.yml", "main"), None)
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by=v1_actor, now=server.clock())
            rec_404 = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0, trusted_audit_app_slugs=("code-mower-app",))
            res_404 = rec_404.reconcile_pr(REPO, 9)
            self.assertEqual((res_404.publish_result is not None, rec_404.get_repo_policy(REPO), store.get_repo_policy(REPO), worker_api._can_publish_verdict(rec_404, REPO)), (True, None, None, True))
            # Delayed 404 must honor a concurrently refreshed in-memory policy without evicting it, and non-auto-read 404 must not evict auto-read cache.
            fresh_pol = policy_parity.parse_repo_policy_text(POLICY_WITH_FINDINGS)
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_WITH_FINDINGS), updated_by=v2_actor, now=server.clock())
            cli._record_repo_meta(REPO, {"default_branch": "main", "private": True})
            rec_race_404 = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
            server.on_content_fetch = lambda _rel, _ref: (rec_race_404._repo_policies.__setitem__(REPO, fresh_pol), rec_race_404._policy_branches.__setitem__(REPO, tag), rec_race_404._policy_cached_at.__setitem__(REPO, server.clock()))
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by=v1_actor, now=server.clock())
            try:
                pol_404_race = rec_race_404._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            finally:
                server.on_content_fetch = None
            self.assertEqual((pol_404_race, store.get_repo_policy(REPO) is not None), (fresh_pol, True))
            cli_single = _make_client(server, allow_cfg=True, allow_auto=False, allow_private=False, default_branches={REPO: "main"})
            rec_single = Reconciler(cli_single, clock=server.clock, state_store=store)
            with mock.patch.object(cli_single, "get_default_branch_config_text", side_effect=GitHubAPIError("GET", "/contents/code-mower.yml", 404, "Not Found")):
                pol_single_404 = rec_single._resolve_repo_policy(REPO, default_branch="main", repo_private=False)
            self.assertEqual((pol_single_404.policy_error, store.get_repo_policy(REPO) is not None), ("repo_policy_not_found", True))
            # Delayed 404 must not delete a concurrently refreshed SQLite v2 row written by another process.
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by=v1_actor, now=server.clock())
            rec_sql_404 = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
            server.on_content_fetch = lambda _rel, _ref: store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_WITH_FINDINGS), updated_by=v2_actor, now=server.clock())
            try:
                pol_sql_404 = rec_sql_404._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            finally:
                server.on_content_fetch = None
            self.assertEqual((pol_sql_404.include_structured_findings, store.get_repo_policy(REPO)["updated_by"]), (True, v2_actor))
            # Failed refresh (403 or 503) in reconcile_pr must recheck latest publisher guard written concurrently during fetch.
            for fail_code, fail_body in ((403, {"message": "Forbidden"}), (503, {"message": "Service Unavailable"})):
                server.posted_statuses.clear()
                server.files_by_key[(REPO, ".code-mower/policy.yml", "main")] = (fail_code, fail_body)
                store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_V2_A), updated_by=v1_actor, now=server.clock())
                rec_conc = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
                server.on_content_fetch = lambda _rel, _ref: store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by="operator", now=server.clock())
                try:
                    res_conc = rec_conc.reconcile_pr(REPO, 9)
                finally:
                    server.on_content_fetch = None
                self.assertEqual((res_conc.publish_result, server.posted_statuses), (None, []), fail_code)
            server.content_calls.clear()
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_WITH_FINDINGS, sha=BLOB_1)
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GH_ACTIONS), updated_by=v1_actor, now=server.clock())
            orig_list = store.list_repo_policies
            def _race_list() -> dict[str, dict[str, object]]:
                rows = orig_list()
                store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_WITH_FINDINGS), updated_by=v2_actor, now=server.clock())
                return rows
            rec_start = Reconciler(cli, clock=server.clock, policy_auto_read_ttl_seconds=3600.0)
            with mock.patch.object(store, "list_repo_policies", side_effect=_race_list):
                worker_api.wire_state_store(rec_start, store, None)
            loaded = rec_start.get_repo_policy(REPO)
            assert loaded is not None
            self.assertEqual((REPO in rec_start._pinned_policy_repos, loaded.include_structured_findings, server.content_calls), (False, True, []))

    def test_fresh_v2_cache_hit_operator_pin_and_transient_fetch_failure(self) -> None:
        tag = Reconciler._branch_tag("main")
        v1_actor, v2_actor = f"github_api_auto_read:{tag}", Reconciler._auto_read_actor(tag)
        server = _AutoReadServer()
        server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1)
        cli = _make_client(server, allow_private=True, default_branches={REPO: "main"})
        with GateStateStore(":memory:", clock=server.clock) as store:
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_WITH_FINDINGS), updated_by=v2_actor, now=server.clock())
            rec_direct = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
            rec_wired = Reconciler(cli, clock=server.clock, policy_auto_read_ttl_seconds=3600.0)
            worker_api.wire_state_store(rec_wired, store, None)
            p_dir = rec_direct._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            p_wir = rec_wired._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert p_dir is not None and p_wir is not None
            self.assertEqual((p_dir.include_structured_findings, p_wir.include_structured_findings, server.content_calls), (True, True, []))
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_V1), updated_by="operator", now=server.clock())
            rec_pin = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=60.0)
            server.clock.sleep(120.0)
            p_pin = rec_pin._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert p_pin is not None
            self.assertEqual((p_pin.p2_round_limit, store.get_repo_policy(REPO)["updated_by"], server.content_calls), (5, "operator", []))
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_V2_A), updated_by=v1_actor, now=server.clock())
            server.files_by_key[(REPO, ".code-mower/policy.yml", "main")] = (503, {"message": "Service Unavailable"})
            rec_fail = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
            with self.assertRaises(GitHubAPIError):
                rec_fail._resolve_repo_policy(REPO, default_branch="main", repo_private=True, allow_retry=False)
            self.assertEqual(store.get_repo_policy(REPO)["updated_by"], v1_actor)
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_WITH_FINDINGS, sha=BLOB_1)
            upgraded = rec_fail._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert upgraded is not None
            self.assertEqual((upgraded.include_structured_findings, store.get_repo_policy(REPO)["updated_by"]), (True, v2_actor))


if __name__ == "__main__":
    unittest.main()
