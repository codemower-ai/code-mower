"""Stdlib unittest coverage for OperatorStore durable storage, leases, and fencing."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import threading
from types import MappingProxyType
import unittest
from unittest import mock

from code_mower.operator_store import (
    MAX_METADATA_BYTES,
    SCHEMA_VERSION,
    IdempotencyConflictError,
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
        link_db, dangling = self.root / "state" / "link.db", self.root / "state" / "dangling.db"
        link_dir, wal_db = self.root / "dir-link", self.root / "state" / "wal-target.db"
        os.symlink(self.db_path, link_db)
        os.symlink(self.root / "state" / "missing.db", dangling)
        os.symlink(self.db_path.parent, link_dir)
        os.symlink(self.db_path, Path(f"{wal_db}-wal"))
        for bad_path in (link_db, dangling, link_dir / "operator.db", wal_db):
            with self.assertRaises(StoreSecurityError):
                OperatorStore(bad_path)
        # Nested symlink ancestor (base/link_a/real_b/operator.db) rejected by open and backup_snapshot.
        real_a = self.root / "real_a"
        real_b = real_a / "real_b"
        real_a.mkdir(mode=0o700)
        real_b.mkdir(mode=0o700)
        link_a = self.root / "link_a"
        os.symlink(real_a, link_a)
        nested_via_link = link_a / "real_b" / "operator.db"
        with self.assertRaises(StoreSecurityError):
            OperatorStore(nested_via_link)
        with self.assertRaises(StoreSecurityError):
            OperatorStore(nested_via_link, trusted_root=self.root)
        with OperatorStore(real_b / "ok.db", trusted_root=self.root) as rooted:
            self.assertTrue(rooted.verify_integrity())
            with self.assertRaises(StoreSecurityError):
                rooted.backup_snapshot(link_a / "real_b" / "snap.db")
            with self.assertRaises(StoreSecurityError):
                rooted.backup_snapshot(link_a / "real_b" / "snap.db", trusted_root=self.root)
        with self.assertRaises(StoreSecurityError):
            OperatorStore(self.db_path, trusted_root=real_a)

    def test_lease_acquire_contention_renew_and_monotonic_release(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            l1 = store.acquire_lease("repo/a", "owner-a", ttl_seconds=30.0)
            self.assertEqual((l1.fencing_token, l1.acquired_at, l1.renew_by, l1.expires_at), (1, 100.0, 115.0, 130.0))
            with self.assertRaises(TypeError):
                store.acquire_lease("repo/a", "owner-a", ttl_seconds=30.0, now=100.0)  # type: ignore[call-arg]
            now[0] = 110.0
            with self.assertRaises(LeaseContentionError):
                store.acquire_lease("repo/a", "owner-b", ttl_seconds=30.0)
            now[0] = 120.0
            r1 = store.renew_lease("repo/a", "owner-a", 1, ttl_seconds=30.0)
            self.assertEqual((r1.fencing_token, r1.acquired_at, r1.renew_by, r1.expires_at), (1, 120.0, 135.0, 150.0))
            now[0] = 125.0
            with self.assertRaises(StaleFencingTokenError):
                store.renew_lease("repo/a", "owner-b", 1, ttl_seconds=30.0)
            now[0] = 150.0
            with self.assertRaises(StaleFencingTokenError):
                store.renew_lease("repo/a", "owner-a", 1, ttl_seconds=30.0)
            # Same-owner re-acquire increments fencing token to fence prior instances.
            now[0] = 125.0
            l2 = store.acquire_lease("repo/a", "owner-a", ttl_seconds=30.0)
            self.assertEqual(l2.fencing_token, 2)
            self.assertFalse(store.release_lease("repo/a", "owner-a", 1))
            self.assertFalse(store.release_lease("repo/a", "owner-b", 2))
            self.assertTrue(store.release_lease("repo/a", "owner-a", 2))
            self.assertFalse(store.release_lease("repo/a", "owner-a", 2))
            self.assertIsNone(store.get_lease("repo/a"))
            now[0] = 126.0
            self.assertEqual(store.acquire_lease("repo/a", "owner-b", ttl_seconds=30.0).fencing_token, 3)
            # Overflow (inf) and underflow (expires_at == now) TTLs fail closed on acquire and renew.
            now[0] = 1e10
            with self.assertRaises(StoreValidationError):
                store.acquire_lease("repo/ttl", "owner-a", ttl_seconds=1e-30)
            now[0] = 1e308
            with self.assertRaises(StoreValidationError):
                store.acquire_lease("repo/ttl", "owner-a", ttl_seconds=1e308)
            now[0] = 1e10
            tok = store.acquire_lease("repo/ttl", "owner-a", ttl_seconds=60.0).fencing_token
            with self.assertRaises(StoreValidationError):
                store.renew_lease("repo/ttl", "owner-a", tok, ttl_seconds=1e-30)
            now[0] = 1e308
            tok2 = store.acquire_lease("repo/ttl-hi", "owner-a", ttl_seconds=1e300).fencing_token
            with self.assertRaises(StoreValidationError):
                store.renew_lease("repo/ttl-hi", "owner-a", tok2, ttl_seconds=1e308)

    def test_stale_process_takeover_cannot_mutate_store(self) -> None:
        now = [1000.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            self.assertEqual(store.acquire_lease("repo/main", "owner-a", ttl_seconds=20.0).fencing_token, 1)
            now[0] = 1005.0
            store.upsert_work_item_fenced("repo/main", "owner-a", 1, work_key="pr#1", state="claimed", payload_metadata={"repo": "example/repo", "pr": 1})
            now[0] = 1020.0
            self.assertEqual(store.acquire_lease("repo/main", "owner-b", ttl_seconds=20.0).fencing_token, 2)
            now[0] = 1021.0
            store.upsert_work_item_fenced("repo/main", "owner-b", 2, work_key="pr#1", state="executing", payload_metadata={"repo": "example/repo", "pr": 1, "attempt": 2})
            now[0] = 1022.0
            intent_b, created = store.record_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="act-b", work_key="pr#1", action_type="comment")
            self.assertTrue(created)
            now[0] = 1023.0
            with self.assertRaises(StaleFencingTokenError):
                store.renew_lease("repo/main", "owner-a", 1, ttl_seconds=20.0)
            with self.assertRaises(StaleFencingTokenError):
                store.upsert_work_item_fenced("repo/main", "owner-a", 1, work_key="pr#1", state="failed", payload_metadata={"pr": 1})
            with self.assertRaises(StaleFencingTokenError):
                store.record_action_intent_fenced("repo/main", "owner-a", 1, idempotency_key="act-a", work_key="pr#1", action_type="comment")
            with self.assertRaises(StaleFencingTokenError):
                store.settle_action_intent_fenced("repo/main", "owner-a", 1, idempotency_key=intent_b.idempotency_key, status="failed")
            self.assertFalse(store.release_lease("repo/main", "owner-a", 1))
            self.assertEqual(store.get_lease("repo/main").owner_id, "owner-b")
            self.assertEqual((store.get_work_item("pr#1").state, store.get_work_item("pr#1").fencing_token), ("executing", 2))
            self.assertIsNone(store.get_action_intent("act-a"))
            self.assertEqual(store.get_action_intent("act-b").status, "pending")

    def test_crash_restart_idempotency_request_digest_and_settlement(self) -> None:
        now = [500.0]
        payload_v1 = {"head_sha": "a" * 40, "kind": "audit"}
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            lease = store.acquire_lease("repo/main", "owner-a", ttl_seconds=60.0)
            now[0] = 501.0
            intent, created = store.record_action_intent_fenced("repo/main", "owner-a", lease.fencing_token, idempotency_key="idem-1", work_key="work-1", action_type="dispatch", request_payload=payload_v1)
            self.assertTrue(created)
            self.assertEqual((intent.status, intent.fencing_token, len(intent.request_digest)), ("pending", 1, 64))
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            self.assertEqual([i.idempotency_key for i in store.list_uncertain_intents()], ["idem-1"])
            self.assertEqual(len(store.list_uncertain_intents(work_key="work-1")), 1)
            self.assertEqual(len(store.list_uncertain_intents(work_key="work-other")), 0)
            now[0] = 561.0
            self.assertEqual(store.acquire_lease("repo/main", "owner-b", ttl_seconds=60.0).fencing_token, 2)
            now[0] = 562.0
            dup, created2 = store.record_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", work_key="work-1", action_type="dispatch", request_payload=payload_v1)
            self.assertFalse(created2)
            self.assertEqual((dup.idempotency_key, dup.fencing_token, dup.request_digest), ("idem-1", 1, intent.request_digest))
            # Same idempotency_key with different request_payload or work_key raises IdempotencyConflictError (StoreValidationError/ValueError).
            with self.assertRaises(IdempotencyConflictError):
                store.record_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", work_key="work-1", action_type="dispatch", request_payload={"head_sha": "b" * 40, "kind": "audit"})
            with self.assertRaises(IdempotencyConflictError):
                store.record_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", work_key="work-1", action_type="dispatch", request_digest="0" * 64)
            with self.assertRaises(IdempotencyConflictError):
                store.record_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", work_key="work-2", action_type="dispatch", request_payload=payload_v1)
            now[0] = 563.0
            rec = store.settle_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", status="reconciling")
            self.assertEqual((rec.status, rec.fencing_token, rec.settled_fencing_token), ("reconciling", 1, 2))
            now[0] = 564.0
            done = store.settle_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", status="succeeded", outcome_metadata={"remote_id": "run-7"})
            self.assertEqual((done.status, done.fencing_token, done.settled_fencing_token, done.outcome_metadata), ("succeeded", 1, 2, {"remote_id": "run-7"}))
            self.assertEqual(store.list_uncertain_intents(), ())
            now[0] = 565.0
            with self.assertRaises(StoreValidationError):
                store.settle_action_intent_fenced("repo/main", "owner-b", 2, idempotency_key="idem-1", status="failed")

    def test_metadata_privacy_bounds_and_schema_backup_rollback(self) -> None:
        now = [10.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            lease = store.acquire_lease("repo/main", "owner-a", ttl_seconds=60.0)
            now[0] = 11.0
            secret_key, secret_val = "ghp_" + "A" * 30, "Bearer " + "x" * 24
            for bad in (
                {"diff": "@@ -1 +1 @@"},
                {"nested": {"prompt": "raw"}},
                {"note": secret_val},
                {secret_key: "ok"},
                {"nested": [{secret_val: 1}]},
                {"blob": "x" * (MAX_METADATA_BYTES + 1)},
            ):
                with self.assertRaises(ValueError) as ctx:
                    store.upsert_work_item_fenced("repo/main", "owner-a", lease.fencing_token, work_key="w1", state="admitted", payload_metadata=bad)
                self.assertNotIn(secret_key, str(ctx.exception))
                self.assertNotIn(secret_val, str(ctx.exception))
            nested_ro = MappingProxyType({"head_sha": "a" * 40, "nested": MappingProxyType({"tags": ("a", "b")})})
            rec = store.upsert_work_item_fenced("repo/main", "owner-a", lease.fencing_token, work_key="w-ro", state="admitted", payload_metadata=nested_ro)
            self.assertEqual(rec.payload_metadata, {"head_sha": "a" * 40, "nested": {"tags": ["a", "b"]}})
            for active_dest in (self.db_path, *(Path(f"{self.db_path}{s}") for s in ("-wal", "-shm", "-journal"))):
                with self.assertRaises(StoreValidationError):
                    store.backup_snapshot(active_dest)
            link_dest = self.root / "backups" / "link.db"
            link_dest.parent.mkdir(mode=0o700, exist_ok=True)
            os.symlink(self.root / "backups" / "target.db", link_dest)
            with self.assertRaises(StoreSecurityError):
                store.backup_snapshot(link_dest)
            now[0] = 12.0
            store.upsert_work_item_fenced("repo/main", "owner-a", lease.fencing_token, work_key="w1", state="admitted", payload_metadata={"head_sha": "a" * 40, "attempt": 1})
            snap = store.backup_snapshot(self.root / "backups" / "snap-v1.db")
            self.assertEqual(stat.S_IMODE(os.lstat(snap).st_mode), 0o600)
            now[0] = 13.0
            store.upsert_work_item_fenced("repo/main", "owner-a", lease.fencing_token, work_key="w1", state="failed", payload_metadata={"attempt": 2})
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
        # Corruption confined to non-header work_items pages fails closed on open via PRAGMA integrity_check.
        paged = self.root / "state" / "paged-corrupt.db"
        with OperatorStore(paged, clock=lambda: 10.0) as ps:
            ps.acquire_lease("repo/p", "owner-a", ttl_seconds=60.0)
            for idx in range(12):
                ps.upsert_work_item_fenced("repo/p", "owner-a", 1, work_key=f"w-{idx}", state="admitted", payload_metadata={"pad": "z" * 4000})
            ps._conn_or_raise().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        raw_bytes = bytearray(paged.read_bytes())
        self.assertGreater(len(raw_bytes), 16384)
        raw_bytes[-4096:] = b"\xff" * 4096
        paged.write_bytes(raw_bytes)
        with self.assertRaises(StoreSchemaError):
            OperatorStore(paged)
        restored = self.root / "restored" / "operator.db"
        restored.parent.mkdir(mode=0o700)
        shutil.copyfile(snap, restored)
        with OperatorStore(restored) as store:
            self.assertTrue(store.verify_integrity())
            self.assertEqual(store.get_work_item("w1").state, "admitted")
            self.assertEqual(store.get_lease("repo/main").fencing_token, 1)

    def test_cross_scope_lease_isolation(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            store.acquire_lease("repo/a", "owner-a", ttl_seconds=60.0)
            store.acquire_lease("repo/b", "owner-b", ttl_seconds=60.0)
            now[0] = 101.0
            item_a = store.upsert_work_item_fenced("repo/a", "owner-a", 1, work_key="w-shared", state="claimed", payload_metadata={"n": 1})
            now[0] = 102.0
            intent_a, _ = store.record_action_intent_fenced("repo/a", "owner-a", 1, idempotency_key="idem-a", work_key="w-shared", action_type="comment")
            self.assertEqual((item_a.lease_key, intent_a.lease_key), ("repo/a", "repo/a"))
            now[0] = 103.0
            with self.assertRaises(StaleFencingTokenError):
                store.upsert_work_item_fenced("repo/b", "owner-b", 1, work_key="w-shared", state="failed", payload_metadata={"n": 2})
            with self.assertRaises(StaleFencingTokenError):
                store.record_action_intent_fenced("repo/b", "owner-b", 1, idempotency_key="idem-a", work_key="w-shared", action_type="comment")
            with self.assertRaises(StaleFencingTokenError):
                store.record_action_intent_fenced("repo/b", "owner-b", 1, idempotency_key="idem-b", work_key="w-shared", action_type="comment")
            with self.assertRaises(StaleFencingTokenError):
                store.settle_action_intent_fenced("repo/b", "owner-b", 1, idempotency_key="idem-a", status="reconciling")
            self.assertEqual(store.get_work_item("w-shared").state, "claimed")
            self.assertEqual(store.get_action_intent("idem-a").status, "pending")
            self.assertEqual(len(store.list_uncertain_intents(lease_key="repo/a")), 1)
            self.assertEqual(store.list_uncertain_intents(lease_key="repo/b"), ())

    def test_expiry_evaluated_after_begin_immediate_lock(self) -> None:
        now_box, seen_in_tx, errors = [100.0], [], []
        ready, locked = threading.Event(), threading.Event()
        with OperatorStore(self.db_path, clock=lambda: now_box[0]) as s:
            self.assertEqual(s.acquire_lease("repo/a", "owner-a", ttl_seconds=10.0).expires_at, 110.0)
            self.assertEqual(s.renew_lease("repo/a", "owner-a", 1, ttl_seconds=10.0).expires_at, 110.0)

        def worker() -> None:
            holder: list[OperatorStore] = []
            def wclock() -> float:
                if holder:
                    seen_in_tx.append(holder[0]._conn_or_raise().in_transaction)
                return now_box[0]
            with OperatorStore(self.db_path, clock=wclock) as wstore:
                holder.append(wstore)
                ready.set()
                locked.wait(timeout=2.0)
                try:
                    wstore.upsert_work_item_fenced("repo/a", "owner-a", 1, work_key="w1", state="executing", payload_metadata={"ok": True})
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        self.assertTrue(ready.wait(timeout=2.0))
        blocker = sqlite3.connect(str(self.db_path), isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        now_box[0] = 104.0
        locked.set()
        threading.Event().wait(0.05)
        now_box[0] = 106.0
        blocker.execute("COMMIT")
        blocker.close()
        thread.join(timeout=5.0)
        self.assertEqual((len(errors), type(errors[0]), seen_in_tx), (1, StaleFencingTokenError, [True]))
        with OperatorStore(self.db_path) as check_store:
            self.assertIsNone(check_store.get_work_item("w1"))

    def test_live_reopen_no_fd_concurrent_mkdir_and_backup_dir_fsync(self) -> None:
        with OperatorStore(self.db_path, clock=lambda: 10.0) as s1:
            s1.acquire_lease("repo/a", "owner-a", ttl_seconds=30.0)
            live_paths = {str(self.db_path), *(f"{self.db_path}{s}" for s in ("-wal", "-shm", "-journal"))}
            with mock.patch("code_mower.operator_store.os.open", wraps=os.open) as m_open:
                with OperatorStore(self.db_path) as s2:
                    self.assertEqual(s2.get_lease("repo/a").owner_id, "owner-a")
                self.assertEqual({str(c.args[0]) for c in m_open.call_args_list} & live_paths, set())
            events, dir_fds, dest = [], set(), self.root / "backups" / "snap.db"
            orig_open, orig_replace, orig_fsync = os.open, os.replace, os.fsync

            def spy_open(path, flags, *args):
                fd = orig_open(path, flags, *args)
                if Path(path) in (dest.parent, dest.parent.parent):
                    dir_fds.add(fd)
                return fd

            with mock.patch("code_mower.operator_store.os.open", side_effect=spy_open), \
                    mock.patch("code_mower.operator_store.os.replace", side_effect=lambda a, b: (events.append("replace"), orig_replace(a, b))[1]), \
                    mock.patch("code_mower.operator_store.os.fsync", side_effect=lambda fd: (events.append("fsync_dir" if fd in dir_fds else "fsync_file"), orig_fsync(fd))[1]):
                s1.backup_snapshot(dest)
            self.assertEqual(events, ["fsync_file", "replace", "fsync_dir", "fsync_dir"])
            nested_dest = self.root / "nested-a" / "nested-b" / "snap.db"
            with mock.patch("code_mower.operator_store._fsync_dir") as m_fsync_dir:
                s1.backup_snapshot(nested_dest)
            self.assertEqual(
                [call.args[0] for call in m_fsync_dir.call_args_list],
                [self.root / "nested-a" / "nested-b", self.root / "nested-a", self.root],
            )
        orig_mkdir = os.mkdir
        with mock.patch("code_mower.operator_store.os.mkdir", side_effect=lambda p, m=0o777: (orig_mkdir(p, m), (_ for _ in ()).throw(FileExistsError(p)))):
            with OperatorStore(self.root / "race-ok" / "operator.db") as s3:
                self.assertEqual(stat.S_IMODE(os.lstat(s3.path.parent).st_mode), 0o700)
                self.assertTrue(s3.verify_integrity())
        with mock.patch("code_mower.operator_store.os.mkdir", side_effect=lambda p, m=0o777: (os.symlink(self.db_path.parent, p), (_ for _ in ()).throw(FileExistsError(p)))):
            with self.assertRaises(StoreSecurityError):
                OperatorStore(self.root / "race-link" / "operator.db")
        wal_path, orig_lstat = Path(f"{self.db_path}-wal"), os.lstat

        def disappearing_wal(path):
            if Path(path) == wal_path:
                raise FileNotFoundError(path)
            return orig_lstat(path)

        with mock.patch("code_mower.operator_store.os.lstat", side_effect=disappearing_wal):
            with OperatorStore(self.db_path) as s4:
                self.assertTrue(s4.verify_integrity())
        interrupt = [False]

        def flaky_clock() -> float:
            if interrupt[0]:
                raise KeyboardInterrupt("simulated ctrl-c")
            return 200.0

        with OperatorStore(self.db_path, clock=flaky_clock) as s5:
            interrupt[0] = True
            with self.assertRaises(KeyboardInterrupt):
                s5.acquire_lease("repo/kb", "owner-a", ttl_seconds=30.0)
            self.assertFalse(s5._conn_or_raise().in_transaction)
            interrupt[0] = False
            self.assertEqual(s5.acquire_lease("repo/kb", "owner-a", ttl_seconds=30.0).fencing_token, 1)
        # Missing required column (request_digest / renew_by) or missing PK/UNIQUE fails closed.
        for name, ddl in (
            ("incomplete.db", "CREATE TABLE schema_meta (id INTEGER PRIMARY KEY, schema_version INTEGER, updated_at REAL); INSERT INTO schema_meta VALUES (1,1,1.0); CREATE TABLE operator_leases (lease_key TEXT PRIMARY KEY, owner_id TEXT, fencing_token INTEGER, acquired_at REAL, renew_by REAL, expires_at REAL); CREATE TABLE work_items (work_key TEXT PRIMARY KEY, lease_key TEXT, state TEXT, payload_metadata_json TEXT, fencing_token INTEGER, updated_at REAL); CREATE TABLE action_intents (idempotency_key TEXT PRIMARY KEY, lease_key TEXT, work_key TEXT, action_type TEXT, status TEXT, fencing_token INTEGER, settled_fencing_token INTEGER, outcome_metadata_json TEXT, created_at REAL, updated_at REAL);"),
            ("no-renew-by.db", "CREATE TABLE schema_meta (id INTEGER PRIMARY KEY, schema_version INTEGER, updated_at REAL); INSERT INTO schema_meta VALUES (1,1,1.0); CREATE TABLE operator_leases (lease_key TEXT PRIMARY KEY, owner_id TEXT, fencing_token INTEGER, acquired_at REAL, expires_at REAL); CREATE TABLE work_items (work_key TEXT PRIMARY KEY, lease_key TEXT, state TEXT, payload_metadata_json TEXT, fencing_token INTEGER, updated_at REAL); CREATE TABLE action_intents (idempotency_key TEXT PRIMARY KEY, lease_key TEXT, work_key TEXT, action_type TEXT, request_digest TEXT, status TEXT, fencing_token INTEGER, settled_fencing_token INTEGER, outcome_metadata_json TEXT, created_at REAL, updated_at REAL);"),
            ("no-pk.db", "CREATE TABLE schema_meta (id INTEGER PRIMARY KEY, schema_version INTEGER, updated_at REAL); INSERT INTO schema_meta VALUES (1,1,1.0); CREATE TABLE operator_leases (lease_key TEXT, owner_id TEXT, fencing_token INTEGER, acquired_at REAL, renew_by REAL, expires_at REAL); CREATE TABLE work_items (work_key TEXT, lease_key TEXT, state TEXT, payload_metadata_json TEXT, fencing_token INTEGER, updated_at REAL); CREATE TABLE action_intents (idempotency_key TEXT, lease_key TEXT, work_key TEXT, action_type TEXT, request_digest TEXT, status TEXT, fencing_token INTEGER, settled_fencing_token INTEGER, outcome_metadata_json TEXT, created_at REAL, updated_at REAL);"),
        ):
            bad_db = self.root / "state" / name
            conn = sqlite3.connect(str(bad_db))
            conn.executescript(ddl)
            conn.commit()
            conn.close()
            with self.assertRaises(StoreSchemaError):
                OperatorStore(bad_db)
        shared_dir = self.root / "shared-755"
        shared_dir.mkdir(mode=0o755)
        os.chmod(shared_dir, 0o755)
        with self.assertRaises(StoreSecurityError):
            OperatorStore(shared_dir / "operator.db")
        self.assertEqual(stat.S_IMODE(os.lstat(shared_dir).st_mode), 0o755)
        dir1, dir2, orig_cwd = self.root / "cwd1", self.root / "cwd2", os.getcwd()
        dir1.mkdir(mode=0o700)
        dir2.mkdir(mode=0o700)
        try:
            os.chdir(dir1)
            with OperatorStore("rel.db") as rel_store:
                self.assertTrue(rel_store.path.is_absolute())
                os.chdir(dir2)
                for target in (dir1 / "rel.db", dir1 / "rel.db-wal", dir1 / "rel.db-shm", dir1 / "rel.db-journal"):
                    with self.assertRaises(StoreValidationError):
                        rel_store.backup_snapshot(target)
        finally:
            os.chdir(orig_cwd)

    def test_renew_by_deadline_and_takeover_safety_gap(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            with self.assertRaises(StoreValidationError):
                store.acquire_lease("repo/g", "owner-a", ttl_seconds=30.0, renewal_seconds=30.0)
            with self.assertRaises(StoreValidationError):
                store.acquire_lease("repo/g", "owner-a", ttl_seconds=30.0, renewal_seconds=0.0)
            lease = store.acquire_lease("repo/g", "owner-a", ttl_seconds=30.0, renewal_seconds=20.0)
            self.assertEqual((lease.acquired_at, lease.renew_by, lease.expires_at), (100.0, 120.0, 130.0))
            now[0] = 119.0
            store.upsert_work_item_fenced("repo/g", "owner-a", 1, work_key="wg", state="claimed", payload_metadata={"ok": 1})
            intent, _ = store.record_action_intent_fenced("repo/g", "owner-a", 1, idempotency_key="ig", work_key="wg", action_type="comment")
            # At renew_by (120.0) and inside [renew_by, expires_at) safety gap:
            # holder cannot mutate, another owner cannot take over, but holder CAN renew before expires_at.
            for t in (120.0, 125.0):
                now[0] = t
                with self.assertRaises(StaleFencingTokenError):
                    store.upsert_work_item_fenced("repo/g", "owner-a", 1, work_key="wg", state="executing", payload_metadata={"ok": 2})
                with self.assertRaises(StaleFencingTokenError):
                    store.record_action_intent_fenced("repo/g", "owner-a", 1, idempotency_key="ig2", work_key="wg", action_type="comment")
                with self.assertRaises(StaleFencingTokenError):
                    store.settle_action_intent_fenced("repo/g", "owner-a", 1, idempotency_key=intent.idempotency_key, status="reconciling")
                with self.assertRaises(LeaseContentionError):
                    store.acquire_lease("repo/g", "owner-b", ttl_seconds=30.0, renewal_seconds=20.0)
            renewed = store.renew_lease("repo/g", "owner-a", 1, ttl_seconds=30.0, renewal_seconds=20.0)
            self.assertEqual((renewed.fencing_token, renewed.acquired_at, renewed.renew_by, renewed.expires_at), (1, 125.0, 145.0, 155.0))
            store.upsert_work_item_fenced("repo/g", "owner-a", 1, work_key="wg", state="executing", payload_metadata={"ok": 3})
            # At expires_at (155.0): renewal fails and takeover by owner-b succeeds with token 2.
            now[0] = 155.0
            with self.assertRaises(StaleFencingTokenError):
                store.renew_lease("repo/g", "owner-a", 1, ttl_seconds=30.0, renewal_seconds=20.0)
            takeover = store.acquire_lease("repo/g", "owner-b", ttl_seconds=30.0, renewal_seconds=20.0)
            self.assertEqual((takeover.fencing_token, takeover.renew_by, takeover.expires_at), (2, 175.0, 185.0))


if __name__ == "__main__":
    unittest.main()
