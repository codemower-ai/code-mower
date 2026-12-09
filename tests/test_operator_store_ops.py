"""Stdlib unittest coverage for OperatorStore projection, retention, export, and rollback ops."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock

from code_mower.operator_store import (
    SCHEMA_VERSION, OperatorStore, OperatorStoreError, StaleFencingTokenError,
    StoreSchemaError, StoreSecurityError, StoreValidationError,
)
from code_mower.operator_store_ops import (
    EXPORT_SCHEMA, PROJECTION_SCHEMA, build_operator_store_projection, export_redacted_metadata,
    prune_terminal_records, purge_lease_scope, redact_metadata, rehearse_snapshot_rollback,
    restore_snapshot,
)


class OperatorStoreOpsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root, self.db_path = Path(self._tmp.name), Path(self._tmp.name) / "state" / "operator.db"

    def tearDown(self) -> None: self._tmp.cleanup()

    def test_projection_lease_states_counts_and_privacy(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            la = store.acquire_lease("repo/a", "owner-a", ttl_seconds=60.0, renewal_seconds=30.0)
            lb = store.acquire_lease("repo/b", "owner-b", ttl_seconds=20.0, renewal_seconds=10.0)
            store.acquire_lease("repo/c", "owner-c", ttl_seconds=10.0, renewal_seconds=5.0)
            ld = store.acquire_lease("repo/d", "owner-d", ttl_seconds=60.0, renewal_seconds=30.0)
            store.release_lease("repo/d", "owner-d", ld.fencing_token)
            now[0] = 101.0
            store.upsert_work_item_fenced("repo/a", "owner-a", la.fencing_token, work_key="wa-done", state="completed", payload_metadata={"pr": 1})
            store.upsert_work_item_fenced("repo/a", "owner-a", la.fencing_token, work_key="wa-run", state="executing", payload_metadata={"pr": 2})
            store.upsert_work_item_fenced("repo/b", "owner-b", lb.fencing_token, work_key="wb-fail", state="failed", payload_metadata={"pr": 3})
            store.record_action_intent_fenced("repo/a", "owner-a", la.fencing_token, idempotency_key="ia-1", work_key="wa-done", action_type="comment")
            store.settle_action_intent_fenced("repo/a", "owner-a", la.fencing_token, idempotency_key="ia-1", status="succeeded", outcome_metadata={"ok": True})
            store.record_action_intent_fenced("repo/a", "owner-a", la.fencing_token, idempotency_key="ia-2", work_key="wa-run", action_type="dispatch")
            store.record_action_intent_fenced("repo/b", "owner-b", lb.fencing_token, idempotency_key="ib-1", work_key="wb-fail", action_type="comment")
            store.settle_action_intent_fenced("repo/b", "owner-b", lb.fencing_token, idempotency_key="ib-1", status="reconciling")
            now[0] = 115.0  # repo/a active, repo/b in_renewal_gap, repo/c expired, repo/d released
            proj = build_operator_store_projection(store)
            self.assertEqual((proj["schema"], proj["schema_version"], proj["observed_at"]), (PROJECTION_SCHEMA, SCHEMA_VERSION, 115.0))
            self.assertEqual({x["lease_key"]: x["status"] for x in proj["leases"]}, {"repo/a": "active", "repo/b": "in_renewal_gap", "repo/c": "expired", "repo/d": "released"})
            self.assertEqual(proj["lease_counts"], {"active": 1, "in_renewal_gap": 1, "expired": 1, "released": 1, "clock_skew": 0})
            self.assertEqual(proj["work_items"], {"total": 3, "terminal": 2, "non_terminal": 1, "by_state": {"completed": 1, "executing": 1, "failed": 1}})
            self.assertEqual(proj["action_intents"], {"total": 3, "settled": 1, "uncertain": 2, "by_status": {"pending": 1, "reconciling": 1, "succeeded": 1, "failed": 0}})
            self.assertEqual(proj["totals"], {"leases": 4, "work_items": 3, "action_intents": 3, "rows": 10})
            scoped = build_operator_store_projection(store, lease_key="repo/a")
            self.assertEqual((scoped["lease_key"], scoped["totals"]["rows"], scoped["work_items"]["total"], scoped["action_intents"]["settled"], scoped["action_intents"]["uncertain"]), ("repo/a", 5, 2, 1, 1))
            now[0] = 50.0  # Clock skew before acquired_at
            self.assertEqual(build_operator_store_projection(store, lease_key="repo/a")["leases"][0]["status"], "clock_skew")
            secret_tok, mac_home = "ghp_" + "Z" * 30, "/" + "Users/example"
            conn = store._conn_or_raise()
            conn.execute("UPDATE operator_leases SET owner_id=? WHERE lease_key='repo/c'", (f"Bearer {secret_tok}",))
            conn.execute("UPDATE work_items SET payload_metadata_json=? WHERE work_key='wa-done'", (json.dumps({"diff": secret_tok, "path": f"{mac_home}/private.py"}),))
            proj_json = json.dumps(build_operator_store_projection(store))
            for forbidden in (secret_tok, mac_home, "payload_metadata"):
                self.assertNotIn(forbidden, proj_json)
            conn.execute("UPDATE operator_leases SET renew_by=expires_at WHERE lease_key='repo/a'")
            with self.assertRaises(StoreSchemaError):
                build_operator_store_projection(store)

    def test_prune_terminal_records_and_purge_lease_scope_fenced(self) -> None:
        now = [100.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            la = store.acquire_lease("repo/a", "owner-a", ttl_seconds=400.0, renewal_seconds=200.0)
            lb = store.acquire_lease("repo/b", "owner-b", ttl_seconds=400.0, renewal_seconds=200.0)
            now[0] = 110.0
            for wk, st in (("wa-old-done", "completed"), ("wa-old-cancel", "cancelled"), ("wa-old-active", "executing"), ("wa-done-uncertain", "completed"), ("wa-done-recent-ai", "completed"), ("wa-recent-done-old-ai", "executing")):
                store.upsert_work_item_fenced("repo/a", "owner-a", la.fencing_token, work_key=wk, state=st, payload_metadata={"w": wk})
            store.upsert_work_item_fenced("repo/b", "owner-b", lb.fencing_token, work_key="wb-old-done", state="completed", payload_metadata={"w": "b"})
            for ik, wk, settle in (
                ("ia-settled-old", "wa-old-done", "succeeded"),
                ("ia-settled-active", "wa-old-active", "succeeded"),
                ("ia-settled-with-uncertain", "wa-done-uncertain", "succeeded"),
                ("ia-uncertain", "wa-done-uncertain", None),
                ("ia-old-on-recent-done", "wa-recent-done-old-ai", "succeeded"),
            ):
                store.record_action_intent_fenced("repo/a", "owner-a", la.fencing_token, idempotency_key=ik, work_key=wk, action_type="comment")
                if settle:
                    store.settle_action_intent_fenced("repo/a", "owner-a", la.fencing_token, idempotency_key=ik, status=settle)
            store.record_action_intent_fenced("repo/b", "owner-b", lb.fencing_token, idempotency_key="ib-settled-old", work_key="wb-old-done", action_type="comment")
            store.settle_action_intent_fenced("repo/b", "owner-b", lb.fencing_token, idempotency_key="ib-settled-old", status="failed")
            now[0] = 190.0
            store.upsert_work_item_fenced("repo/a", "owner-a", la.fencing_token, work_key="wa-new-done", state="failed", payload_metadata={"n": 6})
            store.upsert_work_item_fenced("repo/a", "owner-a", la.fencing_token, work_key="wa-recent-done-old-ai", state="completed", payload_metadata={"n": 7})
            store.record_action_intent_fenced("repo/a", "owner-a", la.fencing_token, idempotency_key="ia-recent-settled", work_key="wa-done-recent-ai", action_type="comment")
            store.settle_action_intent_fenced("repo/a", "owner-a", la.fencing_token, idempotency_key="ia-recent-settled", status="succeeded")
            for bad in (True, False, -1.0, math.nan, math.inf, "10"):
                with self.assertRaises(StoreValidationError):
                    prune_terminal_records(store, la, older_than_seconds=bad)  # type: ignore[arg-type]
            now[0] = 200.0  # cutoff=150; repo/a active until 300
            res = prune_terminal_records(store, la, older_than_seconds=50.0)
            self.assertEqual((res.lease_key, res.deleted_work_items, res.deleted_action_intents, res.cutoff), ("repo/a", 2, 1, 150.0))
            self.assertEqual((store.get_work_item("wa-old-done"), store.get_work_item("wa-old-cancel"), store.get_action_intent("ia-settled-old")), (None, None, None))
            for kept in ("wa-old-active", "wa-done-uncertain", "wa-done-recent-ai", "wa-recent-done-old-ai", "wa-new-done", "wb-old-done"):
                self.assertIsNotNone(store.get_work_item(kept))
            for kept in ("ia-settled-active", "ia-settled-with-uncertain", "ia-uncertain", "ia-recent-settled", "ia-old-on-recent-done", "ib-settled-old"):
                self.assertIsNotNone(store.get_action_intent(kept))
            purged = purge_lease_scope(store, la)
            self.assertEqual((purged.lease_key, purged.deleted_work_items, purged.deleted_action_intents), ("repo/a", 5, 5))
            self.assertEqual((store.get_work_item("wa-old-active"), store.get_action_intent("ia-uncertain"), store.get_lease("repo/a").fencing_token), (None, None, 1))
            self.assertTrue(store.get_work_item("wb-old-done") is not None and store.get_action_intent("ib-settled-old") is not None)
            now[0] = 300.0  # Renewal-gap [300, 500) and post-takeover stale token fail closed.
            for fn in (lambda: prune_terminal_records(store, la, older_than_seconds=0.0), lambda: purge_lease_scope(store, la)):
                with self.assertRaises(StaleFencingTokenError):
                    fn()
            now[0] = 500.0
            self.assertEqual(store.acquire_lease("repo/a", "owner-a2", ttl_seconds=60.0).fencing_token, 2)
            with self.assertRaises(StaleFencingTokenError):
                prune_terminal_records(store, la, older_than_seconds=0.0)

    def test_export_redacted_metadata_atomic_private_and_safe(self) -> None:
        now = [200.0]
        secret_tok, secret_key = "sk-ant-" + "A" * 28, "ghp_" + "B" * 30
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            la = store.acquire_lease("repo/a", "owner-a", ttl_seconds=60.0)
            store.upsert_work_item_fenced("repo/a", "owner-a", la.fencing_token, work_key="w1", state="completed", payload_metadata={"pr": 7})
            store.record_action_intent_fenced("repo/a", "owner-a", la.fencing_token, idempotency_key="i1", work_key="w1", action_type="comment")
            store.settle_action_intent_fenced("repo/a", "owner-a", la.fencing_token, idempotency_key="i1", status="succeeded", outcome_metadata={"remote_id": "r1"})
            mac_home = "/" + "Users/example"
            file_uri_mac, file_uri_host, file_uri_win = f"file://{mac_home}/repo", f"file://localhost{mac_home}/k", "file:///C:/" + "Users/bob/a.py"
            dirty = {
                "pr": 7, "diff": "@@ secret @@", "source_code": "x=1", "my_api_key": "k", secret_key: "v",
                "raw_stdout": "leak-out", "provider_stderr": "leak-err", "prompt_text": "leak-p", "diff_body": "leak-d",
                "rawStdout": "camel-out", "providerStderr": "camel-err", "HTTPAuthorization": "camel-auth",
                "nested": {"promptText": "nested-p", "apiKey": "nested-k", "diffBody": "nested-d", "headSha": "a" * 40},
                file_uri_mac: "strip-key", "file:///home/example/k": "strip-linux-key",
                "note": f"Bearer {secret_tok}", "home": f"{mac_home}/repo/a.py", "linux": "/home/example/a.py",
                "win": r"C:\Users\bob\k.txt", "uri_mac": file_uri_host, "uri_home": "file:///home/example/p", "uri_win": file_uri_win,
                "diag_colon": f"error:{mac_home}/app.py", "diag_bracket": "[/home/example/work]",
            }
            conn = store._conn_or_raise()
            conn.execute("UPDATE work_items SET payload_metadata_json=? WHERE work_key='w1'", (json.dumps(dirty),))
            conn.execute("UPDATE action_intents SET outcome_metadata_json=? WHERE idempotency_key='i1'", (json.dumps({"remote_id": "r1", "raw_output": secret_tok}),))
            dest = self.root / "exports" / "nested" / "meta.json"
            live_paths = {str(self.db_path), *(f"{self.db_path}{s}" for s in ("-wal", "-shm", "-journal"))}
            events, orig_fsync, orig_replace = [], os.fsync, os.replace
            with mock.patch("code_mower.operator_store_ops.os.open", wraps=os.open) as m_open, \
                    mock.patch("code_mower.operator_store_ops.os.fsync", side_effect=lambda fd: (events.append("fsync_file"), orig_fsync(fd))[1]), \
                    mock.patch("code_mower.operator_store_ops.os.replace", side_effect=lambda a, b: (events.append("replace"), orig_replace(a, b))[1]), \
                    mock.patch("code_mower.operator_store_ops._fsync_dir", side_effect=lambda d: events.append(("fsync_dir", d))):
                out = export_redacted_metadata(store, dest, trusted_root=self.root)
            self.assertEqual(stat.S_IMODE(os.lstat(out).st_mode), 0o600)
            self.assertEqual({str(c.args[0]) for c in m_open.call_args_list} & live_paths, set())
            self.assertEqual(events, ["fsync_file", "replace", ("fsync_dir", self.root / "exports" / "nested"), ("fsync_dir", self.root / "exports"), ("fsync_dir", self.root)])
            raw_text = out.read_text(encoding="utf-8")
            for leaked in (secret_tok, secret_key, "@@ secret @@", "source_code", "my_api_key", "raw_output", "raw_stdout", "provider_stderr", "rawStdout", "providerStderr", "HTTPAuthorization", "promptText", "apiKey", "diffBody", "camel-out", "camel-err", "camel-auth", "nested-p", "nested-k", "nested-d", "leak-out", "leak-err", "leak-p", "leak-d", mac_home, "/home/example", r"C:\Users\bob", "strip-key", "strip-linux-key", file_uri_win):
                self.assertNotIn(leaked, raw_text)
            parsed = json.loads(raw_text)
            self.assertEqual((parsed["schema"], parsed["projection"]["schema"]), (EXPORT_SCHEMA, PROJECTION_SCHEMA))
            self.assertEqual(parsed["work_items"][0]["payload_metadata"], {"diag_bracket": "[REDACTED]", "diag_colon": "[REDACTED]", "home": "[REDACTED]", "linux": "[REDACTED]", "nested": {"headSha": "a" * 40}, "note": "[REDACTED]", "pr": 7, "uri_home": "[REDACTED]", "uri_mac": "[REDACTED]", "uri_win": "[REDACTED]", "win": "[REDACTED]"})
            self.assertEqual(parsed["action_intents"][0]["outcome_metadata"], {"remote_id": "r1"})
            self.assertEqual(redact_metadata({"prompt": "x", "nested": [{"token": "y", "ok": 1}]}), {"nested": [{"ok": 1}]})
            for bad_dest in (self.db_path, *(Path(f"{self.db_path}{s}") for s in ("-wal", "-shm", "-journal"))):
                with self.assertRaises(StoreValidationError):
                    export_redacted_metadata(store, bad_dest)
            link_dest, link_dir = self.root / "exports" / "link.json", self.root / "exp-link"
            os.symlink(out, link_dest)
            os.symlink(self.root / "exports", link_dir)
            world_dir = self.root / "world-755"
            world_dir.mkdir(mode=0o755)
            os.chmod(world_dir, 0o755)
            for sec_dest, kw in ((link_dest, {}), (link_dir / "nested" / "x.json", {}), (self.root / "outside.json", {"trusted_root": self.root / "exports"}), (world_dir / "meta.json", {})):
                with self.assertRaises(StoreSecurityError):
                    export_redacted_metadata(store, sec_dest, **kw)
            with mock.patch("code_mower.operator_store_ops.os.fsync", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    export_redacted_metadata(store, self.root / "exports" / "interrupted.json")
            self.assertFalse(any(p.name.endswith(".tmp") for p in (self.root / "exports").iterdir()))
        with self.assertRaises(OperatorStoreError):
            export_redacted_metadata(store, self.root / "never-created" / "meta.json")
        self.assertFalse((self.root / "never-created").exists())

    def test_rehearse_snapshot_rollback_and_schema_upgrade_recovery(self) -> None:
        now = [300.0]
        with OperatorStore(self.db_path, clock=lambda: now[0]) as store:
            la = store.acquire_lease("repo/a", "owner-a", ttl_seconds=120.0)
            store.upsert_work_item_fenced("repo/a", "owner-a", la.fencing_token, work_key="w1", state="executing", payload_metadata={"attempt": 1})
            store.record_action_intent_fenced("repo/a", "owner-a", la.fencing_token, idempotency_key="idem-uncertain", work_key="w1", action_type="dispatch", request_payload={"sha": "a" * 40})
            r1 = rehearse_snapshot_rollback(store, self.root / "backups" / "snap1.db", trusted_root=self.root)
            self.assertEqual((r1.integrity_ok, r1.mutation_observed, r1.state_matches_pre_mutation, r1.restore_path, r1.pre_mutation_counts), (True, True, True, None, r1.restored_counts))
            self.assertGreater(r1.post_mutation_counts["work_items"], r1.pre_mutation_counts["work_items"])
            # Live store is never mutated by rehearsal!
            self.assertEqual(build_operator_store_projection(store)["work_items"]["total"], 1)
            self.assertFalse(any(p.name.startswith(".rollback-rehearsal-") for p in (self.root / "backups").iterdir()))
            with self.assertRaises(StoreValidationError):
                rehearse_snapshot_rollback(store, self.root / "backups" / "snap-bad.db", restore_path=self.db_path)
            # Symmetric sidecar overlap (backup_path == restore_path-wal) rejected BEFORE creating backup_path.
            sym_restore = self.root / "restored" / "sym.db"
            sym_backup = Path(f"{sym_restore}-wal")
            with self.assertRaises(StoreValidationError):
                rehearse_snapshot_rollback(store, sym_backup, restore_path=sym_restore, trusted_root=self.root)
            self.assertFalse(sym_backup.exists())
            # No-op mutate_fn on isolated copy reports mutation_observed=False even if live store mutates concurrently.
            def live_concurrent_only(_isolated: OperatorStore) -> None:
                now[0] += 1.0
                store.upsert_work_item_fenced("repo/a", "owner-a", la.fencing_token, work_key="w-live-only", state="observed", payload_metadata={"live": True})
            r_noop = rehearse_snapshot_rollback(store, self.root / "backups" / "snap-noop.db", mutate_fn=live_concurrent_only, trusted_root=self.root)
            self.assertEqual((r_noop.integrity_ok, r_noop.mutation_observed, r_noop.state_matches_pre_mutation), (True, False, True))
            restored_target = self.root / "restored" / "rollback.db"
            def custom_mut(isolated: OperatorStore) -> None:
                now[0] += 1.0
                isolated.upsert_work_item_fenced("repo/a", "owner-a", la.fencing_token, work_key="w1", state="failed", payload_metadata={"attempt": 2})
                isolated.settle_action_intent_fenced("repo/a", "owner-a", la.fencing_token, idempotency_key="idem-uncertain", status="failed")
            r2 = rehearse_snapshot_rollback(store, self.root / "backups" / "snap2.db", mutate_fn=custom_mut, restore_path=restored_target, trusted_root=self.root)
            self.assertEqual((r2.restore_path, r2.schema_version, r2.integrity_ok, r2.mutation_observed, r2.state_matches_pre_mutation), (restored_target, SCHEMA_VERSION, True, True, True))
            self.assertEqual(stat.S_IMODE(os.lstat(restored_target).st_mode), 0o600)
            self.assertEqual(store.get_work_item("w1").state, "executing")  # Live store untouched by custom_mut.
            # Failed mutate_fn after committing on isolated rehearsal DB must NEVER overwrite existing restore_path.
            before_bytes = restored_target.read_bytes()
            def failing_mut(isolated: OperatorStore) -> None:
                now[0] += 1.0
                isolated.upsert_work_item_fenced("repo/a", "owner-a", la.fencing_token, work_key="w1", state="cancelled", payload_metadata={"boom": True})
                raise RuntimeError("rehearsal abort")
            with self.assertRaises(RuntimeError):
                rehearse_snapshot_rollback(store, self.root / "backups" / "snap-fail.db", mutate_fn=failing_mut, restore_path=restored_target, trusted_root=self.root)
            self.assertEqual(restored_target.read_bytes(), before_bytes)
            with OperatorStore(restored_target, clock=lambda: now[0], trusted_root=self.root) as intact:
                self.assertEqual(intact.get_work_item("w1").state, "executing")
            # Mutating only schema_meta.updated_at is detected and rolled back to the exact original timestamp.
            orig_meta_ts = store._conn_or_raise().execute("SELECT updated_at FROM schema_meta WHERE id=1").fetchone()[0]
            meta_target = self.root / "restored" / "meta-rollback.db"
            r_meta = rehearse_snapshot_rollback(
                store, self.root / "backups" / "snap-meta.db",
                mutate_fn=lambda iso: iso._conn_or_raise().execute("UPDATE schema_meta SET updated_at=? WHERE id=1", (orig_meta_ts + 999.0,)),
                restore_path=meta_target, trusted_root=self.root,
            )
            self.assertEqual((r_meta.integrity_ok, r_meta.mutation_observed, r_meta.state_matches_pre_mutation), (True, True, True))
            with OperatorStore(meta_target, clock=lambda: now[0], trusted_root=self.root) as meta_restored:
                self.assertEqual(meta_restored._conn_or_raise().execute("SELECT updated_at FROM schema_meta WHERE id=1").fetchone()[0], orig_meta_ts)
            # Schema-only DDL/user_version mutations are detected and rolled back cleanly.
            def ddl_mut(iso: OperatorStore) -> None:
                c = iso._conn_or_raise()
                c.execute("CREATE TABLE temp_extra (id INTEGER PRIMARY KEY)")
                c.execute("CREATE INDEX idx_temp_state ON work_items(state)")
                c.execute("PRAGMA user_version = 7")
            ddl_target = self.root / "restored" / "ddl-rollback.db"
            r_ddl = rehearse_snapshot_rollback(store, self.root / "backups" / "snap-ddl.db", mutate_fn=ddl_mut, restore_path=ddl_target, trusted_root=self.root)
            self.assertEqual((r_ddl.integrity_ok, r_ddl.mutation_observed, r_ddl.state_matches_pre_mutation), (True, True, True))
            with OperatorStore(ddl_target, clock=lambda: now[0], trusted_root=self.root) as ddl_restored:
                c = ddl_restored._conn_or_raise()
                self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], 0)
                self.assertIsNone(c.execute("SELECT name FROM sqlite_master WHERE name='temp_extra'").fetchone())
            r_app = rehearse_snapshot_rollback(store, self.root / "backups" / "snap-app.db", mutate_fn=lambda iso: iso._conn_or_raise().execute("PRAGMA application_id = 12345"), trusted_root=self.root)
            self.assertEqual((r_app.integrity_ok, r_app.mutation_observed, r_app.state_matches_pre_mutation), (True, True, True))
            # ANALYZE populates sqlite_stat1; full sqlite_master capture detects it and verifies rollback removes it.
            r_stat = rehearse_snapshot_rollback(store, self.root / "backups" / "snap-stat.db", mutate_fn=lambda iso: iso._conn_or_raise().execute("ANALYZE"), trusted_root=self.root)
            self.assertEqual((r_stat.integrity_ok, r_stat.mutation_observed, r_stat.state_matches_pre_mutation), (True, True, True))
            # Schema-destructive mutation (DROP TABLE schema_meta) and falsy callable mutate_fn both work cleanly.
            drop_target = self.root / "restored" / "drop-rollback.db"
            r_drop = rehearse_snapshot_rollback(store, self.root / "backups" / "snap-drop.db", mutate_fn=lambda iso: iso._conn_or_raise().execute("DROP TABLE schema_meta"), restore_path=drop_target, trusted_root=self.root)
            self.assertEqual((r_drop.integrity_ok, r_drop.mutation_observed, r_drop.state_matches_pre_mutation, r_drop.schema_version), (True, True, True, SCHEMA_VERSION))
            with OperatorStore(drop_target, clock=lambda: now[0], trusted_root=self.root) as drop_restored:
                self.assertEqual(drop_restored.schema_version(), SCHEMA_VERSION)
            class _FalsyNoop:
                def __bool__(self) -> bool: return False
                def __call__(self, _iso: OperatorStore) -> None: pass
            r_falsy = rehearse_snapshot_rollback(store, self.root / "backups" / "snap-falsy.db", mutate_fn=_FalsyNoop(), trusted_root=self.root)
            self.assertEqual((r_falsy.integrity_ok, r_falsy.mutation_observed, r_falsy.state_matches_pre_mutation), (True, False, True))
            # Dynamic full-table capture preserves SQLite storage classes (int 1 vs float 1.0) and rolls back cleanly.
            ext_db, ext_target = self.root / "state" / "ext.db", self.root / "restored" / "ext-rollback.db"
            with OperatorStore(ext_db, clock=lambda: now[0]) as ext_store:
                ec = ext_store._conn_or_raise()
                ec.execute("CREATE TABLE ext_notes (k TEXT PRIMARY KEY, v BLOB)")
                ec.executemany("INSERT INTO ext_notes (k, v) VALUES (?, ?)", [("a", None), ("b", 1), ("c", b"raw")])
                r_ext = rehearse_snapshot_rollback(
                    ext_store, self.root / "backups" / "snap-ext.db",
                    mutate_fn=lambda iso: iso._conn_or_raise().execute("UPDATE ext_notes SET v=? WHERE k='b'", (1.0,)),
                    restore_path=ext_target, trusted_root=self.root,
                )
                self.assertEqual((r_ext.integrity_ok, r_ext.mutation_observed, r_ext.state_matches_pre_mutation), (True, True, True))
            with OperatorStore(ext_target, clock=lambda: now[0], trusted_root=self.root) as ext_restored:
                rows = [tuple(r) for r in ext_restored._conn_or_raise().execute("SELECT k, v FROM ext_notes ORDER BY k")]
                self.assertEqual(rows, [("a", None), ("b", 1), ("c", b"raw")])
                self.assertIs(type(rows[1][1]), int)
                # Implicit rowid-only change (plus WITHOUT ROWID compatibility) is detected and rolled back.
                orig_rid = ext_restored._conn_or_raise().execute("SELECT _rowid_ FROM ext_notes WHERE k='a'").fetchone()[0]
                ext_restored._conn_or_raise().execute("CREATE TABLE ext_no_rid (k TEXT PRIMARY KEY, v INT) WITHOUT ROWID")
                ext_restored._conn_or_raise().execute("INSERT INTO ext_no_rid VALUES ('x', 1)")
                rid_target = self.root / "restored" / "rid-rollback.db"
                r_rid = rehearse_snapshot_rollback(
                    ext_restored, self.root / "backups" / "snap-rid.db",
                    mutate_fn=lambda iso: iso._conn_or_raise().execute("UPDATE ext_notes SET _rowid_ = _rowid_ + 100 WHERE k='a'"),
                    restore_path=rid_target, trusted_root=self.root,
                )
                self.assertEqual((r_rid.integrity_ok, r_rid.mutation_observed, r_rid.state_matches_pre_mutation), (True, True, True))
            with OperatorStore(rid_target, clock=lambda: now[0], trusted_root=self.root) as rid_restored:
                self.assertEqual(rid_restored._conn_or_raise().execute("SELECT _rowid_ FROM ext_notes WHERE k='a'").fetchone()[0], orig_rid)
                # Table with a generated `_rowid_` column uses next unshadowed alias (`oid`) via PRAGMA table_xinfo.
                rc = rid_restored._conn_or_raise()
                rc.execute('CREATE TABLE ext_gen (k TEXT PRIMARY KEY, "_rowid_" TEXT GENERATED ALWAYS AS (k) VIRTUAL)')
                rc.execute("INSERT INTO ext_gen (k) VALUES ('g1')")
                orig_oid = rc.execute("SELECT oid FROM ext_gen WHERE k='g1'").fetchone()[0]
                gen_target = self.root / "restored" / "gen-rollback.db"
                r_gen = rehearse_snapshot_rollback(
                    rid_restored, self.root / "backups" / "snap-gen.db",
                    mutate_fn=lambda iso: iso._conn_or_raise().execute("UPDATE ext_gen SET oid = oid + 50 WHERE k='g1'"),
                    restore_path=gen_target, trusted_root=self.root,
                )
                self.assertEqual((r_gen.integrity_ok, r_gen.mutation_observed, r_gen.state_matches_pre_mutation), (True, True, True))
            with OperatorStore(gen_target, clock=lambda: now[0], trusted_root=self.root) as gen_restored:
                self.assertEqual(gen_restored._conn_or_raise().execute("SELECT oid FROM ext_gen WHERE k='g1'").fetchone()[0], orig_oid)
            # AUTOINCREMENT sqlite_sequence advance (insert + delete leaving rows identical) is detected and rolled back.
            seq_db, seq_target = self.root / "state" / "seq.db", self.root / "restored" / "seq-rollback.db"
            with OperatorStore(seq_db, clock=lambda: now[0]) as seq_store:
                sc = seq_store._conn_or_raise()
                sc.execute("CREATE TABLE ext_seq (id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT)")
                sc.execute("INSERT INTO ext_seq (label) VALUES ('seed')")
                def seq_mut(iso: OperatorStore) -> None:
                    ic = iso._conn_or_raise()
                    ic.execute("INSERT INTO ext_seq (label) VALUES ('tmp')")
                    ic.execute("DELETE FROM ext_seq WHERE label='tmp'")
                r_seq = rehearse_snapshot_rollback(seq_store, self.root / "backups" / "snap-seq.db", mutate_fn=seq_mut, restore_path=seq_target, trusted_root=self.root)
                self.assertEqual((r_seq.integrity_ok, r_seq.mutation_observed, r_seq.state_matches_pre_mutation), (True, True, True))
            with OperatorStore(seq_target, clock=lambda: now[0], trusted_root=self.root) as seq_restored:
                self.assertEqual(seq_restored._conn_or_raise().execute("SELECT seq FROM sqlite_sequence WHERE name='ext_seq'").fetchone()[0], 1)
            # Tampering backup_path right before final publish fails closed BEFORE os.replace(), leaving restore_path untouched.
            alt_snap = self.root / "backups" / "alt-valid.db"
            with OperatorStore(self.root / "state" / "alt.db", clock=lambda: 999.0) as alt:
                alt.backup_snapshot(alt_snap, trusted_root=self.root)
            tamper_snap, before_tamper = self.root / "backups" / "snap-tamper.db", restored_target.read_bytes()
            orig_restore = restore_snapshot
            def tamper_on_publish(src, dst, **kw):
                if Path(os.path.abspath(dst)) == restored_target:
                    orig_restore(alt_snap, tamper_snap, trusted_root=self.root)
                return orig_restore(src, dst, **kw)
            with mock.patch("code_mower.operator_store_ops.restore_snapshot", side_effect=tamper_on_publish):
                with self.assertRaises(StoreSchemaError):
                    rehearse_snapshot_rollback(store, tamper_snap, restore_path=restored_target, trusted_root=self.root)
            self.assertEqual(restored_target.read_bytes(), before_tamper)
            self.assertFalse(any(p.name.endswith(".tmp") for p in restored_target.parent.iterdir()))
            # Baseline captured directly from completed snapshot (no TOCTOU if store changes before backup_snapshot completes).
            orig_backup = store.backup_snapshot
            def racing_backup(dest, *, trusted_root=None):
                now[0] += 1.0
                store.upsert_work_item_fenced("repo/a", "owner-a", la.fencing_token, work_key="w-raced", state="observed", payload_metadata={"r": 1})
                return orig_backup(dest, trusted_root=trusted_root)
            with mock.patch.object(store, "backup_snapshot", side_effect=racing_backup):
                r3 = rehearse_snapshot_rollback(store, self.root / "backups" / "snap3.db", trusted_root=self.root)
            self.assertTrue(r3.integrity_ok and r3.mutation_observed and r3.state_matches_pre_mutation)
        # Forward schema upgrade failure + staged validation preserves existing valid destination DB on corrupt/empty/incompatible restore.
        upgraded, rolled_back = self.root / "upgraded" / "operator.db", self.root / "rolled-back" / "operator.db"
        restore_snapshot(self.root / "backups" / "snap2.db", upgraded, trusted_root=self.root)
        raw = sqlite3.connect(str(upgraded))
        raw.execute("UPDATE schema_meta SET schema_version = ?", (SCHEMA_VERSION + 1,))
        raw.commit()
        raw.close()
        with self.assertRaises(StoreSchemaError):
            OperatorStore(upgraded, trusted_root=self.root)
        restore_snapshot(self.root / "backups" / "snap2.db", rolled_back, trusted_root=self.root)
        corrupt_snap, empty_snap = self.root / "backups" / "corrupt.db", self.root / "backups" / "empty.db"
        for p, data in ((corrupt_snap, b"not a sqlite database"), (empty_snap, b"")):
            p.write_bytes(data)
            os.chmod(p, 0o600)
        for bad_snap in (corrupt_snap, empty_snap, upgraded):
            with self.assertRaises(StoreSchemaError):
                restore_snapshot(bad_snap, rolled_back, trusted_root=self.root)
        # Reject restoring a snapshot that has an uncheckpointed journal sidecar without touching destination.
        sidecar_wal = Path(f"{self.root / 'backups' / 'snap2.db'}-wal")
        sidecar_wal.write_bytes(b"wal")
        os.chmod(sidecar_wal, 0o600)
        try:
            with self.assertRaises(StoreValidationError):
                restore_snapshot(self.root / "backups" / "snap2.db", rolled_back, trusted_root=self.root)
        finally:
            sidecar_wal.unlink()
        self.assertFalse(any(p.name.endswith(".tmp") for p in rolled_back.parent.iterdir()))
        with OperatorStore(rolled_back, clock=lambda: now[0], trusted_root=self.root) as recovered:
            self.assertTrue(recovered.verify_integrity())
            self.assertEqual(recovered.get_work_item("w1").state, "executing")
            self.assertEqual([i.idempotency_key for i in recovered.list_uncertain_intents()], ["idem-uncertain"])
            now[0] = 500.0
            la_new = recovered.acquire_lease("repo/a", "owner-recovery", ttl_seconds=60.0)
            recovered.settle_action_intent_fenced("repo/a", "owner-recovery", la_new.fencing_token, idempotency_key="idem-uncertain", status="reconciling")
            done = recovered.settle_action_intent_fenced("repo/a", "owner-recovery", la_new.fencing_token, idempotency_key="idem-uncertain", status="succeeded")
            self.assertEqual((done.status, done.settled_fencing_token, recovered.list_uncertain_intents()), ("succeeded", 2, ()))


if __name__ == "__main__":
    unittest.main()
