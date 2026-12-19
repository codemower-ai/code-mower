"""Unit tests for durable SQLite audit job queue and repo policy store."""
from __future__ import annotations

import json, os, sqlite3, stat, sys, tempfile, threading, time, unittest  # noqa: E401
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from code_mower.github_app.audit_dispatch import AuditDispatchKey
from code_mower.github_app.state_store import GateStateStore, GateStateStoreError, GateStateStoreSecurityError, GateStateStoreValidationError

SHA_A, SHA_B, SHA_C, SHA_D, DIGEST_1, REPO = "a" * 40, "b" * 40, "c" * 40, "d" * 40, "1" * 64, "Acme/Widget"


class GateStateStoreTests(unittest.TestCase):
    def test_enqueue_idempotency_supersession_out_of_order_and_revert(self) -> None:
        with GateStateStore(":memory:") as store:
            k_a, k_b, k_c, k_old = (AuditDispatchKey(REPO, 42, s, "codex") for s in (SHA_A, SHA_B, SHA_C, SHA_D))
            ok, job_a = store.enqueue_job(k_a, now=100.0)
            self.assertTrue(ok)
            self.assertEqual(job_a["status"], "queued")
            self.assertNotIn("lease_token", job_a)
            self.assertTrue(store.has_dispatched(k_a))
            self.assertFalse(store.enqueue_job(k_a, now=101.0)[0])
            self.assertFalse(store.enqueue_job(k_a, force_retry=True, now=102.0)[0])
            # Out-of-order unseen SHA older than duplicate active enqueue (101.5 < 102) must NOT supersede SHA_A.
            self.assertEqual(store.enqueue_job(k_old, now=101.5)[0], False)
            self.assertTrue(store.has_dispatched(k_a))
            # SHA_B supersedes queued SHA_A; SHA_C supersedes leased SHA_B.
            self.assertTrue(store.enqueue_job(k_b, now=105.0)[0])
            self.assertFalse(store.has_dispatched(k_a))
            claimed_b = store.claim_job("w1", ["codex-cli"], lease_ttl_seconds=60.0, now=110.0)
            assert claimed_b is not None and claimed_b["head_sha"] == SHA_B and claimed_b["attempts"] == 1
            self.assertTrue(store.enqueue_job(k_c, now=115.0)[0])
            self.assertFalse(store.has_dispatched(k_b))
            # Out-of-order unseen SHA (now=108 < 115) & stale replay of SHA_A (now=100 <= 115) do NOT cancel SHA_C.
            ok_ooo, row_ooo = store.enqueue_job(k_old, now=108.0)
            self.assertEqual((ok_ooo, row_ooo["status"]), (False, "superseded"))
            ok_stale, row_a = store.enqueue_job(k_a, now=100.0)
            self.assertEqual((ok_stale, row_a["status"]), (False, "superseded"))
            self.assertTrue(store.has_dispatched(k_c))
            # Heartbeat & complete on superseded leased SHA_B.
            self.assertEqual(store.heartbeat_job(claimed_b["lease_token"], "w1", now=120.0), {"ok": True, "cancelled": True, "reason": "superseded"})
            self.assertEqual(store.heartbeat_job(claimed_b["lease_token"], "w2", now=120.0), {"ok": False, "cancelled": True, "reason": "lease_invalid_or_expired"})
            self.assertEqual(store.complete_job(claimed_b["lease_token"], "w1", verdict="pass", digest=DIGEST_1, summary="Clean", now=121.0), {"ok": False, "status": "superseded", "reason": "superseded"})
            # Returning PR head to earlier superseded SHA_A at a newer timestamp (125 > 115) re-queues cleanly.
            ok_rev, rev_a = store.enqueue_job(k_a, now=125.0)
            self.assertEqual((ok_rev, rev_a["status"]), (True, "queued"))
            self.assertFalse(store.has_dispatched(k_c))
            claimed_a = store.claim_job("w2", ["codex"], now=126.0)
            assert claimed_a is not None and claimed_a["head_sha"] == SHA_A
            # Complete SHA_A, push SHA_B, then revert to completed SHA_A -> supersedes SHA_B without re-queuing SHA_A.
            store.complete_job(claimed_a["lease_token"], "w2", verdict="pass", digest=DIGEST_1, summary="Clean", now=127.0)
            self.assertTrue(store.enqueue_job(k_b, now=130.0)[0])
            self.assertFalse(store.enqueue_job(k_a, now=135.0)[0])
            self.assertFalse(store.has_dispatched(k_b))

    def test_fifo_claim_lease_expiry_reclamation_and_heartbeat_controls(self) -> None:
        with GateStateStore(":memory:", lease_ttl_seconds=30.0) as store:
            k1 = AuditDispatchKey(REPO, 1, SHA_A, "claude-audit")
            k2 = AuditDispatchKey(REPO, 2, SHA_A, "claude")
            store.enqueue_job(k1, now=10.0)
            store.enqueue_job(k2, now=20.0)
            first = store.claim_job("w1", ["claude-cli"], now=25.0)
            assert first is not None and first["pr_number"] == 1 and first["lane"] == "claude"
            # Active heartbeat extends lease; wrong worker rejected.
            self.assertEqual(store.heartbeat_job(first["lease_token"], "w-other", now=30.0)["ok"], False)
            hb = store.heartbeat_job(first["lease_token"], "w1", lease_ttl_seconds=40.0, now=35.0)
            self.assertEqual(hb, {"ok": True, "cancelled": False, "reason": "active", "lease_expires_at": 75.0})
            # Claim second job; at t=75 first job's lease expires and is reclaimed preserving attempts.
            second = store.claim_job("w2", ["claude"], now=40.0)
            assert second is not None and second["pr_number"] == 2
            self.assertEqual(store.heartbeat_job(first["lease_token"], "w1", now=75.0)["ok"], False)
            self.assertEqual(store.complete_job(first["lease_token"], "w1", verdict="pass", digest=DIGEST_1, summary="Clean", now=75.0)["ok"], False)
            reclaimed = store.claim_job("w3", ["claude"], now=75.0)
            assert reclaimed is not None and (reclaimed["pr_number"], reclaimed["attempts"], reclaimed["worker_id"]) == (1, 2, "w3")
            self.assertNotEqual(reclaimed["lease_token"], first["lease_token"])
            # Second expiry exhausts PR #1's retry budget -> PR #1 fails terminally and unblocks PR #2.
            next_job = store.claim_job("w4", ["claude"], now=200.0)
            assert next_job is not None and next_job["pr_number"] == 2
            self.assertEqual(store.queue_summary(now=200.0)["counts"]["failed"], 1)

    def test_complete_verdict_and_infra_retry_then_terminal_failure(self) -> None:
        with GateStateStore(":memory:", max_infra_retries=1) as store:
            k = AuditDispatchKey(REPO, 7, SHA_A, "codex")
            store.enqueue_job(k, now=100.0)
            j1 = store.claim_job("w1", ["codex"], now=105.0)
            assert j1 is not None
            for bad in (
                dict(verdict="invalid", digest=DIGEST_1, summary="Clean"),
                dict(verdict="pass"),
                dict(verdict="pass", digest=DIGEST_1, summary="ghp_" + "A" * 36),
                dict(infra_error=True, error_code="ghp_" + "a" * 36),
                dict(infra_error=True, error_code="bad error code"),
            ):
                with self.assertRaises(GateStateStoreValidationError):
                    store.complete_job(j1["lease_token"], "w1", now=106.0, **bad)
            # First infra_error re-queues job cleanly.
            r1 = store.complete_job(j1["lease_token"], "w1", infra_error=True, error_code="cli_timeout", now=110.0)
            self.assertEqual((r1["ok"], r1["status"], r1["infra_retries"]), (True, "requeued", 1))
            j2 = store.claim_job("w2", ["codex"], now=115.0)
            assert j2 is not None and j2["attempts"] == 2 and j2["infra_retries"] == 1
            # Second infra_error exceeds max_infra_retries -> terminal failed.
            r2 = store.complete_job(j2["lease_token"], "w2", infra_error=True, error_code="cli_timeout", now=120.0)
            self.assertEqual((r2["ok"], r2["status"], r2["error_code"]), (True, "failed", "cli_timeout"))
            self.assertIsNone(store.claim_job("w2", ["codex"], now=125.0))
            self.assertFalse(store.has_dispatched(k))
            # Stale force_retry (head_ts=100 <= 119 < updated_at=120) is rejected by updated_at guard; routine enqueue stays idempotent.
            self.assertFalse(store.enqueue_job(k, force_retry=True, now=119.0)[0])
            self.assertFalse(store.enqueue_job(k, now=126.0)[0])
            # Reverting to a failed head supersedes an obsolete newer head without re-queuing the failed head.
            k_newer = AuditDispatchKey(REPO, 7, SHA_B, "codex")
            self.assertTrue(store.enqueue_job(k_newer, now=127.0)[0])
            self.assertFalse(store.enqueue_job(k, now=128.0)[0])
            self.assertFalse(store.has_dispatched(k_newer))
            self.assertTrue(store.enqueue_job(k, force_retry=True, now=129.0)[0])
            j3 = store.claim_job("w2", ["codex"], now=130.0)
            assert j3 is not None
            done = store.complete_job(j3["lease_token"], "w2", verdict="PASS", digest=DIGEST_1, summary="Clean audit", findings_count=0, now=135.0)
            self.assertEqual((done["ok"], done["status"], done["job"]["verdict"]), (True, "completed", "pass"))
            self.assertTrue(store.has_dispatched(k))
            self.assertFalse(store.enqueue_job(k, now=136.0)[0])

    def test_wait_for_job_wakes_on_background_enqueue_and_lease_expiry(self) -> None:
        with GateStateStore(":memory:") as store:
            result: dict[str, object] = {}
            t = threading.Thread(target=lambda: result.__setitem__("job", store.wait_for_job("w-bg", ["codex"], timeout_seconds=5.0)))
            t.start()
            time.sleep(0.05)
            store.enqueue_job(AuditDispatchKey(REPO, 9, SHA_A, "codex"))
            t.join(timeout=2.0)
            assert not t.is_alive() and isinstance(result.get("job"), dict) and result["job"]["pr_number"] == 9
            store.enqueue_job(AuditDispatchKey(REPO, 10, SHA_A, "claude"))
            assert store.claim_job("w1", ["claude"], lease_ttl_seconds=0.06) is not None
            reclaimed = store.wait_for_job("w2", ["claude"], timeout_seconds=1.5)
            assert reclaimed is not None and reclaimed["pr_number"] == 10 and reclaimed["attempts"] == 2
            with tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "shared.db"
                with GateStateStore(db) as s1, GateStateStore(db) as s2:
                    found: dict[str, object] = {}
                    t2 = threading.Thread(target=lambda: found.__setitem__("job", s1.wait_for_job("w-x", ["codex"], timeout_seconds=10.0)))
                    t2.start()
                    time.sleep(0.1)
                    self.assertTrue(t2.is_alive())
                    s2.enqueue_job(AuditDispatchKey(REPO, 11, SHA_A, "codex"))
                    t2.join(timeout=1.5)
                    assert not t2.is_alive() and isinstance(found.get("job"), dict) and found["job"]["pr_number"] == 11

    def test_worker_heartbeats_staleness_and_metadata_only_queue_summary(self) -> None:
        with GateStateStore(":memory:") as store:
            store.record_worker_heartbeat("w-a", version="2.2.0", lanes=["codex", "claude-audit"], host="mac-1", active_jobs=1, now=100.0)
            store.record_worker_heartbeat("w-b", version="2.2.0", lanes=["codex"], host="mac-2", active_jobs=0, now=250.0)
            workers = store.list_workers(stale_after_seconds=120.0, now=260.0)
            self.assertEqual([(w["worker_id"], w["status"], w["stale"]) for w in workers], [("w-a", "stale", True), ("w-b", "online", False)])
            self.assertEqual(workers[0]["lanes"], ["codex", "claude"])
            store.enqueue_job(AuditDispatchKey("PrivateOrg/SecretRepo", 3, SHA_A, "codex"), now=200.0)
            store.enqueue_job(AuditDispatchKey("PrivateOrg/SecretRepo", 4, SHA_A, "claude"), now=220.0)
            store.claim_job("w-b", ["claude"], lease_ttl_seconds=10.0, now=225.0)
            summary = store.queue_summary(now=260.0)
            self.assertEqual(summary["counts"], {"queued": 1, "leased": 1, "completed": 0, "superseded": 0, "failed": 0})
            self.assertEqual((summary["expired_leases"], summary["oldest_queued_age_seconds"]), (1, 60.0))
            blob = json.dumps(summary)
            self.assertNotIn("privateorg", blob.lower())
            self.assertNotIn("secretrepo", blob.lower())
            self.assertNotIn(SHA_A, blob)

    def test_file_backed_policy_persistence_permissions_and_symlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "nested" / "gate_state.db"
            projection = {"p2_round_limit": 6, "p2_limit_require_owner": False, "protected_paths": [".github/workflows/"], "owner_logins": ["octocat"]}
            with GateStateStore(db_path) as store:
                with self.assertRaises(GateStateStoreValidationError):
                    store.upsert_repo_policy(REPO, {"unknown_key": True})
                saved = store.upsert_repo_policy(REPO, projection, updated_by="sync-bot", now=500.0)
                self.assertEqual(saved["repo"], "acme/widget")
                self.assertEqual(stat.S_IMODE(os.lstat(db_path).st_mode), 0o600)
                mode = store._conn_or_raise().execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal")
            # Reopen and verify persistence & delete.
            with GateStateStore(db_path) as reopened:
                loaded = reopened.get_repo_policy("acme/widget")
                assert loaded is not None and loaded["policy"] == projection
                self.assertEqual(list(reopened.list_repo_policies()), ["acme/widget"])
                self.assertTrue(reopened.delete_repo_policy("Acme/Widget"))
                self.assertFalse(reopened.delete_repo_policy("acme/widget"))
                self.assertIsNone(reopened.get_repo_policy("acme/widget"))
            with self.assertRaises(GateStateStoreError):
                reopened.queue_summary()
            # Reject symlinked DB file, symlinked parent directory, and unsupported schema_version.
            (sym_db := Path(tmp) / "link.db").symlink_to(db_path)
            with self.assertRaises(GateStateStoreSecurityError):
                GateStateStore(sym_db)
            (sym_dir := Path(tmp) / "link_dir").symlink_to(Path(tmp) / "nested")
            with self.assertRaises(GateStateStoreSecurityError):
                GateStateStore(sym_dir / "other.db")
            with sqlite3.connect(db_path) as raw_conn:
                raw_conn.execute("PRAGMA user_version = 99")
            with self.assertRaises(GateStateStoreError):
                GateStateStore(db_path)


if __name__ == "__main__":
    unittest.main()
