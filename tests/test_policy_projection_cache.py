"""Unit tests for SQLite policy-projection cache versioning (Ref #1485)."""
from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from code_mower.github_app import Reconciler, cli as github_app_cli, policy_parity, worker_api
from code_mower.github_app.state_store import GateStateStore, GateStateStoreValidationError
from tests.test_github_app import WEBHOOK_HMAC_FIXTURE
from tests.test_github_app_policy_auto_read import BLOB_1, POLICY_V1, POLICY_V2_A, REPO, _AutoReadServer, _make_client

POLICY_WITH_DOCS = (
    "version: 2\n"
    "preset: solo\n"
    "blocking:\n"
    "  severities: [P0, P1, P2]\n"
    "  docs_only_severities: [P0, P1]\n"
    "  p2_round_limit: 6\n"
    "lanes: [codex, claude]\n"
    "gate_publisher: cloud_app\n"
)


class PolicyProjectionCacheVersionTests(unittest.TestCase):
    def test_actor_tag_parsing_and_validation(self) -> None:
        tag = Reconciler._branch_tag("main")
        self.assertGreaterEqual(policy_parity.POLICY_PROJECTION_VERSION, 2)
        self.assertEqual(Reconciler._auto_read_actor_tag("github_api_auto_read"), (True, None, 1))
        self.assertEqual(Reconciler._auto_read_actor_tag(f"github_api_auto_read:{tag}"), (True, tag, 1))
        self.assertEqual(Reconciler._auto_read_actor_tag(f"github_api_auto_read:v1:{tag}"), (True, tag, 1))
        self.assertEqual(Reconciler._auto_read_actor_tag(f"github_api_auto_read:v2:{tag}"), (True, tag, 2))
        self.assertEqual(Reconciler._auto_read_actor_tag(f"github_api_auto_read:v42:{tag}"), (True, tag, 42))
        for malformed in (
            "github_api_auto_read:",
            f"github_api_auto_read:v0:{tag}",
            f"github_api_auto_read:v02:{tag}",
            f"github_api_auto_read:v-1:{tag}",
            f"github_api_auto_read:vX:{tag}",
            "github_api_auto_read:v2:not-a-branch-tag",
            f"github_api_auto_read:v2:{tag.upper()}",
            f"github_api_auto_read:v2:{tag}:extra",
            f"github_api_auto_read:v2:{tag}\n",
            "github_api_auto_read:short",
        ):
            self.assertEqual(Reconciler._auto_read_actor_tag(malformed), (True, None, None), malformed)
        for non_auto in (
            None,
            "",
            123,
            "operator",
            "operator-pin",
            "policy-sync",
            f"github-api-auto-read:v2:{tag}",
            f"GITHUB_API_AUTO_READ:v2:{tag}",
            f"github_api_auto_read_extra:{tag}",
        ):
            self.assertEqual(Reconciler._auto_read_actor_tag(non_auto), (False, None, None), repr(non_auto))

    def test_purge_stale_auto_read_policies_preserves_current_and_pinned(self) -> None:
        tag = Reconciler._branch_tag("main")
        proj = policy_parity.export_repo_policy_projection(POLICY_V2_A)
        cur_ver = policy_parity.POLICY_PROJECTION_VERSION
        with GateStateStore(":memory:") as store:
            store.upsert_repo_policy("acme/legacy-bare", proj, updated_by="github_api_auto_read")
            store.upsert_repo_policy("acme/legacy-tag", proj, updated_by=f"github_api_auto_read:{tag}")
            store.upsert_repo_policy("acme/older-v1", proj, updated_by=f"github_api_auto_read:v1:{tag}")
            store.upsert_repo_policy("acme/newer-v99", proj, updated_by=f"github_api_auto_read:v99:{tag}")
            store.upsert_repo_policy("acme/malformed-ver", proj, updated_by=f"github_api_auto_read:vX:{tag}")
            store.upsert_repo_policy("acme/malformed-tag", proj, updated_by=f"github_api_auto_read:v{cur_ver}:badtag")
            store.upsert_repo_policy("acme/current-v2", proj, updated_by=f"github_api_auto_read:v{cur_ver}:{tag}")
            store.upsert_repo_policy("acme/pinned-op", proj, updated_by="operator")
            store.upsert_repo_policy("acme/pinned-sync", proj, updated_by="policy-sync")
            store.upsert_repo_policy("acme/lookalike", proj, updated_by=f"GITHUB_API_AUTO_READ:v1:{tag}")

            purged = store.purge_stale_auto_read_policies()
            self.assertEqual(purged, 6)
            self.assertEqual(
                sorted(store.list_repo_policies()),
                ["acme/current-v2", "acme/lookalike", "acme/pinned-op", "acme/pinned-sync"],
            )
            # Idempotent on second call.
            self.assertEqual(store.purge_stale_auto_read_policies(), 0)
            # Explicit future expected_version purges current v2 while preserving pinned rows.
            self.assertEqual(store.purge_stale_auto_read_policies(expected_version=cur_ver + 1), 1)
            self.assertEqual(
                sorted(store.list_repo_policies()),
                ["acme/lookalike", "acme/pinned-op", "acme/pinned-sync"],
            )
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


if __name__ == "__main__":
    unittest.main()
