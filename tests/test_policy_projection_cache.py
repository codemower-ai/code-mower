"""Unit tests for SQLite policy-projection cache versioning (Ref #1485)."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from code_mower.github_app import Reconciler, cli as github_app_cli, compute_webhook_signature, policy_parity, worker_api
from code_mower.github_app.audit_dispatch import AuditDispatchKey
from code_mower.github_app.state_store import GateStateStore, GateStateStoreError, GateStateStoreValidationError
from tests.test_github_app import WEBHOOK_HMAC_FIXTURE
from tests.test_github_app_policy_auto_read import BLOB_1, POLICY_V1, POLICY_V2_A, REPO, SHA_A, _AutoReadServer, _make_client

POLICY_GHA_PUBLISHER = "version: 2\npreset: solo\nlanes: [codex, claude]\ngate_publisher: github_actions\n"
POLICY_WITH_DOCS = (
    "version: 2\npreset: solo\nblocking:\n  severities: [P0, P1, P2]\n"
    "  docs_only_severities: [P0, P1]\n  p2_round_limit: 6\nlanes: [codex, claude]\ngate_publisher: cloud_app\n"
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
            None, "", 123, "operator", "operator-pin", "policy-sync",
            f"github-api-auto-read:v2:{tag}", f"GITHUB_API_AUTO_READ:v2:{tag}", f"github_api_auto_read_extra:{tag}",
        ):
            self.assertEqual(Reconciler._auto_read_actor_tag(non_auto), (False, None, None), repr(non_auto))

    def test_purge_stale_auto_read_policies_preserves_current_and_pinned(self) -> None:
        tag = Reconciler._branch_tag("main")
        proj = policy_parity.export_repo_policy_projection(POLICY_V2_A)
        cur_ver = policy_parity.POLICY_PROJECTION_VERSION
        with GateStateStore(":memory:") as store:
            for slug, actor in (
                ("acme/legacy-bare", "github_api_auto_read"),
                ("acme/legacy-tag", f"github_api_auto_read:{tag}"),
                ("acme/older-v1", f"github_api_auto_read:v1:{tag}"),
                ("acme/newer-v99", f"github_api_auto_read:v99:{tag}"),
                ("acme/malformed-ver", f"github_api_auto_read:vX:{tag}"),
                ("acme/malformed-tag", f"github_api_auto_read:v{cur_ver}:badtag"),
                ("acme/current-v2", f"github_api_auto_read:v{cur_ver}:{tag}"),
                ("acme/pinned-op", "operator"),
                ("acme/pinned-sync", "policy-sync"),
                ("acme/lookalike", f"GITHUB_API_AUTO_READ:v1:{tag}"),
            ):
                store.upsert_repo_policy(slug, proj, updated_by=actor)

            self.assertEqual(store.purge_stale_auto_read_policies(), 6)
            self.assertEqual(sorted(store.list_repo_policies()), ["acme/current-v2", "acme/lookalike", "acme/pinned-op", "acme/pinned-sync"])
            self.assertEqual(store.purge_stale_auto_read_policies(), 0)
            self.assertEqual(store.purge_stale_auto_read_policies(expected_version=cur_ver + 1), 1)
            self.assertEqual(sorted(store.list_repo_policies()), ["acme/lookalike", "acme/pinned-op", "acme/pinned-sync"])
            for bad_ver in (0, -1, True, False, "2", None):
                with self.assertRaises(GateStateStoreValidationError):
                    store.purge_stale_auto_read_policies(expected_version=bad_ver)  # type: ignore[arg-type]

    def test_load_evicts_stale_and_malformed_auto_read_but_hits_v2_and_preserves_pinned(self) -> None:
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
                    loaded = rec._load_policy_from_store_locked(REPO, fail_closed=True, default_branch="main", repo_private=True)
                self.assertIsNone(loaded, stale_actor)
                self.assertIsNone(store.get_repo_policy(REPO), stale_actor)

                # Re-seed stale row and resolve directly: must evict and immediately re-read new fields from GitHub.
                store.upsert_repo_policy(REPO, stale_proj, updated_by=stale_actor, now=server.clock())
                rec_resolve = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
                resolved = rec_resolve._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
                assert resolved is not None
                self.assertEqual(resolved.docs_only_severities, ("P0", "P1"), stale_actor)
                self.assertEqual(len(server.content_calls), 1, stale_actor)
                saved = store.get_repo_policy(REPO)
                assert saved is not None
                self.assertEqual(saved["updated_by"], cur_actor, stale_actor)

            # Matching v2 row hits SQLite cache without any GitHub API call.
            server.content_calls.clear()
            rec_hit = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            cached = rec_hit._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert cached is not None
            self.assertEqual(cached.docs_only_severities, ("P0", "P1"))
            self.assertEqual(server.content_calls, [])

            # Operator-pinned row is never evicted and never triggers auto-read.
            store.upsert_repo_policy(REPO, pinned_proj, updated_by="operator", now=server.clock())
            rec_pin = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=300.0)
            resolved_pin = rec_pin._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert resolved_pin is not None
            self.assertEqual(resolved_pin.p2_round_limit, 5)
            self.assertEqual(store.get_repo_policy(REPO)["updated_by"], "operator")
            self.assertEqual(server.content_calls, [])

    def test_wire_state_store_skips_and_evicts_stale_rows_on_startup(self) -> None:
        server = _AutoReadServer()
        cli_on = _make_client(server, allow_private=True, default_branches={REPO: "main"})
        cli_off = _make_client(server, profile_name="shadow", allow_cfg=False, allow_auto=False, allow_private=False)
        tag = Reconciler._branch_tag("main")
        cur_actor = f"github_api_auto_read:v{policy_parity.POLICY_PROJECTION_VERSION}:{tag}"
        proj = policy_parity.export_repo_policy_projection(POLICY_V2_A)

        with GateStateStore(":memory:", clock=server.clock) as store:
            # Shadow reconciler skips stale row without mutating SQLite.
            store.upsert_repo_policy(REPO, proj, updated_by=f"github_api_auto_read:{tag}", now=server.clock())
            rec_shadow = Reconciler(cli_off, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
            worker_api.wire_state_store(rec_shadow, store, None, enable_dispatch=False)
            self.assertIsNone(rec_shadow.get_repo_policy(REPO))
            self.assertIsNotNone(store.get_repo_policy(REPO))

            # Auto-read-enabled reconcilers skip stale/malformed rows on wire_state_store without pinning
            # (leaving SQLite untouched during startup hydration so sibling reconcilers cannot race and pin);
            # first read via get_repo_policy evicts the stale row fail-closed.
            for stale_actor in (f"github_api_auto_read:{tag}", f"github_api_auto_read:v1:{tag}", f"github_api_auto_read:vX:{tag}"):
                store.upsert_repo_policy(REPO, proj, updated_by=stale_actor, now=server.clock())
                rec_on = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
                rec_peer = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
                worker_api.wire_state_store(rec_on, store, None, enable_dispatch=False)
                worker_api.wire_state_store(rec_peer, store, None, enable_dispatch=False)
                self.assertNotIn(REPO, rec_on._repo_policies, stale_actor)
                self.assertNotIn(REPO, rec_on._pinned_policy_repos, stale_actor)
                self.assertNotIn(REPO, rec_peer._repo_policies, stale_actor)
                self.assertNotIn(REPO, rec_peer._pinned_policy_repos, stale_actor)
                self.assertIsNone(rec_on.get_repo_policy(REPO), stale_actor)
                self.assertIsNone(store.get_repo_policy(REPO), stale_actor)

            # Matching v2 unexpired row is hydrated cleanly (not pinned).
            store.upsert_repo_policy(REPO, proj, updated_by=cur_actor, now=server.clock())
            rec_v2 = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
            worker_api.wire_state_store(rec_v2, store, None, enable_dispatch=False)
            self.assertEqual(rec_v2.get_repo_policy(REPO).p2_round_limit, 4)
            self.assertNotIn(REPO, rec_v2._pinned_policy_repos)

            # Operator-pinned row is hydrated and pinned.
            store.upsert_repo_policy(REPO, proj, updated_by="operator", now=server.clock())
            rec_op = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
            worker_api.wire_state_store(rec_op, store, None, enable_dispatch=False)
            self.assertEqual(rec_op.get_repo_policy(REPO).p2_round_limit, 4)
            self.assertIn(REPO, rec_op._pinned_policy_repos)

    def test_cli_serve_startup_purges_stale_auto_read_before_wire(self) -> None:
        tag = Reconciler._branch_tag("main")
        cur_ver = policy_parity.POLICY_PROJECTION_VERSION
        proj = policy_parity.export_repo_policy_projection(POLICY_V2_A)
        stale_repo, fresh_repo, pinned_repo = "acme/stale", "acme/fresh", "acme/pinned"

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gate.db"
            with GateStateStore(db_path) as seed:
                seed.upsert_repo_policy(stale_repo, proj, updated_by=f"github_api_auto_read:{tag}")
                seed.upsert_repo_policy(fresh_repo, proj, updated_by=f"github_api_auto_read:v{cur_ver}:{tag}")
                seed.upsert_repo_policy(pinned_repo, proj, updated_by="operator")

            env = {
                github_app_cli.ENV_APP_ID: "123",
                github_app_cli.ENV_APP_SLUG: "test-app",
                github_app_cli.ENV_PRIVATE_KEY: "dummy-pem",
                github_app_cli.ENV_WEBHOOK_SIGNING_KEY: "webhook-secret",
                github_app_cli.ENV_WORKER_TOKEN: "worker-secret",
                github_app_cli.ENV_REPO_ALLOWLIST: f"{stale_repo},{fresh_repo},{pinned_repo}",
                github_app_cli.ENV_PROFILE: "active_pr_ops",
                github_app_cli.ENV_GATE_STATE_DB: str(db_path),
                github_app_cli.ENV_ALLOW_POLICY_AUTO_READ: "1",
            }
            captured: dict[str, Reconciler] = {}

            def _capture_server(reconciler: Reconciler, **_kwargs: object) -> None:
                captured["reconciler"] = reconciler
                raise ValueError("stop-after-wire")

            err = io.StringIO()
            with redirect_stderr(err), mock.patch.object(github_app_cli, "create_webhook_http_server", side_effect=_capture_server):
                rc = github_app_cli.main(["serve"], env=env)
            self.assertEqual(rc, 2)
            self.assertIn(f"purged 1 stale auto-read SQLite policy row(s) (expected projection v{cur_ver})", err.getvalue())
            self.assertNotIn(stale_repo, err.getvalue())
            with GateStateStore(db_path) as check:
                self.assertIsNone(check.get_repo_policy(stale_repo))
                self.assertIsNotNone(check.get_repo_policy(fresh_repo))
                self.assertIsNotNone(check.get_repo_policy(pinned_repo))
            self.assertIsNone(captured["reconciler"].get_repo_policy(stale_repo))
            self.assertIsNotNone(captured["reconciler"].get_repo_policy(fresh_repo))
            self.assertIn(pinned_repo, captured["reconciler"]._pinned_policy_repos)

            # Fail closed on purge_stale_auto_read_policies error.
            fail_err = io.StringIO()
            with redirect_stderr(fail_err), mock.patch.object(GateStateStore, "purge_stale_auto_read_policies", side_effect=GateStateStoreError("db busy")), mock.patch.object(github_app_cli, "create_webhook_http_server") as srv_mock:
                self.assertEqual(github_app_cli.main(["serve"], env=env), 2)
                srv_mock.assert_not_called()
            self.assertIn("db busy", fail_err.getvalue())

    def test_verdict_publication_refreshes_purged_stale_policy_on_demand(self) -> None:
        server = _AutoReadServer()
        server.set_pr(REPO, 12, head_sha=SHA_A, labels=("builder:antigravity",), repo_private=True)
        server.set_pr(REPO, 13, head_sha=SHA_A, labels=("builder:antigravity",), repo_private=True)
        cli = _make_client(server, allow_private=True)
        cli._allow_checks_write = True
        tag, worker_token, digest = Reconciler._branch_tag("main"), "worker-secret", "c" * 64

        def _claim_verdict(store: GateStateStore, pr_num: int) -> tuple[list[str], bytes]:
            store.enqueue_job(AuditDispatchKey(REPO, pr_num, SHA_A, "codex"), now=server.clock())
            job = store.claim_job("w-1", ["codex"], now=server.clock())
            assert job is not None
            raw = json.dumps({
                "lease_token": job["lease_token"], "worker_id": "w-1", "repo": REPO, "pr_number": pr_num,
                "head_sha": SHA_A, "lane": "codex", "verdict": "pass", "digest": digest, "summary": "All clean",
            }).encode("utf-8")
            return [compute_webhook_signature(raw, worker_token)], raw

        with GateStateStore(":memory:", clock=server.clock) as store:
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_GHA_PUBLISHER), updated_by=f"github_api_auto_read:{tag}", now=server.clock())
            self.assertEqual(store.purge_stale_auto_read_policies(), 1)
            rec = Reconciler(cli, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, trusted_audit_app_slugs=("code-mower-app",))
            cb = worker_api.wire_state_store(rec, store, None, trusted_lanes=("codex",))
            sig, raw = _claim_verdict(store, 12)

            # When on-demand policy refresh fails (missing policy file), fail closed (503 retryable) with zero stranded reservations.
            with mock.patch.object(cli, "create_audit_check_run") as create_mock:
                st1, body1 = worker_api.handle_audit_verdict(sig, raw, reconciler=rec, audit_verdict_secret="", worker_token=worker_token, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=cb)
                self.assertEqual((st1, body1["retryable"], store._conn_or_raise().execute("SELECT COUNT(*) FROM audit_job_publications").fetchone()[0]), (503, True, 0))
                create_mock.assert_not_called()

                # Once policy file is readable as github_actions publisher, verdict callback refreshes on demand and returns 409 shadow_mode_blocked.
                server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_GHA_PUBLISHER, sha=BLOB_1)
                st2, body2 = worker_api.handle_audit_verdict(sig, raw, reconciler=rec, audit_verdict_secret="", worker_token=worker_token, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=cb)
                self.assertEqual((st2, body2["reason"], rec.get_repo_policy(REPO).gate_publisher), (409, "shadow_mode_blocked", "actions"))
                create_mock.assert_not_called()

            # For a cloud_app repo with purged stale cache, on-demand refresh succeeds and publishes on the first attempt.
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_WITH_DOCS, sha=BLOB_1)
            rec.invalidate_repo_policy(REPO)
            sig2, raw2 = _claim_verdict(store, 13)
            with mock.patch.object(cli, "list_check_runs", return_value=[]), mock.patch.object(cli, "create_audit_check_run") as create_mock:
                st3, body3 = worker_api.handle_audit_verdict(sig2, raw2, reconciler=rec, audit_verdict_secret="", worker_token=worker_token, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=cb)
                self.assertEqual((st3, body3["status"], rec.get_repo_policy(REPO).docs_only_severities), (202, "completed", ("P0", "P1")))
                create_mock.assert_called_once()

            # Expired cached policy refreshes live repo metadata (default_branch main -> release) before reading policy;
            # missing default_branch or private flag in live PR payload fails closed without falling back to stale metadata.
            server.set_pr(REPO, 14, head_sha=SHA_A, labels=("builder:antigravity",), repo_private=True)
            server.prs[(REPO, 14)]["base"]["repo"]["default_branch"] = ""
            server.set_policy_file(REPO, ".code-mower/policy.yml", "release", POLICY_GHA_PUBLISHER, sha=BLOB_1)
            self.assertEqual(rec.get_repo_policy_snapshot(REPO)[1], False)
            server.clock.sleep(rec._policy_auto_read_ttl_seconds + 1.0)
            self.assertEqual(rec.get_repo_policy_snapshot(REPO)[1], True)
            sig3, raw3 = _claim_verdict(store, 14)
            with mock.patch.object(cli, "create_audit_check_run") as create_mock:
                st_miss, body_miss = worker_api.handle_audit_verdict(sig3, raw3, reconciler=rec, audit_verdict_secret="", worker_token=worker_token, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=cb)
                self.assertEqual((st_miss, body_miss["retryable"]), (503, True))
                # Missing private flag keeps refresh_required=True across retries even when default_branch is populated.
                server.prs[(REPO, 14)]["base"]["repo"]["default_branch"] = "release"
                server.prs[(REPO, 14)]["base"]["repo"].pop("private", None)
                st_nopriv, body_nopriv = worker_api.handle_audit_verdict(sig3, raw3, reconciler=rec, audit_verdict_secret="", worker_token=worker_token, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=cb)
                self.assertEqual((st_nopriv, body_nopriv["retryable"], rec.get_repo_policy_snapshot(REPO)[1]), (503, True, True))
                server.prs[(REPO, 14)]["base"]["repo"]["private"] = True
                st4, body4 = worker_api.handle_audit_verdict(sig3, raw3, reconciler=rec, audit_verdict_secret="", worker_token=worker_token, state_store=store, trusted_lanes=("codex",), audit_dispatch_ledger=None, on_audit_verdict=cb)
                self.assertEqual((st4, body4["reason"], rec.get_repo_policy_snapshot(REPO)[1]), (409, "shadow_mode_blocked", False))
                cli._record_repo_meta(REPO, {"default_branch": "release"})
                self.assertEqual(rec.get_repo_policy_snapshot(REPO)[1], True)
                create_mock.assert_not_called()

    def test_startup_hydration_validates_original_cache_actor_on_concurrent_eviction(self) -> None:
        server = _AutoReadServer()
        cli_on = _make_client(server, allow_private=True, default_branches={REPO: "main"})
        tag = Reconciler._branch_tag("main")
        cur_actor = f"github_api_auto_read:v{policy_parity.POLICY_PROJECTION_VERSION}:{tag}"
        stale_proj = policy_parity.export_repo_policy_projection(POLICY_V2_A)
        fresh_proj = policy_parity.export_repo_policy_projection(POLICY_WITH_DOCS)
        stale_pol = policy_parity.parse_repo_policy_projection(stale_proj)
        fresh_pol = policy_parity.parse_repo_policy_projection(fresh_proj)

        with GateStateStore(":memory:", clock=server.clock) as store:
            # Stale v1 row evicted before set_repo_policy must NEVER be pinned when source_actor is supplied.
            rec = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock, state_store=store)
            rec.set_repo_policy(REPO, stale_pol, source_actor=f"github_api_auto_read:v1:{tag}", source_updated_at=server.clock())
            self.assertNotIn(REPO, rec._pinned_policy_repos)
            self.assertIsNone(rec.get_repo_policy(REPO))

            # Valid v2 row concurrently evicted before set_repo_policy must NOT be pinned or hydrated.
            rec.set_repo_policy(REPO, fresh_pol, source_actor=cur_actor, source_updated_at=server.clock())
            self.assertNotIn(REPO, rec._pinned_policy_repos)
            self.assertIsNone(rec.get_repo_policy(REPO))

            # Operator row concurrently deleted or replaced by an auto-read row must NOT be pinned.
            rec.set_repo_policy(REPO, stale_pol, source_actor="operator", source_updated_at=server.clock())
            self.assertNotIn(REPO, rec._pinned_policy_repos)
            store.upsert_repo_policy(REPO, fresh_proj, updated_by=cur_actor, now=server.clock())
            rec.set_repo_policy(REPO, stale_pol, source_actor="operator", source_updated_at=server.clock())
            self.assertNotIn(REPO, rec._pinned_policy_repos)

            # Valid v2 row concurrently replaced by operator pin must NOT overwrite/pin stale auto-read policy.
            store.upsert_repo_policy(REPO, stale_proj, updated_by="operator", now=server.clock())
            rec.set_repo_policy(REPO, fresh_pol, source_actor=cur_actor, source_updated_at=server.clock())
            self.assertNotIn(REPO, rec._pinned_policy_repos)
            self.assertEqual(rec.get_repo_policy(REPO), stale_pol)
            self.assertIn(REPO, rec._pinned_policy_repos)

            # wire_state_store passes original source_actor so concurrent purge during hydration never pins.
            store.delete_repo_policy(REPO)
            store.upsert_repo_policy(REPO, stale_proj, updated_by=f"github_api_auto_read:v1:{tag}", now=server.clock())
            rec_race = Reconciler(cli_on, webhook_secret=WEBHOOK_HMAC_FIXTURE, clock=server.clock)
            orig_list = store.list_repo_policies
            def _list_then_purge() -> dict[str, dict[str, object]]:
                rows = orig_list()
                store.purge_stale_auto_read_policies()
                return rows
            with mock.patch.object(store, "list_repo_policies", side_effect=_list_then_purge):
                worker_api.wire_state_store(rec_race, store, None, enable_dispatch=False)
            self.assertNotIn(REPO, rec_race._pinned_policy_repos)
            self.assertIsNone(rec_race.get_repo_policy(REPO))


if __name__ == "__main__":
    unittest.main()
