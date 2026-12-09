"""Stdlib unittest coverage for observe-only ShadowOperator and Board lifecycle view."""

from __future__ import annotations

import json
import math
from pathlib import Path
import tempfile
import unittest

from code_mower import __version__
from code_mower.operator_store import (
    MAX_METADATA_BYTES, IdempotencyConflictError, OperatorStore, StoreSchemaError, StoreValidationError, _serialize_metadata,
)
from code_mower.operator_store_ops import prune_terminal_records
from code_mower.shadow_operator import (
    LIFECYCLE_VIEW_SCHEMA, ObservedPrSnapshot, ShadowOperator, _observation_idempotency_key, build_operator_lifecycle_view,
)

SHA40, SHA64 = "a" * 40, "b" * 64


def _snap(
    pr_number: int = 1, *, repo: str = "codemower-ai/code-mower", head_sha: str = SHA40,
    gate_state: str = "waiting", observed_at: float = 100.0, pending_lanes: tuple[str, ...] = ("codex",),
    blocked_lanes: tuple[str, ...] = (), action_needed: str = "wait_for_reviews",
) -> ObservedPrSnapshot:
    return ObservedPrSnapshot(
        repo=repo, pr_number=pr_number, head_sha=head_sha, gate_state=gate_state,
        observed_at=observed_at, pending_lanes=pending_lanes, blocked_lanes=blocked_lanes, action_needed=action_needed,
    )


class ShadowOperatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "state" / "operator.db"

    def tearDown(self) -> None: self._tmp.cleanup()

    def test_tick_observe_happy_path_idempotency_and_stale_order(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            op = ShadowOperator(store, lease_key="org/repo", owner_id="op-1", ttl_seconds=60.0, renewal_seconds=30.0)
            s1 = _snap(1, head_sha=SHA40, gate_state="waiting", observed_at=100.0, pending_lanes=("codex", "claude"), action_needed="wait_for_reviews")
            s2 = _snap(2, head_sha=SHA64, gate_state="ready", observed_at=100.0, pending_lanes=(), action_needed="none")
            res1 = op.tick_observe((s1, s2))
            self.assertEqual((res1.status, res1.lease_acquired, res1.fencing_token, res1.items_recorded, res1.items_unchanged, res1.intents_recorded), ("observed", True, 1, 2, 0, 2))
            self.assertEqual((res1.observe_only, res1.side_effects_executed, store.list_uncertain_intents(lease_key="org/repo")), (True, 0, ()))
            now[0] = 110.0  # Exact duplicate re-observation is idempotent and keeps fencing_token.
            res2 = op.tick_observe((s1, s2))
            self.assertEqual((res2.status, res2.fencing_token, res2.items_recorded, res2.items_unchanged, res2.intents_recorded), ("observed", 1, 0, 2, 0))
            now[0] = 120.0  # Newer observation updates state; older out-of-order observation does not regress state.
            res3 = op.tick_observe((_snap(1, head_sha=SHA64, gate_state="ready", observed_at=120.0, pending_lanes=(), action_needed="none"),))
            self.assertEqual((res3.items_recorded, res3.intents_recorded, store.get_work_item(s1.work_key).state), (1, 1, "ready"))
            now[0] = 125.0
            res4 = op.tick_observe((_snap(1, head_sha=SHA40, gate_state="needs_fix", observed_at=90.0, blocked_lanes=("codex",), action_needed="fix_findings"),))
            self.assertEqual((res4.items_recorded, res4.items_unchanged, store.get_work_item(s1.work_key).state), (0, 1, "ready"))
            # Equal-timestamp conflicting replay (observed_at == 120.0) must not regress state either.
            res_eq = op.tick_observe((_snap(1, head_sha=SHA40, gate_state="waiting", observed_at=120.0, pending_lanes=("codex",), action_needed="wait_for_reviews"),))
            self.assertEqual((res_eq.items_recorded, res_eq.items_unchanged, store.get_work_item(s1.work_key).state), (0, 1, "ready"))
            res5 = op.tick_observe(())
            self.assertEqual((res5.status, res5.lease_acquired, res5.items_recorded, res5.side_effects_executed), ("observed", True, 0, 0))

    def test_lease_contention_standby_renewal_and_takeover_after_expiry(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            op1 = ShadowOperator(store, lease_key="org/repo", owner_id="op-1", ttl_seconds=60.0, renewal_seconds=30.0)
            op2 = ShadowOperator(store, lease_key="org/repo", owner_id="op-2", ttl_seconds=60.0, renewal_seconds=30.0)
            self.assertEqual(op1.tick_observe((_snap(1, observed_at=100.0),)).fencing_token, 1)
            now[0] = 110.0  # Active contention -> clean standby, zero mutations.
            standby = op2.tick_observe((_snap(1, gate_state="needs_you", observed_at=110.0, action_needed="owner_decision"), _snap(9, observed_at=110.0)))
            self.assertEqual((standby.lease_acquired, standby.status, standby.fencing_token, standby.items_recorded, standby.observe_only, standby.side_effects_executed), (False, "standby_lease_held_by_other", None, 0, True, 0))
            self.assertEqual((store.get_work_item("pr:codemower-ai/code-mower#1").state, store.get_work_item("pr:codemower-ai/code-mower#9")), ("waiting", None))
            now[0] = 140.0  # In renewal gap [130, 160), op2 still stands by while op1 renews keeping token 1.
            self.assertEqual((op2.tick_observe((_snap(9, observed_at=140.0),)).status, op1.tick_observe(()).fencing_token), ("standby_lease_held_by_other", 1))
            now[0] = 200.0  # Past expires_at (200): op2 takes over with token 2; op1 goes standby with zero stale writes.
            takeover = op2.tick_observe((_snap(1, gate_state="ready", observed_at=200.0, pending_lanes=(), action_needed="none"),))
            self.assertEqual((takeover.lease_acquired, takeover.status, takeover.fencing_token, takeover.items_recorded, store.get_work_item("pr:codemower-ai/code-mower#1").state), (True, "observed", 2, 1, "ready"))
            now[0] = 205.0
            stale = op1.tick_observe((_snap(1, gate_state="eval_failed", observed_at=205.0, action_needed="reconcile_failed_eval"),))
            self.assertEqual((stale.lease_acquired, stale.status, stale.items_recorded, store.get_work_item("pr:codemower-ai/code-mower#1").state), (False, "standby_lease_held_by_other", 0, "ready"))
            self.assertEqual((op2.release_lease(), op2.release_lease()), (True, False))
            self.assertEqual(build_operator_lifecycle_view(store, lease_key="org/repo")["lease"]["lease_state"], "unleased")

    def test_lifecycle_view_states_priority_freshness_version_drift_and_recovery(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            empty = build_operator_lifecycle_view(store, lease_key="org/repo", stale_after_seconds=300.0)
            self.assertEqual((empty["schema"], empty["observe_only"], empty["installed_version"], empty["serving_version"], empty["version_drift"]), (LIFECYCLE_VIEW_SCHEMA, True, __version__, __version__, False))
            self.assertEqual(empty["privacy_boundary"], {"loopback_default": True, "metadata_only": True, "source_uploaded": False})
            self.assertEqual((empty["lease"]["lease_state"], empty["lease"]["owner_id"], empty["lease"]["fencing_token"]), ("unleased", None, None))
            self.assertIsNone(empty["freshness"]["last_observed_at"])
            self.assertIsNone(empty["freshness"]["age_seconds"])
            self.assertEqual((empty["freshness"]["freshness_state"], empty["queue"]["recovery_needed"]), ("no_observations", False))

            op = ShadowOperator(store, lease_key="org/repo", owner_id="op-1", ttl_seconds=60.0, renewal_seconds=30.0)
            other = ShadowOperator(store, lease_key="org/other", owner_id="op-other", ttl_seconds=60.0, renewal_seconds=30.0)
            now[0] = 0.0  # Epoch-zero observed_at (0.0) is distinct from None; cross-lease isolation holds.
            op.tick_observe((_snap(10, gate_state="ready", observed_at=0.0, pending_lanes=(), action_needed="none"),))
            other.tick_observe((_snap(99, repo="org/other", gate_state="needs_you", observed_at=0.0, action_needed="owner_decision"),))
            v_zero = build_operator_lifecycle_view(store, lease_key="org/repo", stale_after_seconds=300.0)
            self.assertEqual((v_zero["freshness"]["last_observed_at"], v_zero["freshness"]["age_seconds"], v_zero["freshness"]["freshness_state"], v_zero["queue"]["total_active"]), (0.0, 0.0, "fresh", 1))

            now[0] = 100.0  # Populate all 6 gate states + tie-break keys and verify deterministic priority + version drift.
            op.tick_observe((
                _snap(6, gate_state="ready", observed_at=95.0, pending_lanes=(), action_needed="none"),
                _snap(5, gate_state="waiting", observed_at=96.0, pending_lanes=("codex",), action_needed="wait_for_reviews"),
                _snap(4, gate_state="stale", observed_at=97.0, pending_lanes=(), action_needed="none"),
                _snap(3, gate_state="needs_fix", observed_at=98.0, blocked_lanes=("codex",), action_needed="fix_findings"),
                _snap(2, gate_state="eval_failed", observed_at=99.0, blocked_lanes=("claude",), action_needed="reconcile_failed_eval"),
                _snap(1, gate_state="needs_you", observed_at=100.0, action_needed="owner_decision"),
            ))
            view = build_operator_lifecycle_view(store, lease_key="org/repo", stale_after_seconds=300.0, installed_version="1.6.9")
            self.assertEqual((view["version_drift"], view["installed_version"], view["serving_version"], view["lease"]["lease_state"]), (True, "1.6.9", __version__, "active"))
            self.assertEqual([i["gate_state"] for i in view["queue"]["active_items"]], ["needs_you", "eval_failed", "needs_fix", "stale", "waiting", "ready", "ready"])
            self.assertEqual([i["pr_number"] for i in view["queue"]["active_items"][-2:]], [10, 6])
            self.assertEqual(view["queue"]["counts"], {"ready": 2, "waiting": 1, "needs_fix": 1, "needs_you": 1, "stale": 1, "eval_failed": 1})
            self.assertEqual((view["freshness"]["last_observed_at"], view["freshness"]["age_seconds"], view["freshness"]["freshness_state"], view["queue"]["recovery_needed"]), (100.0, 0.0, "fresh", False))

            store.record_action_intent_fenced("org/repo", "op-1", 2, idempotency_key="uncertain-1", work_key="pr:codemower-ai/code-mower#1", action_type="manual")
            v_unc = build_operator_lifecycle_view(store, lease_key="org/repo")
            self.assertEqual((v_unc["queue"]["uncertain_intent_count"], v_unc["queue"]["recovery_needed"]), (1, True))
            store.settle_action_intent_fenced("org/repo", "op-1", 2, idempotency_key="uncertain-1", status="succeeded")

            now[0] = 135.0
            v_gap = build_operator_lifecycle_view(store, lease_key="org/repo", stale_after_seconds=300.0)
            self.assertEqual((v_gap["lease"]["lease_state"], v_gap["queue"]["recovery_needed"], v_gap["freshness"]["freshness_state"]), ("renewal_gap", True, "fresh"))
            now[0] = 450.0
            v_exp = build_operator_lifecycle_view(store, lease_key="org/repo", stale_after_seconds=300.0)
            self.assertEqual((v_exp["lease"]["lease_state"], v_exp["queue"]["recovery_needed"], v_exp["freshness"]["freshness_state"], v_exp["freshness"]["age_seconds"]), ("expired", True, "stale", 350.0))
            now[0] = 90.0
            v_skew = build_operator_lifecycle_view(store, lease_key="org/repo", stale_after_seconds=300.0)
            self.assertEqual((v_skew["lease"]["lease_state"], v_skew["lease"]["clock_skew"], v_skew["freshness"]["freshness_state"], v_skew["freshness"]["clock_skew"], v_skew["queue"]["recovery_needed"]), ("expired", True, "stale", True, True))

    def test_validation_rejects_bool_nan_invalid_sha_duplicates_and_corrupt_rows(self) -> None:
        with OperatorStore(self.db_path, clock=lambda: 100.0) as store:
            for bad in (True, False, 0, -1.0, math.nan, math.inf, "60"):
                with self.assertRaises(StoreValidationError):
                    ShadowOperator(store, lease_key="org/repo", owner_id="op-1", ttl_seconds=bad)  # type: ignore[arg-type]
                with self.assertRaises(StoreValidationError):
                    ShadowOperator(store, lease_key="org/repo", owner_id="op-1", stale_after_seconds=bad)  # type: ignore[arg-type]
                with self.assertRaises(StoreValidationError):
                    build_operator_lifecycle_view(store, lease_key="org/repo", stale_after_seconds=bad)  # type: ignore[arg-type]
            for bad_str in ("", "   ", 123):
                with self.assertRaises(StoreValidationError):
                    ShadowOperator(store, lease_key=bad_str, owner_id="op-1")  # type: ignore[arg-type]
                with self.assertRaises(StoreValidationError):
                    ShadowOperator(store, lease_key="org/repo", owner_id=bad_str)  # type: ignore[arg-type]
            with self.assertRaises(StoreValidationError):
                ShadowOperator(store, lease_key="org/repo", owner_id="op-1", ttl_seconds=30.0, renewal_seconds=30.0)
            for kwargs in (
                {"repo": "noslash"}, {"repo": "../evil"}, {"repo": "org/" + "GHP_" + "A" * 30},
                {"pr_number": True}, {"pr_number": 0},
                {"head_sha": "abc"}, {"head_sha": "A" * 40}, {"gate_state": "merged"},
                {"action_needed": "auto_merge"}, {"observed_at": True}, {"observed_at": math.nan},
                {"observed_at": -1.0}, {"pending_lanes": "codex"}, {"pending_lanes": ("a", "a")},
                {"blocked_lanes": ("/" + "Users/dev/repo",)},
            ):
                with self.assertRaises(StoreValidationError):
                    _snap(**kwargs)  # type: ignore[arg-type]
            op = ShadowOperator(store, lease_key="org/repo", owner_id="op-1")
            with self.assertRaises(StoreValidationError):
                op.retire_pr("org/" + "GHP_" + "A" * 30, 1)
            with self.assertRaises(StoreValidationError):
                op.tick_observe((_snap(1), _snap(1, gate_state="ready", action_needed="none")))
            self.assertIsNone(store.get_lease("org/repo"))
            op.tick_observe((_snap(1),))
            store._conn_or_raise().execute("UPDATE work_items SET state='bogus' WHERE lease_key='org/repo'")
            with self.assertRaises(StoreSchemaError):
                build_operator_lifecycle_view(store, lease_key="org/repo")

    def test_privacy_boundary_redacts_secrets_and_personal_paths(self) -> None:
        with OperatorStore(self.db_path, clock=lambda: 100.0) as store:
            ShadowOperator(store, lease_key="org/repo", owner_id="op-1").tick_observe((_snap(1, observed_at=100.0),))
            secret_tok, mac_home = "ghp_" + "Z" * 30, "/" + "Users/example"
            conn = store._conn_or_raise()
            conn.execute("UPDATE operator_leases SET owner_id=? WHERE lease_key='org/repo'", (f"Bearer {secret_tok}",))
            conn.execute(
                "UPDATE work_items SET payload_metadata_json=? WHERE work_key='pr:codemower-ai/code-mower#1'",
                (json.dumps({"repo": f"{mac_home}/repo", "diff": secret_tok, "prompt": "secret", "observed_at": 100.0, "pending_lanes": [f"{mac_home}/lane"]}),),
            )
            serialized = json.dumps(build_operator_lifecycle_view(store, lease_key="org/repo"))
            for forbidden in (secret_tok, mac_home, '"diff"', '"prompt"'):
                self.assertNotIn(forbidden, serialized)

    def test_reconciles_crashed_shadow_intent_and_bounds_polling_and_oversized_batch(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            op = ShadowOperator(store, lease_key="org/repo", owner_id="op-1", ttl_seconds=60.0, renewal_seconds=30.0)
            # 1. Pre-validation rejects batch with oversized snapshot before acquiring lease or writing earlier items.
            oversized = _snap(2, pending_lanes=tuple(f"lane-{i:04d}-" + "x" * 100 for i in range(180)))
            with self.assertRaises(StoreValidationError):
                op.tick_observe((_snap(1, observed_at=100.0), oversized))
            self.assertIsNone(store.get_lease("org/repo"))
            self.assertIsNone(store.get_work_item("pr:codemower-ai/code-mower#1"))

            # 2. Routine polling with advancing observed_at on unchanged PR state reuses 1 settled intent.
            for idx in range(5):
                now[0] = 100.0 + idx * 10.0
                res = op.tick_observe((_snap(1, head_sha=SHA40, gate_state="waiting", observed_at=now[0]),))
                self.assertEqual((res.items_recorded, res.intents_recorded, res.intents_reconciled), (1, 1 if idx == 0 else 0, 0))
            view = build_operator_lifecycle_view(store, lease_key="org/repo")
            self.assertEqual((view["freshness"]["last_observed_at"], view["store_totals"]["action_intents"]), (140.0, 1))

            # 3. Crash leaving a pending shadow_observe intent on an older SHA reconciles cleanly on next tick.
            lease = store.get_lease("org/repo")
            assert lease is not None
            store.record_action_intent_fenced(
                lease.lease_key, lease.owner_id, lease.fencing_token,
                idempotency_key="shadow-observe:crashed-old-sha", work_key="pr:codemower-ai/code-mower#1",
                action_type="shadow_observe", request_payload={"head_sha": SHA40, "observe_only": True},
            )
            self.assertTrue(build_operator_lifecycle_view(store, lease_key="org/repo")["queue"]["recovery_needed"])
            now[0] = 150.0
            rec = op.tick_observe((_snap(1, head_sha=SHA64, gate_state="ready", observed_at=150.0, pending_lanes=(), action_needed="none"),))
            after = build_operator_lifecycle_view(store, lease_key="org/repo")
            self.assertEqual((rec.intents_reconciled, rec.intents_recorded, after["queue"]["uncertain_intent_count"], after["queue"]["recovery_needed"]), (1, 1, 0, False))

    def test_repo_normalization_and_future_observed_at_handling(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            op = ShadowOperator(store, lease_key="org/repo", owner_id="op-1", ttl_seconds=60.0, renewal_seconds=30.0)
            # 1. Mixed-case repo duplicates in the same tick are rejected before lease acquire.
            with self.assertRaises(StoreValidationError):
                op.tick_observe((_snap(1, repo="Owner/Repo", observed_at=100.0), _snap(1, repo="owner/repo", observed_at=100.0)))
            self.assertIsNone(store.get_lease("org/repo"))
            # 2. Future observed_at > store._clock() is rejected before lease acquire or writes.
            with self.assertRaises(ValueError):
                op.tick_observe((_snap(1, repo="Owner/Repo", observed_at=105.0),))
            self.assertIsNone(store.get_lease("org/repo"))
            self.assertIsNone(store.get_work_item("pr:owner/repo#1"))
            # 3. Sequential ticks with mixed-case repo update the exact same canonical work_key.
            op.tick_observe((_snap(1, repo="Owner/Repo", gate_state="waiting", observed_at=100.0),))
            now[0] = 110.0
            op.tick_observe((_snap(1, repo="owner/repo", gate_state="ready", observed_at=110.0, pending_lanes=(), action_needed="none"),))
            self.assertEqual((store.get_work_item("pr:owner/repo#1").state, build_operator_lifecycle_view(store, lease_key="org/repo")["queue"]["total_active"]), ("ready", 1))
            # 4. Clock rollback preserves newer observations against stale replays while flagging skew honestly.
            now[0] = 200.0
            op.tick_observe((_snap(1, repo="owner/repo", gate_state="ready", observed_at=200.0, pending_lanes=(), action_needed="none"),))
            now[0] = 180.0
            skewed = build_operator_lifecycle_view(store, lease_key="org/repo")
            self.assertEqual((skewed["freshness"]["freshness_state"], skewed["freshness"]["clock_skew"]), ("stale", True))
            res = op.tick_observe((_snap(1, repo="owner/repo", gate_state="needs_fix", observed_at=150.0, blocked_lanes=("codex",), action_needed="fix_findings"),))
            kept = store.get_work_item("pr:owner/repo#1")
            self.assertEqual((res.items_recorded, res.items_unchanged, kept.state, kept.payload_metadata["observed_at"]), (0, 1, "ready", 200.0))

    def test_retire_pr_excludes_from_active_queue_allows_prune_and_reopen(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            op = ShadowOperator(store, lease_key="org/repo", owner_id="op-1", ttl_seconds=400.0, renewal_seconds=200.0)
            op2 = ShadowOperator(store, lease_key="org/repo", owner_id="op-2", ttl_seconds=400.0, renewal_seconds=200.0)
            with self.assertRaises(StoreValidationError):
                op.retire_pr("owner/repo", 1, outcome="merged")
            self.assertIsNone(store.get_lease("org/repo"))
            self.assertFalse(op.retire_pr("owner/repo", 999))  # Non-existent PR returns False.
            op.tick_observe((
                _snap(1, repo="Owner/Repo", gate_state="ready", observed_at=100.0, pending_lanes=(), action_needed="none"),
                _snap(2, repo="owner/repo", gate_state="waiting", observed_at=100.0, pending_lanes=("codex",), action_needed="wait_for_reviews"),
            ))
            # Another holder cannot retire while op holds the lease.
            self.assertFalse(op2.retire_pr("owner/repo", 1, outcome="completed"))
            # Retire merged PR #1 -> excluded from active_items and counts, counted in retired_count.
            now[0] = 110.0
            self.assertTrue(op.retire_pr("Owner/Repo", 1, outcome="completed"))
            now[0] = 115.0
            self.assertTrue(op.retire_pr("owner/repo", 1, outcome="completed"))  # Idempotent: preserves retired_at=110.0.
            view = build_operator_lifecycle_view(store, lease_key="org/repo")
            self.assertEqual((view["queue"]["total_active"], view["queue"]["retired_count"], view["queue"]["counts"]["ready"], view["queue"]["counts"]["waiting"]), (1, 1, 0, 1))
            self.assertEqual([i["work_key"] for i in view["queue"]["active_items"]], ["pr:owner/repo#2"])
            retired_item = store.get_work_item("pr:owner/repo#1")
            self.assertEqual((retired_item.state, retired_item.payload_metadata["retired"], retired_item.payload_metadata["retired_outcome"], retired_item.payload_metadata["retired_at"]), ("completed", True, "completed", 110.0))
            # Retire PR #2 at t=200; stale replays (including across clock rollback to t=180) must NOT reopen it; fresh t=210 reopens cleanly.
            now[0] = 200.0
            self.assertTrue(op.retire_pr("owner/repo", 2, outcome="cancelled"))
            self.assertEqual(store.get_work_item("pr:owner/repo#2").payload_metadata["retired_at"], 200.0)
            for tick_now, stale_obs in ((180.0, 150.0), (205.0, 150.0), (205.0, 200.0)):
                now[0] = tick_now
                res_stale = op.tick_observe((_snap(2, repo="owner/repo", gate_state="waiting", observed_at=stale_obs, pending_lanes=("codex",), action_needed="wait_for_reviews"),))
                self.assertEqual((res_stale.items_recorded, res_stale.items_unchanged), (0, 1))
                v_stale = build_operator_lifecycle_view(store, lease_key="org/repo")
                self.assertEqual((v_stale["queue"]["retired_count"], v_stale["queue"]["active_items"]), (2, []))
            now[0] = 210.0
            op.tick_observe((_snap(2, repo="owner/repo", gate_state="waiting", observed_at=210.0, pending_lanes=("codex",), action_needed="wait_for_reviews"),))
            reopened = store.get_work_item("pr:owner/repo#2")
            self.assertEqual((reopened.state, reopened.payload_metadata["retired"]), ("waiting", False))
            self.assertNotIn("retired_outcome", reopened.payload_metadata)
            self.assertNotIn("retired_at", reopened.payload_metadata)
            # Retired PR #1 (updated_at=110) is cleanly pruned once past the retention cutoff (210 - 50 = 160).
            pruned = prune_terminal_records(store, op.current_lease, older_than_seconds=50.0)
            self.assertEqual((pruned.deleted_work_items, pruned.deleted_action_intents), (1, 1))
            self.assertIsNone(store.get_work_item("pr:owner/repo#1"))
            self.assertIsNotNone(store.get_work_item("pr:owner/repo#2"))

    def test_reserves_metadata_headroom_for_retirement(self) -> None:
        with OperatorStore(self.db_path, clock=lambda: 100.0) as store:
            op = ShadowOperator(store, lease_key="org/repo", owner_id="op-1")
            base_lanes = tuple(f"lane-{i:03d}-" + "x" * 100 for i in range(142)) + ("f" * 100,)
            base_len = len(_serialize_metadata(_snap(3, pending_lanes=base_lanes, observed_at=100.0).to_metadata()).encode("utf-8"))
            near_limit = _snap(3, pending_lanes=base_lanes + ("y" * (MAX_METADATA_BYTES - base_len - 10),), observed_at=100.0)
            self.assertLessEqual(len(_serialize_metadata(near_limit.to_metadata()).encode("utf-8")), MAX_METADATA_BYTES)
            with self.assertRaises(StoreValidationError):
                op.tick_observe((near_limit,))
            self.assertIsNone(store.get_lease("org/repo"))
            self.assertIsNone(store.get_work_item(near_limit.work_key))
            valid_boundary = _snap(3, pending_lanes=base_lanes + ("y" * (MAX_METADATA_BYTES - base_len - 72),), observed_at=100.0)
            self.assertEqual(op.tick_observe((valid_boundary,)).items_recorded, 1)
            self.assertTrue(op.retire_pr(valid_boundary.repo, valid_boundary.pr_number, outcome="cancelled"))

    def test_rollback_retire_watermark_and_atomic_intent_rollback(self) -> None:
        now = [200.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            op = ShadowOperator(store, lease_key="org/repo", owner_id="op-1", ttl_seconds=400.0, renewal_seconds=200.0)
            snap_200 = _snap(1, repo="owner/repo", gate_state="ready", observed_at=200.0, pending_lanes=(), action_needed="none")
            op.tick_observe((snap_200,))
            # Roll clock back to t=180 and retire -> retired_at watermark preserves 200.0; replaying t=200 stays retired; t=201 reopens.
            now[0] = 180.0
            self.assertTrue(op.retire_pr("owner/repo", 1, outcome="completed"))
            self.assertEqual(store.get_work_item(snap_200.work_key).payload_metadata["retired_at"], 200.0)
            now[0] = 200.0
            replay = op.tick_observe((snap_200,))
            self.assertEqual((replay.items_recorded, replay.items_unchanged, store.get_work_item(snap_200.work_key).state), (0, 1, "completed"))
            now[0] = 201.0
            reopened = op.tick_observe((_snap(1, repo="owner/repo", gate_state="waiting", observed_at=201.0, pending_lanes=("codex",), action_needed="wait_for_reviews"),))
            self.assertEqual((reopened.items_recorded, store.get_work_item(snap_200.work_key).state), (1, "waiting"))

            # Atomicity: conflicting action_intents digest rolls back the work_items upsert completely.
            snap_new = _snap(2, repo="owner/repo", gate_state="needs_fix", observed_at=201.0, blocked_lanes=("codex",), action_needed="fix_findings")
            ikey = _observation_idempotency_key("org/repo", snap_new.work_key, snap_new.to_intent_payload())
            lease = op.current_lease
            assert lease is not None
            store.record_action_intent_fenced(
                lease.lease_key, lease.owner_id, lease.fencing_token,
                idempotency_key=ikey, work_key=snap_new.work_key, action_type="shadow_observe", request_payload={"conflict": True},
            )
            store.settle_action_intent_fenced(lease.lease_key, lease.owner_id, lease.fencing_token, idempotency_key=ikey, status="succeeded")
            with self.assertRaises(IdempotencyConflictError):
                op.tick_observe((snap_new,))
            self.assertIsNone(store.get_work_item(snap_new.work_key))

    def test_reconcile_verifies_persisted_observation_before_settling(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            op = ShadowOperator(store, lease_key="org/repo", owner_id="op-1", ttl_seconds=120.0, renewal_seconds=60.0)
            op.tick_observe(())
            lease = op.current_lease
            assert lease is not None
            # 1. Missing work item -> empty tick settles pending shadow_observe intent as 'failed'.
            s_missing = _snap(10, repo="owner/repo", gate_state="waiting", observed_at=100.0)
            ikey_miss = _observation_idempotency_key("org/repo", s_missing.work_key, s_missing.to_intent_payload())
            store.record_action_intent_fenced(
                lease.lease_key, lease.owner_id, lease.fencing_token,
                idempotency_key=ikey_miss, work_key=s_missing.work_key, action_type="shadow_observe", request_payload=s_missing.to_intent_payload(),
            )
            r1 = op.tick_observe(())
            settled_miss = store.get_action_intent(ikey_miss)
            self.assertEqual((r1.intents_reconciled, settled_miss.status, settled_miss.outcome_metadata["reason"]), (1, "failed", "observation_not_persisted"))

            # 2. Matching persisted work item -> empty tick settles pending shadow_observe intent as 'succeeded'.
            s_persisted = _snap(11, repo="owner/repo", gate_state="ready", observed_at=100.0, pending_lanes=(), action_needed="none")
            store.upsert_work_item_fenced(
                lease.lease_key, lease.owner_id, lease.fencing_token,
                work_key=s_persisted.work_key, state=s_persisted.gate_state, payload_metadata=s_persisted.to_metadata(),
            )
            ikey_ok = _observation_idempotency_key("org/repo", s_persisted.work_key, s_persisted.to_intent_payload())
            store.record_action_intent_fenced(
                lease.lease_key, lease.owner_id, lease.fencing_token,
                idempotency_key=ikey_ok, work_key=s_persisted.work_key, action_type="shadow_observe", request_payload=s_persisted.to_intent_payload(),
            )
            r2 = op.tick_observe(())
            self.assertEqual((r2.intents_reconciled, store.get_action_intent(ikey_ok).status), (1, "succeeded"))

            # 3. Missing work item + replay of matching snapshot -> persists work item and settles intent as 'succeeded'.
            s_replay = _snap(12, repo="owner/repo", gate_state="needs_fix", observed_at=100.0, blocked_lanes=("codex",), action_needed="fix_findings")
            ikey_rep = _observation_idempotency_key("org/repo", s_replay.work_key, s_replay.to_intent_payload())
            store.record_action_intent_fenced(
                lease.lease_key, lease.owner_id, lease.fencing_token,
                idempotency_key=ikey_rep, work_key=s_replay.work_key, action_type="shadow_observe", request_payload=s_replay.to_intent_payload(),
            )
            r3 = op.tick_observe((s_replay,))
            self.assertEqual((r3.items_recorded, r3.intents_reconciled, store.get_work_item(s_replay.work_key).state, store.get_action_intent(ikey_rep).status), (1, 1, "needs_fix", "succeeded"))

            # 4. Persisted work item matching uncertain intent + newer snapshot in same tick -> prior settles 'succeeded', new persists with its own 'succeeded' intent.
            s_prev = _snap(13, repo="owner/repo", head_sha=SHA40, gate_state="waiting", observed_at=100.0)
            store.upsert_work_item_fenced(
                lease.lease_key, lease.owner_id, lease.fencing_token,
                work_key=s_prev.work_key, state=s_prev.gate_state, payload_metadata=s_prev.to_metadata(),
            )
            ikey_prev = _observation_idempotency_key("org/repo", s_prev.work_key, s_prev.to_intent_payload())
            store.record_action_intent_fenced(
                lease.lease_key, lease.owner_id, lease.fencing_token,
                idempotency_key=ikey_prev, work_key=s_prev.work_key, action_type="shadow_observe", request_payload=s_prev.to_intent_payload(),
            )
            now[0] = 110.0
            s_next = _snap(13, repo="owner/repo", head_sha=SHA64, gate_state="ready", observed_at=110.0, pending_lanes=(), action_needed="none")
            r4 = op.tick_observe((s_next,))
            ikey_next = _observation_idempotency_key("org/repo", s_next.work_key, s_next.to_intent_payload())
            self.assertEqual(
                (r4.items_recorded, r4.intents_reconciled, r4.intents_recorded, store.get_action_intent(ikey_prev).status, store.get_action_intent(ikey_next).status, store.get_work_item(s_next.work_key).state),
                (1, 1, 1, "succeeded", "succeeded", "ready"),
            )

            # 5. Failed intent (from missing work item) -> subsequent matching tick persists work item + records ':r1' succeeded retry while keeping base 'failed' immutable; 3rd tick reuses ':r1'.
            s_retry = _snap(10, repo="owner/repo", gate_state="waiting", observed_at=110.0)
            r5 = op.tick_observe((s_retry,))
            self.assertEqual(
                (r5.items_recorded, r5.intents_recorded, store.get_action_intent(ikey_miss).status, store.get_action_intent(f"{ikey_miss}:r1").status, store.get_work_item(s_retry.work_key).state),
                (1, 1, "failed", "succeeded", "waiting"),
            )
            now[0] = 115.0
            r6 = op.tick_observe((_snap(10, repo="owner/repo", gate_state="waiting", observed_at=115.0),))
            self.assertEqual((r6.items_recorded, r6.intents_recorded, store.get_action_intent(f"{ikey_miss}:r2")), (1, 0, None))

    def test_retire_watermark_prevents_premature_prune_on_clock_rollback(self) -> None:
        now = [200.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            op = ShadowOperator(store, lease_key="org/repo", owner_id="op-1", ttl_seconds=400.0, renewal_seconds=200.0)
            snap = _snap(1, repo="owner/repo", gate_state="ready", observed_at=200.0, pending_lanes=(), action_needed="none")
            op.tick_observe((snap,))
            now[0] = 100.0  # Roll clock back before retiring -> updated_at and retired_at both preserve 200.0.
            self.assertTrue(op.retire_pr("owner/repo", 1, outcome="completed"))
            item = store.get_work_item(snap.work_key)
            self.assertEqual((item.payload_metadata["retired_at"], item.updated_at), (200.0, 200.0))
            now[0] = 180.0  # Cutoff 130 (>= 100, < 200) must NOT prematurely prune the retired PR.
            p_early = prune_terminal_records(store, op.current_lease, older_than_seconds=50.0)
            self.assertEqual((p_early.deleted_work_items, store.get_work_item(snap.work_key) is not None), (0, True))
            now[0] = 260.0  # Cutoff 210 (> 200) cleanly prunes once watermark passes cutoff.
            p_due = prune_terminal_records(store, op.current_lease, older_than_seconds=50.0)
            self.assertEqual((p_due.deleted_work_items, store.get_work_item(snap.work_key)), (1, None))


if __name__ == "__main__":
    unittest.main()
