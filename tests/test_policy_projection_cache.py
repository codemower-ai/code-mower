"""Focused tests for versioned SQLite auto-read policy cache tags (Ref #1485)."""
from __future__ import annotations

import hashlib, unittest  # noqa: E401
from unittest import mock

from code_mower.github_app import Reconciler, policy_parity
from code_mower.github_app.state_store import GateStateStore
from tests.test_github_app_policy_auto_read import BLOB_1, POLICY_V2_A, POLICY_V2_C, REPO, _AutoReadServer, _make_client

POLICY_WITH_NEW_FIELDS = POLICY_V2_A + "effort: low\npublication:\n  include_structured_findings: true\n"


class PolicyProjectionCacheVersionTests(unittest.TestCase):
    def test_branch_tag_incorporates_policy_projection_version(self) -> None:
        legacy_tag = hashlib.sha256(b"main").hexdigest()[:24]
        v8_tag = Reconciler._branch_tag("main")
        self.assertEqual(policy_parity.POLICY_PROJECTION_VERSION, 8)
        self.assertEqual(v8_tag, hashlib.sha256(b"v8:main").hexdigest()[:24])
        self.assertNotEqual(v8_tag, legacy_tag)
        with mock.patch.object(policy_parity, "POLICY_PROJECTION_VERSION", 9):
            self.assertEqual(Reconciler._branch_tag("main"), hashlib.sha256(b"v9:main").hexdigest()[:24])
            self.assertNotEqual(Reconciler._branch_tag("main"), v8_tag)

    def test_legacy_unexpired_rows_refresh_and_upgrade_immediately(self) -> None:
        legacy_tag = hashlib.sha256(b"main").hexdigest()[:24]
        v7_tag = hashlib.sha256(b"v7:main").hexdigest()[:24]
        expected_actor = f"github_api_auto_read:{Reconciler._branch_tag('main')}"
        stale_proj = policy_parity.export_repo_policy_projection(POLICY_V2_A)
        for stale_actor in ("github_api_auto_read", f"github_api_auto_read:{legacy_tag}", f"github_api_auto_read:{v7_tag}"):
            server = _AutoReadServer()
            server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_WITH_NEW_FIELDS, sha=BLOB_1)
            cli = _make_client(server, allow_private=True, default_branches={REPO: "main"})
            with GateStateStore(":memory:", clock=server.clock) as store:
                store.upsert_repo_policy(REPO, stale_proj, updated_by=stale_actor, now=server.clock())
                rec = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
                resolved = rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
                assert resolved is not None and resolved.policy_error is None
                row = store.get_repo_policy(REPO)
                assert row is not None
                self.assertEqual(
                    (resolved.include_structured_findings, resolved.effort, len(server.content_calls), row["updated_by"]),
                    (True, "low", 1, expected_actor),
                    stale_actor,
                )
        # Unexpired v6 row must fail closed when only retired v1 code-mower.yml exists (no .code-mower/policy.yml).
        server_missing = _AutoReadServer()
        cli_missing = _make_client(server_missing, allow_private=True, default_branches={REPO: "main"})
        with GateStateStore(":memory:", clock=server_missing.clock) as store:
            store.upsert_repo_policy(REPO, stale_proj, updated_by=f"github_api_auto_read:{v7_tag}", now=server_missing.clock())
            rec_missing = Reconciler(cli_missing, clock=server_missing.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
            resolved_missing = rec_missing._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert resolved_missing is not None
            self.assertEqual((resolved_missing.policy_error, len(server_missing.content_calls)), ("repo_policy_not_found", 1))

    def test_fresh_v2_row_hits_cache_and_operator_pin_is_untouched(self) -> None:
        server = _AutoReadServer()
        server.set_policy_file(REPO, ".code-mower/policy.yml", "main", POLICY_V2_A, sha=BLOB_1)
        cli = _make_client(server, allow_private=True, default_branches={REPO: "main"})
        v2_actor = f"github_api_auto_read:{Reconciler._branch_tag('main')}"
        with GateStateStore(":memory:", clock=server.clock) as store:
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_WITH_NEW_FIELDS), updated_by=v2_actor, now=server.clock())
            rec = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=3600.0)
            pol = rec._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert pol is not None and pol.policy_error is None
            self.assertEqual((pol.include_structured_findings, pol.effort, server.content_calls), (True, "low", []))
            store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(POLICY_V2_C), updated_by="operator", now=server.clock())
            rec_pin = Reconciler(cli, clock=server.clock, state_store=store, policy_auto_read_ttl_seconds=60.0)
            server.clock.sleep(120.0)
            pol_pin = rec_pin._resolve_repo_policy(REPO, default_branch="main", repo_private=True)
            assert pol_pin is not None and pol_pin.policy_error is None
            self.assertEqual((pol_pin.p2_round_limit, store.get_repo_policy(REPO)["updated_by"], server.content_calls), (5, "operator", []))


if __name__ == "__main__":
    unittest.main()
