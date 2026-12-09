"""Stdlib unittest coverage for OperatorStore durable storage, leases, and fencing."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import unittest

from code_mower.operator_store import (
    MAX_METADATA_BYTES,
    SCHEMA_VERSION,
    LeaseContentionError,
    OperatorStore,
    OperatorStoreError,
    StaleFencingTokenError,
    StoreSchemaError,
    StoreSecurityError,
    StoreValidationError,
)


class OperatorStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "state" / "operator.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pragmas_permissions_and_symlink_rejection(self) -> None:
        with OperatorStore(self.db_path) as store:
            self.assertEqual(store.schema_version(), SCHEMA_VERSION)
            self.assertTrue(store.verify_integrity())
            self.assertEqual(stat.S_IMODE(os.lstat(self.db_path.parent).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(self.db_path).st_mode), 0o600)
            conn = store._conn_or_raise()
            self.assertEqual(str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
            self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 2)
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        os.chmod(self.db_path, 0o644)
        with OperatorStore(self.db_path) as store:
            self.assertEqual(stat.S_IMODE(os.lstat(self.db_path).st_mode), 0o600)
        with self.assertRaises(OperatorStoreError):
            store.get_lease("repo/a")
        link_db = self.root / "state" / "link.db"
        dangling = self.root / "state" / "dangling.db"
        link_dir = self.root / "dir-link"
        wal_db = self.root / "state" / "wal-target.db"
        os.symlink(self.db_path, link_db)
        os.symlink(self.root / "state" / "missing.db", dangling)
        os.symlink(self.db_path.parent, link_dir)
        os.symlink(self.db_path, Path(f"{wal_db}-wal"))
        for bad_path in (link_db, dangling, link_dir / "operator.db", wal_db):
            with self.assertRaises(StoreSecurityError):
                OperatorStore(bad_path)

    def test_lease_acquire_contention_renew_and_monotonic_release(self) -> None:
        with OperatorStore(self.db_path) as store:
            l1 = store.acquire_lease("repo/a", "owner-a", ttl_seconds=30.0, now=100.0)
            self.assertEqual((l1.fencing_token, l1.acquired_at, l1.expires_at), (1, 100.0, 130.0))
            with self.assertRaises(LeaseContentionError):
                store.acquire_lease("repo/a", "owner-b", ttl_seconds=30.0, now=110.0)
            r1 = store.renew_lease("repo/a", "owner-a", 1, ttl_seconds=30.0, now=120.0)
            self.assertEqual((r1.fencing_token, r1.acquired_at, r1.expires_at), (1, 120.0, 150.0))
            with self.assertRaises(StaleFencingTokenError):
                store.renew_lease("repo/a", "owner-b", 1, ttl_seconds=30.0, now=125.0)
            with self.assertRaises(StaleFencingTokenError):
                store.renew_lease("repo/a", "owner-a", 1, ttl_seconds=30.0, now=150.0)
            # Same-owner re-acquire increments fencing token to fence prior instances.
            l2 = store.acquire_lease("repo/a", "owner-a", ttl_seconds=30.0, now=125.0)
            self.assertEqual(l2.fencing_token, 2)
            self.assertFalse(store.release_lease("repo/a", "owner-a", 1))
            self.assertFalse(store.release_lease("repo/a", "owner-b", 2))
            self.assertTrue(store.release_lease("repo/a", "owner-a", 2))
            self.assertFalse(store.release_lease("repo/a", "owner-a", 2))
            self.assertIsNone(store.get_lease("repo/a"))
            self.assertEqual(store.acquire_lease("repo/a", "owner-b", ttl_seconds=30.0, now=126.0).fencing_token, 3)

    def test_stale_process_takeover_cannot_mutate_store(self) -> None:
        with OperatorStore(self.db_path) as store:
            self.assertEqual(store.acquire_lease("repo/main", "owner-a", ttl_seconds=20.0, now=1000.0).fencing_token, 1)
            store.upsert_work_item_fenced("repo/main", "owner-a", 1, work_key="pr#1", state="claimed", payload_metadata={"repo": "example/repo", "pr": 1}, now=1005.0)
            self.assertEqual(store.acquire_lease("repo/main", "owner-b", ttl_seconds=20.0, now=1020.0).fencing_token, 2)
            store.upsert_work_item_fenced("repo/main", "owner-b", 2, work_key="pr#1", state="executing", payload_metadata={"repo": "example/repo", "pr": 1, "attempt": 2}, now=1021.0)
            intent_b, created = store.record_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="act-b", work_key="pr#1", action_type="comment", now=1022.0)
            self.assertTrue(created)
            with self.assertRaises(StaleFencingTokenError):
                store.renew_lease("repo/main", "owner-a", 1, ttl_seconds=20.0, now=1023.0)
            with self.assertRaises(StaleFencingTokenError):
                store.upsert_work_item_fenced("repo/main", "owner-a", 1, work_key="pr#1", state="failed", payload_metadata={"pr": 1}, now=1023.0)
            with self.assertRaises(StaleFencingTokenError):
                store.record_action_intent_fenced("repo/main", "owner-a", 1, idempotency_key="act-a", work_key="pr#1", action_type="comment", now=1023.0)
            with self.assertRaises(StaleFencingTokenError):
                store.settle_action_intent_fenced("repo/main", "owner-a", 1, idempotency_key=intent_b.idempotency_key, status="failed", now=1023.0)
            self.assertFalse(store.release_lease("repo/main", "owner-a", 1))
            self.assertEqual(store.get_lease("repo/main").owner_id, "owner-b")
            self.assertEqual((store.get_work_item("pr#1").state, store.get_work_item("pr#1").fencing_token), ("executing", 2))
            self.assertIsNone(store.get_action_intent("act-a"))
            self.assertEqual(store.get_action_intent("act-b").status, "pending")

    def test_crash_restart_idempotency_and_reconciliation_settlement(self) -> None:
        with OperatorStore(self.db_path) as store:
            lease = store.acquire_lease("repo/main", "owner-a", ttl_seconds=60.0, now=500.0)
            intent, created = store.record_action_intent_fenced("repo/main", "owner-a", lease.fencing_token, idempotency_key="idem-1", work_key="work-1", action_type="dispatch", now=501.0)
            self.assertTrue(created)
            self.assertEqual((intent.status, intent.fencing_token), ("pending", 1))
        with OperatorStore(self.db_path) as store:
            self.assertEqual([i.idempotency_key for i in store.list_uncertain_intents()], ["idem-1"])
            self.assertEqual(len(store.list_uncertain_intents(work_key="work-1")), 1)
            self.assertEqual(len(store.list_uncertain_intents(work_key="work-other")), 0)
            self.assertEqual(store.acquire_lease("repo/main", "owner-b", ttl_seconds=60.0, now=561.0).fencing_token, 2)
            dup, created2 = store.record_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", work_key="work-1", action_type="dispatch", now=562.0)
            self.assertFalse(created2)
            self.assertEqual((dup.idempotency_key, dup.fencing_token), ("idem-1", 1))
            with self.assertRaises(StoreValidationError):
                store.record_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", work_key="work-2", action_type="dispatch", now=562.0)
            rec = store.settle_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", status="reconciling", now=563.0)
            self.assertEqual((rec.status, rec.fencing_token, rec.settled_fencing_token), ("reconciling", 1, 2))
            done = store.settle_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", status="succeeded", outcome_metadata={"remote_id": "run-7"}, now=564.0)
            self.assertEqual((done.status, done.fencing_token, done.settled_fencing_token, done.outcome_metadata), ("succeeded", 1, 2, {"remote_id": "run-7"}))
            self.assertEqual(store.list_uncertain_intents(), ())
            with self.assertRaises(StoreValidationError):
                store.settle_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", status="failed", now=565.0)

    def test_metadata_privacy_bounds_and_schema_backup_rollback(self) -> None:
        with OperatorStore(self.db_path) as store:
            lease = store.acquire_lease("repo/main", "owner-a", ttl_seconds=60.0, now=10.0)
            for bad in ({"diff": "@@ -1 +1 @@"}, {"nested": {"prompt": "raw"}}, {"note": "ghp_" + "A" * 30}, {"blob": "x" * (MAX_METADATA_BYTES + 1)}):
                with self.assertRaises(StoreValidationError):
                    store.upsert_work_item_fenced("repo/main", "owner-a", lease.fencing_token, work_key="w1", state="admitted", payload_metadata=bad, now=11.0)
            store.upsert_work_item_fenced("repo/main", "owner-a", lease.fencing_token, work_key="w1", state="admitted", payload_metadata={"head_sha": "a" * 40, "attempt": 1}, now=12.0)
            snap = store.backup_snapshot(self.root / "backups" / "snap-v1.db")
            self.assertEqual(stat.S_IMODE(os.lstat(snap).st_mode), 0o600)
            store.upsert_work_item_fenced("repo/main", "owner-a", lease.fencing_token, work_key="w1", state="failed", payload_metadata={"attempt": 2}, now=13.0)
        raw = sqlite3.connect(str(self.db_path))
        raw.execute("UPDATE schema_meta SET schema_version = ?", (SCHEMA_VERSION + 1,))
        raw.commit()
        raw.close()
        with self.assertRaises(StoreSchemaError):
            OperatorStore(self.db_path)
        corrupt = self.root / "state" / "corrupt.db"
        corrupt.write_bytes(b"not a sqlite file")
        with self.assertRaises(StoreSchemaError):
            OperatorStore(corrupt)
        restored = self.root / "restored" / "operator.db"
        restored.parent.mkdir(mode=0o700)
        shutil.copyfile(snap, restored)
        with OperatorStore(restored) as store:
            self.assertTrue(store.verify_integrity())
            self.assertEqual(store.get_work_item("w1").state, "admitted")
            self.assertEqual(store.get_lease("repo/main").fencing_token, 1)


if __name__ == "__main__":
    unittest.main()
