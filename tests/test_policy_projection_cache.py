"""Unit tests for SQLite auto-read policy-projection cache versioning (Ref #1485)."""
from __future__ import annotations

import unittest
from unittest import mock

from code_mower.github_app import GATE_STATUS_CONTEXT, GitHubAPIError, Reconciler, policy_parity, worker_api
from code_mower.github_app.state_store import GateStateStore, GateStateStoreError
from tests.test_github_app import WEBHOOK_HMAC_FIXTURE
from tests.test_github_app_policy_auto_read import BLOB_1, POLICY_V1, POLICY_V2_A, REPO, _AutoReadServer, _make_client

POLICY_GHA_PUBLISHER = "version: 2\npreset: solo\nlanes: [codex, claude]\ngate_publisher: github_actions\n"
POLICY_WITH_DOCS = (
    "version: 2\npreset: solo\nblocking:\n  severities: [P0, P1, P2]\n"
    "  docs_only_severities: [P0, P1]\n  p2_round_limit: 6\nlanes: [codex, claude]\ngate_publisher: cloud_app\n"
    "publication:\n  include_structured_findings: true\n"
)


class PolicyProjectionCacheVersionTests(unittest.TestCase):
    def test_actor_tag_parsing_and_validation(self) -> None:
        tag = Reconciler._branch_tag("main")
        self.assertGreaterEqual(policy_parity.POLICY_PROJECTION_VERSION, 2)
        for raw, expected in (
            ("github_api_auto_read", (True, None, 1)),
            (f"github_api_auto_read:{tag}", (True, tag, 1)),
            (f"github_api_auto_read:v1:{tag}", (True, tag, 1)),
            (f"github_api_auto_read:v2:{tag}", (True, tag, 2)),
            (f"github_api_auto_read:v42:{tag}", (True, tag, 42)),
        ):
            self.assertEqual(Reconciler._auto_read_actor_tag(raw), expected)
        for malformed in (
            "github_api_auto_read:", f"github_api_auto_read:v0:{tag}", f"github_api_auto_read:v02:{tag}",
            f"github_api_auto_read:v-1:{tag}", f"github_api_auto_read:vX:{tag}", "github_api_auto_read:v2:not-a-branch-tag",
            f"github_api_auto_read:v2:{tag.upper()}", f"github_api_auto_read:v2:{tag}:extra",
            f"github_api_auto_read:v2:{tag}\n", "github_api_auto_read:short",
        ):
            self.assertEqual(Reconciler._auto_read_actor_tag(malformed), (True, None, None), malformed)
        for non_auto in (
            None, "", 123, "operator", "policy-sync",
            f"github-api-auto-read:v2:{tag}", f"GITHUB_API_AUTO_READ:v2:{tag}", f"github_api_auto_read_extra:{tag}",
        ):
            self.assertEqual(Reconciler._auto_read_actor_tag(non_auto), (False, None, None), repr(non_auto))

    def test_stale_version_evicted_on_load_and_hits_v2_while_preserving_pinned(self) -> None:
        server = _AutoReadServer()
        server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_WITH_DOCS, sha=BLOB_1)
        cli = _make_client(server, allow_private=True, default_branches={REPO: "main"})
        tag = Reconciler._branch_tag("main")
        cur_actor = f"github_api_auto_read:v{policy_parity.POLICY_PROJECTION_VERSION}:{tag}"
        stale_proj = policy_parity.export_repo_policy_projection(POLICY_V2_A)
        pinned_proj = policy_parity.export_repo_policy_projection(POLICY_V1)

        with GateStateStore(":memory:", clock=server.clock) as store:
            for stale_actor in (
                "github_api_auto_read",
                f"github_api_auto_read:{tag}",
                f"github_api_auto_read:v1:{tag}",
                f"github_api_auto_read:v99:{tag}",
                f"github_api_auto_read:vX:{tag}",
                f"github_api_auto_read:v{policy_parity.POLICY_PROJECTION_VERSION}:badtag",
            ):
                server.content_calls.clear()
                store.upsert_repo_policy(REPO, stale_proj, updated_by=stale_actor, now=server.clock())
                rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
                with rec._policy_lock:
                    self.assertIsNone(rec._load_policy_from_store_locked(REPO, fail_closed=True, default_branch="main", repo_private=True), stale_actor)

                # Failed refresh (even with empty in-memory cache and bare/malformed actors) preserves the SQLite
                # gate_publisher=actions fallback row; subsequent successful refresh atomically upgrades it to v2.
                store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GHA_PUBLISHER), updated_by=stale_actor, now=server.clock())
                rec_read = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
                server.files_by_key[(REPO, ".code-mower/policy.yml", "main")] = (403, {"message": "Forbidden"})
                err_pol = rec_read._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
                self.assertEqual((err_pol.policy_error, store.get_repo_policy(REPO) is not None, rec_read.get_repo_policy(REPO).gate_publisher, REPO in rec_read._policy_cached_at), ("repo_policy_read_forbidden", True, "actions", False), stale_actor)
                self.assertEqual((rec_read._effective_publish_context(REPO, GATE_STATUS_CONTEXT, err_pol), rec_read._effective_publish_context(REPO, GATE_STATUS_CONTEXT, rec_read.get_repo_policy(REPO))), (None, None), stale_actor)
                server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_WITH_DOCS, sha=BLOB_1)
                resolved = rec_read._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
                assert resolved is not None
                self.assertEqual((resolved.docs_only_severities, len(server.content_calls), store.get_repo_policy(REPO)["updated_by"]), (("P0", "P1"), 2, cur_actor), stale_actor)

            # Matching v2 row hits SQLite cache with zero GitHub API calls.
            server.content_calls.clear()
            rec_hit = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            cached = rec_hit._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert cached is not None
            self.assertEqual((cached.docs_only_severities, server.content_calls), (("P0", "P1"), []))

            # Operator-pinned row is never evicted and never triggers auto-read.
            store.upsert_repo_policy(REPO, pinned_proj, updated_by="operator", now=server.clock())
            rec_pin = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            resolved_pin = rec_pin._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert resolved_pin is not None
            self.assertEqual((resolved_pin.p2_round_limit, store.get_repo_policy(REPO)["updated_by"], server.content_calls), (5, "operator", []))

    def test_wire_state_store_hydrates_stale_rows_as_immediately_expired_and_preserves_publisher_safety(self) -> None:
        server = _AutoReadServer()
        server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_WITH_DOCS, sha=BLOB_1)
        cli_on = _make_client(server, allow_private=True, default_branches={REPO: "main"})
        cli_on._allow_checks_write = True
        cli_on._record_repo_meta(REPO, {"default_branch": "main", "private": True})
        cli_off = _make_client(server, profile_name="shadow", allow_cfg=False, allow_auto=False, allow_private=False)
        tag = Reconciler._branch_tag("main")
        cur_actor = f"github_api_auto_read:v{policy_parity.POLICY_PROJECTION_VERSION}:{tag}"
        gha_proj = policy_parity.export_repo_policy_projection(POLICY_GHA_PUBLISHER)
        docs_proj = policy_parity.export_repo_policy_projection(POLICY_WITH_DOCS)

        with GateStateStore(":memory:", clock=server.clock) as store:
            # Shadow reconciler skips stale row without pinning or mutating SQLite.
            store.upsert_repo_policy(REPO, gha_proj, updated_by=f"github_api_auto_read:{tag}", now=server.clock())
            rec_shadow = Reconciler(cli_off, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
            worker_api.wire_state_store(rec_shadow, store, None, enable_dispatch=False)
            self.assertEqual((rec_shadow.get_repo_policy(REPO), store.get_repo_policy(REPO) is not None), (None, True))

            # Stale cloud_app+structured_findings row hydrated as expired blocks comment sync (whereas fresh v2 allows it),
            # stale gha row preserves gate_publisher=actions safety, and first _resolve_repo_policy refreshes immediately.
            for stale_actor in (f"github_api_auto_read:{tag}", f"github_api_auto_read:v1:{tag}", f"github_api_auto_read:vX:{tag}"):
                server.content_calls.clear()
                store.upsert_repo_policy(REPO, docs_proj, updated_by=stale_actor, now=server.clock())
                rec_docs = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",), policy_auto_read_ttl_seconds=300.0)
                worker_api.wire_state_store(rec_docs, store, None, enable_dispatch=False)
                self.assertFalse(worker_api._include_structured_findings_enabled(rec_docs, REPO, None), stale_actor)

                store.upsert_repo_policy(REPO, gha_proj, updated_by=stale_actor, now=server.clock())
                rec_on = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",), policy_auto_read_ttl_seconds=300.0)
                worker_api.wire_state_store(rec_on, store, None, enable_dispatch=False)
                self.assertNotIn(REPO, rec_on._pinned_policy_repos, stale_actor)
                self.assertNotIn(REPO, rec_on._policy_cached_at, stale_actor)
                self.assertIsNone(rec_on._effective_publish_context(REPO, GATE_STATUS_CONTEXT, rec_on.get_repo_policy(REPO)), stale_actor)
                refreshed = rec_on._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
                assert refreshed is not None
                self.assertEqual((refreshed.docs_only_severities, len(server.content_calls), store.get_repo_policy(REPO)["updated_by"]), (("P0", "P1"), 1, cur_actor), stale_actor)

            # Matching v2 unexpired row is hydrated fresh (comment sync enabled, zero API calls).
            server.content_calls.clear()
            rec_v2 = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",), policy_auto_read_ttl_seconds=300.0)
            worker_api.wire_state_store(rec_v2, store, None, enable_dispatch=False)
            self.assertTrue(worker_api._include_structured_findings_enabled(rec_v2, REPO, None))
            self.assertEqual((rec_v2._resolve_repo_policy(REPO, default_branch="main", repo_private=True).docs_only_severities, server.content_calls), (("P0", "P1"), []))

            # Concurrent cache refresh or deletion during startup hydration must never pin stale projection.
            rec_race = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store)
            rec_race.set_repo_policy(REPO, policy_parity.parse_repo_policy_projection(gha_proj), source_actor=f"github_api_auto_read:v1:{tag}")
            self.assertNotIn(REPO, rec_race._pinned_policy_repos)

            # Expired stale-memory fallback must not delete a fresh v2 row written concurrently to SQLite,
            # and a failed refresh error policy still honors a concurrently refreshed fresh v2 gate_publisher=actions.
            store.upsert_repo_policy(REPO, gha_proj, updated_by=f"github_api_auto_read:v1:{tag}", now=server.clock())
            rec_exp = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            self.assertEqual(rec_exp.get_repo_policy(REPO).gate_publisher, "actions")
            server.clock.sleep(250.0)
            store.upsert_repo_policy(REPO, gha_proj, updated_by=cur_actor, now=server.clock())
            server.clock.sleep(60.0)
            loaded_fresh = rec_exp.get_repo_policy(REPO)
            self.assertEqual((loaded_fresh.gate_publisher, store.get_repo_policy(REPO)["updated_by"]), ("actions", cur_actor))
            self.assertIsNone(rec_exp._effective_publish_context(REPO, GATE_STATUS_CONTEXT, policy_parity.RepoPolicy(policy_error="repo_policy_read_forbidden")))

            # Branch-mismatched stale v1 row (cached for main, default_branch now release) must be evicted, not retained.
            store.upsert_repo_policy(REPO, gha_proj, updated_by=f"github_api_auto_read:v1:{tag}", now=server.clock())
            rec_br = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            with rec_br._policy_lock:
                self.assertIsNone(rec_br._load_policy_from_store_locked(REPO, fail_closed=True, default_branch="release", repo_private=True))
            self.assertEqual((store.get_repo_policy(REPO), REPO in rec_br._repo_policies), (None, False))

            # _effective_publish_context rechecks SQLite before using an in-memory stale fallback (picks up concurrent v2 actions row,
            # and reconciles transient snapshot errors against fresh SQLite publisher policy rather than pre-snapshot cached_policy).
            store.upsert_repo_policy(REPO, docs_proj, updated_by=f"github_api_auto_read:v1:{tag}", now=server.clock())
            rec_db = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            stale_cloud_pol = rec_db.get_repo_policy(REPO)
            self.assertEqual(stale_cloud_pol.gate_publisher, "cloud_app")
            store.upsert_repo_policy(REPO, gha_proj, updated_by=cur_actor, now=server.clock())
            self.assertEqual((rec_db._effective_publish_context(REPO, GATE_STATUS_CONTEXT, stale_cloud_pol), rec_db._effective_publish_context(REPO, GATE_STATUS_CONTEXT, policy_parity.RepoPolicy(policy_error="repo_policy_read_forbidden"))), (None, None))
            # Even after a concurrent refresh clears _stale_version_policy_repos, a caller's older stale_cloud_pol is revalidated against current memory.
            self.assertNotIn(REPO, rec_db._stale_version_policy_repos)
            self.assertIsNone(rec_db._effective_publish_context(REPO, GATE_STATUS_CONTEXT, stale_cloud_pol))

            store.upsert_repo_policy(REPO, docs_proj, updated_by=f"github_api_auto_read:v1:{tag}", now=server.clock())
            rec_err = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            def _fail_snapshot(*_a: object, **_kw: object) -> None:
                store.upsert_repo_policy(REPO, gha_proj, updated_by=cur_actor, now=server.clock())
                raise GitHubAPIError(500, "GET", "/snapshot", "transient")
            pr_payload = {"state": "open", "head": {"sha": "a" * 40}, "base": {"repo": {"id": 1, "default_branch": "main", "private": True}}}
            with (
                mock.patch.object(cli_on, "get_pull_request", return_value=pr_payload),
                mock.patch.object(rec_err, "_build_snapshot", side_effect=_fail_snapshot),
                mock.patch.object(cli_on, "publish_commit_status_idempotent") as pub_mock,
            ):
                err_res = rec_err.reconcile_pr(REPO, 7)
            self.assertEqual((err_res.status, err_res.publish_result, pub_mock.call_count), ("error", None, 0))

            # Transient SQLite write failure after a successful refresh preserves in-memory freshness metadata
            # when unpinned, honors a concurrent newer v2 auto-read row, and honors a concurrent operator pin.
            store.upsert_repo_policy(REPO, gha_proj, updated_by=f"github_api_auto_read:v1:{tag}", now=server.clock())
            rec_wr = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, trusted_audit_app_slugs=("code-mower-app",), policy_auto_read_ttl_seconds=300.0)
            self.assertEqual(rec_wr.get_repo_policy(REPO).gate_publisher, "actions")
            with mock.patch.object(store, "upsert_repo_policy", side_effect=GateStateStoreError("busy")):
                fresh_mem = rec_wr._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert fresh_mem is not None
            self.assertEqual((fresh_mem.gate_publisher, REPO in rec_wr._policy_cached_at, REPO in rec_wr._stale_version_policy_repos, worker_api._include_structured_findings_enabled(rec_wr, REPO, None)), ("cloud_app", True, False, True))
            # Unpersisted fallback still revalidates against SQLite (picking up a concurrent newer v2 actions row) and enforces TTL expiry.
            store.upsert_repo_policy(REPO, gha_proj, updated_by=cur_actor, now=server.clock() + 1.0)
            self.assertEqual((rec_wr.get_repo_policy(REPO).gate_publisher, rec_wr._effective_publish_context(REPO, GATE_STATUS_CONTEXT, fresh_mem)), ("actions", None))

            # Successful refresh adopts a newer concurrent v2 row written while GitHub fetch was in flight instead of overwriting SQLite.
            store.upsert_repo_policy(REPO, docs_proj, updated_by=f"github_api_auto_read:v1:{tag}", now=server.clock())
            rec_conc = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            orig_fetch = cli_on.get_default_branch_policy_text
            def _fetch_with_concurrent_v2(*a: object, **kw: object) -> object:
                res = orig_fetch(*a, **kw)
                store.upsert_repo_policy(REPO, gha_proj, updated_by=cur_actor, now=server.clock() + 2.0)
                return res
            with mock.patch.object(cli_on, "get_default_branch_policy_text", side_effect=_fetch_with_concurrent_v2):
                conc_res = rec_conc._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            self.assertEqual((conc_res.gate_publisher, policy_parity.parse_repo_policy_projection(store.get_repo_policy(REPO)["policy"]).gate_publisher), ("actions", "actions"))

            store.upsert_repo_policy(REPO, docs_proj, updated_by=f"github_api_auto_read:v1:{tag}", now=server.clock())
            rec_v2_wr = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            orig_upsert = store.upsert_repo_policy
            def _v2_then_fail(*_a: object, **_kw: object) -> None:
                orig_upsert(REPO, gha_proj, updated_by=cur_actor, now=server.clock() + 5.0)
                raise GateStateStoreError("busy")
            with mock.patch.object(store, "upsert_repo_policy", side_effect=_v2_then_fail):
                v2_res = rec_v2_wr._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert v2_res is not None
            self.assertEqual((v2_res.gate_publisher, REPO in rec_v2_wr._pinned_policy_repos), ("actions", False))

            store.upsert_repo_policy(REPO, gha_proj, updated_by=f"github_api_auto_read:v1:{tag}", now=server.clock())
            rec_pin_wr = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            def _pin_then_fail(*_a: object, **_kw: object) -> None:
                orig_upsert(REPO, gha_proj, updated_by="operator", now=server.clock())
                raise GateStateStoreError("busy")
            with mock.patch.object(store, "upsert_repo_policy", side_effect=_pin_then_fail):
                pin_res = rec_pin_wr._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert pin_res is not None
            self.assertEqual((pin_res.gate_publisher, REPO in rec_pin_wr._pinned_policy_repos), ("actions", True))

            # If both SQLite write and reread fail after fetching an actions policy, keep the actions restriction in fallback memory.
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_GHA_PUBLISHER, sha=BLOB_1)
            store.upsert_repo_policy(REPO, docs_proj, updated_by=f"github_api_auto_read:v1:{tag}", now=server.clock())
            rec_rw = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            v1_row = store.get_repo_policy(REPO)
            with mock.patch.object(store, "upsert_repo_policy", side_effect=GateStateStoreError("busy")), mock.patch.object(store, "get_repo_policy", side_effect=[v1_row, GateStateStoreError("busy"), GateStateStoreError("busy")]):
                rw_res = rec_rw._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
                self.assertEqual((rw_res.policy_error, rw_res.gate_publisher, rec_rw._effective_publish_context(REPO, GATE_STATUS_CONTEXT, None)), (None, "actions", None))
            # After SQLite recovers with the older stale v1 cloud_app row, the freshly fetched actions restriction still holds until TTL expires.
            self.assertEqual((rec_rw.get_repo_policy(REPO).gate_publisher, rec_rw._effective_publish_context(REPO, GATE_STATUS_CONTEXT, None)), ("actions", None))
            server.clock.sleep(301.0)
            self.assertEqual((rec_rw.get_repo_policy(REPO), rec_rw._effective_publish_context(REPO, GATE_STATUS_CONTEXT, None)), (None, GATE_STATUS_CONTEXT))
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_WITH_DOCS, sha=BLOB_1)

            # get_repo_policy with stale cached default_branch drops memory without deleting a shared SQLite row.
            rel_actor = f"github_api_auto_read:v{policy_parity.POLICY_PROJECTION_VERSION}:{Reconciler._branch_tag('release')}"
            store.upsert_repo_policy(REPO, gha_proj, updated_by=rel_actor, now=server.clock())
            rec_cached_br = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            self.assertEqual((rec_cached_br.get_repo_policy(REPO), store.get_repo_policy(REPO)["updated_by"]), (None, rel_actor))

            # Operator-pinned row is hydrated and pinned.
            store.upsert_repo_policy(REPO, gha_proj, updated_by="operator", now=server.clock())
            rec_op = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
            worker_api.wire_state_store(rec_op, store, None, enable_dispatch=False)
            self.assertIn(REPO, rec_op._pinned_policy_repos)
            self.assertEqual(rec_op.get_repo_policy(REPO).gate_publisher, "actions")


if __name__ == "__main__":
    unittest.main()
