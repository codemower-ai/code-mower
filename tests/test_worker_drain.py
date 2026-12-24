"""Tests for durable control-plane worker drain state and HTTP endpoints."""
from __future__ import annotations

import http.client, json, sqlite3, sys, tempfile, threading, time, unittest  # noqa: E401
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from code_mower import worker, worker_drain
from code_mower.github_app import GitHubAppClient, GitHubAppConfig, InstallationTokenProvider, RawHttpResponse, Reconciler, RepositoryAllowlist, cli, compute_webhook_signature, get_profile, worker_api
from code_mower.github_app.audit_dispatch import AuditDispatchKey
from code_mower.github_app.state_store import GateStateStore, GateStateStoreError, GateStateStoreValidationError, WorkerDrainConflictError

REPO, SHA_A, DIGEST = "acme/widget", "a" * 40, "c" * 64
TOKEN_FIXTURE = "worker-drain-test-token"


def _make_reconciler(*, check_runs: list[dict[str, Any]] | None = None) -> Reconciler:
    cfg = GitHubAppConfig(app_id="123", installation_id=456, private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist((REPO,)), profile=get_profile("active_pr_ops"), app_slug="code-mower-gate", allow_checks_write=True)

    def _api(method: str, url: str, _h: Any, body: bytes | None, _t: float) -> RawHttpResponse:
        if method == "POST" and url.endswith("/check-runs"):
            if check_runs is not None: check_runs.append(json.loads((body or b"{}").decode("utf-8")))  # noqa: E701
            return RawHttpResponse(201, {}, b'{"id": 1}')
        if method == "GET" and "/check-runs" in url:
            matched = [{"app": {"slug": "code-mower-gate"}, **r} for r in (check_runs or ()) if f"/commits/{r['head_sha']}/check-runs" in url]
            return RawHttpResponse(200, {}, json.dumps({"total_count": len(matched), "check_runs": matched}).encode())
        return RawHttpResponse(200, {}, b"{}")

    auth_body = json.dumps({"token": "ghs_t", "expires_at": "2099-01-01T00:00:00Z", "permissions": {"metadata": "read", "pull_requests": "write", "issues": "write", "statuses": "write", "checks": "write"}}).encode()
    return Reconciler(GitHubAppClient(InstallationTokenProvider(cfg, transport=lambda *_a: RawHttpResponse(201, {}, auth_body), signer=lambda _d: b"sig"), transport=_api, allow_checks_write=True), webhook_secret="webhook-secret", trusted_audit_app_slugs=("code-mower-gate",))


class WorkerDrainStateStoreTests(unittest.TestCase):
    def test_durable_drain_state_in_flight_counting_and_validation(self) -> None:
        now = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "gate.db"
            with GateStateStore(db_path, lease_ttl_seconds=60.0, clock=lambda: now[0]) as store:
                store.enqueue_job(AuditDispatchKey(REPO, 1, SHA_A, "codex"), now=1000.0)
                store.enqueue_job(AuditDispatchKey(REPO, 2, SHA_A, "codex"), now=1001.0)
                j1 = store.claim_job("w-1", ["codex"], lease_ttl_seconds=50.0, now=1002.0)
                j2 = store.claim_job("w-2", ["codex"], lease_ttl_seconds=20.0, now=1002.0)
                assert j1 is not None and j2 is not None
                self.assertEqual((store.count_in_flight_jobs(now=1010.0), store.count_in_flight_jobs("w-1", now=1010.0), store.count_in_flight_jobs("w-2", now=1010.0), store.count_in_flight_jobs("*", now=1010.0)), (2, 1, 1, 2))
                # At exact expiry boundary (1022.0 == 1002.0 + 20.0), j2 is no longer in-flight.
                self.assertEqual((store.count_in_flight_jobs(now=1022.0), store.count_in_flight_jobs("w-2", now=1022.0), store.count_in_flight_jobs("w-1", now=1022.0)), (1, 0, 1))
                # Per-worker drain blocks w-1 but not w-2; fleet drained stays False until global "*" drain.
                d1 = store.set_worker_drain("w-1", draining=True, reason="upgrade v3.1.0", requested_by="ops", now=1025.0)
                self.assertEqual((d1["worker_id"], d1["draining"], d1["in_flight_jobs"], d1["drained"]), ("w-1", True, 1, False))
                self.assertEqual((store.is_worker_draining("w-1"), store.is_worker_draining("w-2"), store.is_worker_draining("*")), (True, False, False))
                store.enqueue_job(AuditDispatchKey(REPO, 3, SHA_A, "claude"), now=1026.0)
                self.assertIsNone(store.claim_job("w-1", ["claude"], now=1027.0))
                j3 = store.claim_job("w-2", ["claude"], now=1027.0)
                assert j3 is not None and j3["pr_number"] == 3
                # Global drain persists and overrides per-worker resume until "*" is resumed.
                dg = store.set_worker_drain("*", draining=True, reason="fleet rollout", requested_by="cli", now=1030.0)
                self.assertEqual((dg["worker_id"], dg["draining"], dg["in_flight_jobs"], dg["drained"]), ("*", True, 2, False))
                self.assertTrue(store.is_worker_draining("w-2"))
                self.assertEqual([d["worker_id"] for d in store.list_draining_workers()], ["*", "w-1"])
                self.assertTrue(store.set_worker_drain("w-1", draining=False, now=1031.0)["draining"])
                self.assertEqual([d["worker_id"] for d in store.list_draining_workers()], ["*"])
                # Strict worker_id, draining, and reason validation.
                for bad_id in ("", " ", " w-1", "w-1 ", "../w1", "w1..w2", "w1/a", "w1;drop", "w1\nx", "**", "*w1", "a" * 129, 123, None):
                    with self.assertRaises(GateStateStoreValidationError): store.set_worker_drain(bad_id, draining=True)  # type: ignore[arg-type]  # noqa: E701
                for bad_claim_id in ("*", "../w1", "w1/foo"):
                    with self.assertRaises(GateStateStoreValidationError): store.claim_job(bad_claim_id, ["codex"])  # noqa: E701
                high_entropy = "tok_" + "".join(chr(65 + (i * 7) % 26) + chr(97 + (i * 11) % 26) + str((i * 3) % 10) for i in range(12))
                for bad_reason in ("ghp_" + "A" * 36, high_entropy, "bad\nreason", " leading", "x" * 257, 123):
                    with self.assertRaises(GateStateStoreValidationError): store.set_worker_drain("*", draining=True, reason=bad_reason)  # type: ignore[arg-type]  # noqa: E701
                with self.assertRaises(GateStateStoreValidationError): store.set_worker_drain("*", draining=True, requested_by=high_entropy)  # noqa: E701
                with self.assertRaises(GateStateStoreValidationError): store.set_worker_drain("*", draining="yes")  # type: ignore[arg-type]  # noqa: E701
            with GateStateStore(db_path, lease_ttl_seconds=60.0, clock=lambda: now[0]) as reopened:
                self.assertTrue(reopened.is_worker_draining("w-2"))
                self.assertEqual(reopened.list_draining_workers()[0]["reason"], "fleet rollout")
                resumed = reopened.set_worker_drain("*", draining=False, now=1040.0)
                self.assertEqual((resumed["worker_id"], resumed["draining"], reopened.is_worker_draining("w-2"), reopened.list_draining_workers()), ("*", False, False, []))

    def test_v1_migration_and_drained_long_poll_pacing_plus_resume_wakeup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            with GateStateStore(db_path) as store:
                store._conn_or_raise().execute("DROP TABLE worker_drain_state")
            with GateStateStore(db_path) as migrated:
                self.assertFalse(migrated.is_worker_draining("w-1"))
                self.assertTrue(migrated.set_worker_drain("w-1", draining=True)["drained"])
        # Drained worker with wait_seconds > 0 honors long-poll pacing (no hot loop) and wakes immediately on resume.
        with GateStateStore(":memory:") as store:
            store.enqueue_job(AuditDispatchKey(REPO, 7, SHA_A, "codex"))
            store.set_worker_drain("w-poll", draining=True, reason="maintenance")
            t0 = time.monotonic()
            res_pace = store.wait_for_job_with_status("w-poll", ["codex"], timeout_seconds=0.15)
            self.assertEqual(res_pace, (None, True, 0))
            self.assertGreaterEqual(time.monotonic() - t0, 0.12)
            out: list[tuple[Any, bool, int]] = []
            t1 = time.monotonic()
            t = threading.Thread(target=lambda: out.append(store.wait_for_job_with_status("w-poll", ["codex"], timeout_seconds=5.0)))
            t.start()
            time.sleep(0.05)
            self.assertTrue(t.is_alive())
            store.set_worker_drain("w-poll", draining=False)
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive())
            self.assertLess(time.monotonic() - t1, 1.5)
            self.assertEqual((out[0][1], out[0][0]["pr_number"]), (False, 7))

    def test_cas_drain_and_resume_atomicity_and_validation(self) -> None:
        with GateStateStore(":memory:") as store:
            store.set_worker_drain("w-1", draining=True, reason="r1", requested_by="u1", if_not_draining=True, now=10.0)
            # Per-worker CAS allows disjoint worker, blocks same worker and global "*".
            store.set_worker_drain("w-2", draining=True, reason="r2", requested_by="u2", if_not_draining=True, now=11.0)
            with self.assertRaises(WorkerDrainConflictError) as ctx_w1:
                store.set_worker_drain("w-1", draining=True, reason="other", requested_by="u3", if_not_draining=True, now=12.0)
            self.assertEqual([r["worker_id"] for r in ctx_w1.exception.draining_workers], ["w-1"])
            self.assertEqual(ctx_w1.exception.detail["draining_workers"][0]["reason"], "r1")
            with self.assertRaises(WorkerDrainConflictError) as ctx_g:
                store.set_worker_drain("*", draining=True, reason="global", requested_by="u3", if_not_draining=True, now=12.0)
            self.assertEqual([r["worker_id"] for r in ctx_g.exception.draining_workers], ["w-1", "w-2"])
            # Ownership-checked resume rejects mismatch / missing row and leaves rows intact.
            for kw in ({"expected_reason": "wrong"}, {"expected_requested_by": "wrong"}, {"expected_reason": "r1", "expected_requested_by": "wrong"}):
                with self.assertRaises(WorkerDrainConflictError):
                    store.set_worker_drain("w-1", draining=False, **kw)
            self.assertEqual([r["worker_id"] for r in store.list_draining_workers()], ["w-1", "w-2"])
            with self.assertRaises(WorkerDrainConflictError):
                store.set_worker_drain("*", draining=False, expected_reason="r1")
            store.set_worker_drain("w-1", draining=False, expected_reason="r1", expected_requested_by="u1")
            store.set_worker_drain("w-2", draining=False, expected_reason="r2")
            self.assertEqual(store.list_draining_workers(), [])
            # Global drain blocks per-worker CAS and per-worker CAS resume must not delete "*".
            store.set_worker_drain("*", draining=True, reason="", requested_by="ops", if_not_draining=True, now=20.0)
            with self.assertRaises(WorkerDrainConflictError) as ctx_sub:
                store.set_worker_drain("w-1", draining=True, reason="sub", requested_by="ops", if_not_draining=True)
            self.assertEqual([r["worker_id"] for r in ctx_sub.exception.draining_workers], ["*"])
            with self.assertRaises(WorkerDrainConflictError):
                store.set_worker_drain("w-1", draining=False, expected_requested_by="ops")
            store.set_worker_drain("*", draining=False, expected_reason="", expected_requested_by="ops")
            self.assertEqual(store.list_draining_workers(), [])
            # ABA race: identical reason/requested_by/now gets a fresh drain_token & drain_id; stale token fails closed.
            d_a = store.set_worker_drain("*", draining=True, reason="same", requested_by="ops", if_not_draining=True, now=50.0)
            tok_a, id_a = d_a["drain_token"], d_a["drain_id"]
            self.assertEqual((len(tok_a), len(id_a), id_a != tok_a), (32, 16, True))
            listed_a = store.list_draining_workers()[0]
            self.assertEqual((listed_a["drain_id"], "drain_token" in listed_a), (id_a, False))
            store.set_worker_drain("*", draining=False, expected_drain_token=tok_a)
            d_b = store.set_worker_drain("*", draining=True, reason="same", requested_by="ops", if_not_draining=True, now=50.0)
            tok_b, id_b = d_b["drain_token"], d_b["drain_id"]
            self.assertTrue(tok_a != tok_b and id_a != id_b)
            with self.assertRaises(WorkerDrainConflictError):
                store.set_worker_drain("*", draining=False, expected_reason="same", expected_requested_by="ops", expected_drain_token=tok_a)
            self.assertTrue(store.is_worker_draining("*"))
            # In-place overwrite also rotates drain_token, invalidating tok_b.
            tok_c = store.set_worker_drain("*", draining=True, reason="same", requested_by="ops", now=50.0)["drain_token"]
            self.assertNotEqual(tok_b, tok_c)
            with self.assertRaises(WorkerDrainConflictError):
                store.set_worker_drain("*", draining=False, expected_drain_token=tok_b)
            store.set_worker_drain("*", draining=False, expected_reason="same", expected_requested_by="ops", expected_drain_token=tok_c)
            self.assertEqual(store.list_draining_workers(), [])
            # Strict validation for CAS flags & expected_* fields.
            secret = "ghp_" + "A" * 36
            for call_kw in (
                {"draining": True, "if_not_draining": "yes"}, {"draining": True, "if_not_draining": 1}, {"draining": False, "if_not_draining": True},
                {"draining": True, "expected_reason": "r1"}, {"draining": True, "expected_requested_by": "u1"}, {"draining": True, "expected_drain_token": "tok1"},
                {"draining": False, "expected_reason": 123}, {"draining": False, "expected_reason": "bad\nline"}, {"draining": False, "expected_reason": "x" * 257},
                {"draining": False, "expected_reason": secret}, {"draining": False, "expected_requested_by": 123}, {"draining": False, "expected_requested_by": "y" * 129},
                {"draining": False, "expected_requested_by": secret}, {"draining": False, "expected_drain_token": ""}, {"draining": False, "expected_drain_token": 123},
                {"draining": False, "expected_drain_token": "bad token"}, {"draining": False, "expected_drain_token": "z" * 129},
            ):
                with self.assertRaises(GateStateStoreValidationError):
                    store.set_worker_drain("*", **call_kw)  # type: ignore[arg-type]
        # Legacy v3.1.0 SQLite DB without drain_token migrates seamlessly; token-checked resume fails closed on empty-token row.
        with tempfile.TemporaryDirectory() as tmp:
            legacy_path = Path(tmp) / "legacy_v310.db"
            with GateStateStore(legacy_path) as s_init:
                conn = s_init._conn_or_raise()
                conn.execute("DROP TABLE worker_drain_state")
                conn.execute("CREATE TABLE worker_drain_state (worker_id TEXT PRIMARY KEY, reason TEXT NOT NULL DEFAULT '', requested_at REAL NOT NULL, requested_by TEXT NOT NULL DEFAULT '')")
                conn.execute("INSERT INTO worker_drain_state (worker_id, reason, requested_at, requested_by) VALUES ('*', 'legacy', 100.0, 'ops')")
                conn.commit()
            with GateStateStore(legacy_path) as migrated:
                self.assertEqual(migrated.list_draining_workers()[0]["reason"], "legacy")
                with self.assertRaises(WorkerDrainConflictError):
                    migrated.set_worker_drain("*", draining=False, expected_drain_token="a" * 32)
                self.assertTrue(migrated.is_worker_draining("*"))
                migrated.set_worker_drain("*", draining=False, expected_reason="legacy")
                self.assertFalse(migrated.is_worker_draining("*"))
                # Legacy writer ON CONFLICT DO UPDATE (omitting drain_token) must clear stale token via SQLite trigger.
                tok_live = migrated.set_worker_drain("*", draining=True, reason="same", requested_by="ops", if_not_draining=True, now=101.0)["drain_token"]
                conn = migrated._conn_or_raise()
                conn.execute("INSERT INTO worker_drain_state (worker_id, reason, requested_at, requested_by) VALUES ('*', 'same', 101.0, 'ops') ON CONFLICT(worker_id) DO UPDATE SET reason=excluded.reason, requested_at=excluded.requested_at, requested_by=excluded.requested_by")
                conn.commit()
                with self.assertRaises(WorkerDrainConflictError):
                    migrated.set_worker_drain("*", draining=False, expected_drain_token=tok_live)
                self.assertTrue(migrated.is_worker_draining("*"))
        # Multi-connection BEGIN IMMEDIATE race: exactly one acquirer wins.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cas.db"
            with GateStateStore(db_path) as s1, GateStateStore(db_path) as s2:
                barrier, winners, conflicts = threading.Barrier(2), [], []
                def _acquire(st: GateStateStore, tag: str) -> None:
                    barrier.wait()
                    try:
                        st.set_worker_drain("*", draining=True, reason=tag, requested_by="cli", if_not_draining=True)
                        winners.append(tag)
                    except WorkerDrainConflictError:
                        conflicts.append(tag)
                threads = [threading.Thread(target=_acquire, args=(s1, "owner-1")), threading.Thread(target=_acquire, args=(s2, "owner-2"))]
                for t in threads: t.start()  # noqa: E701
                for t in threads: t.join(timeout=3.0)  # noqa: E701
                self.assertEqual((len(winners), len(conflicts)), (1, 1))
                self.assertEqual(s1.list_draining_workers()[0]["reason"], winners[0])


class WorkerDrainHttpTests(unittest.TestCase):
    def _start_server(self, rec: Reconciler, store: GateStateStore | None, *, worker_token: str | None = TOKEN_FIXTURE, **kwargs: Any) -> int:
        srv = cli.create_webhook_http_server(rec, host="127.0.0.1", port=0, state_store=store, worker_token=worker_token, **kwargs)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), t.join(timeout=3)))
        return int(srv.server_address[1])

    def _req(self, port: int, method: str, path: str, body: dict[str, Any] | bytes | None = None, *, bearer: str | None = None, sign: str | None = None) -> tuple[int, dict[str, Any], dict[str, str]]:
        hdrs: dict[str, str] = {}
        raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
        if method == "POST":
            hdrs["Content-Type"] = "application/json"
            if sign is not None: hdrs["X-Code-Mower-Signature-256"] = compute_webhook_signature(raw, sign)  # noqa: E701
        if bearer is not None: hdrs["Authorization"] = f"Bearer {bearer}"  # noqa: E701
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request(method, path, body=raw if method == "POST" else None, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8")), {k.lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()

    def test_auth_fail_closed_validation_and_store_errors(self) -> None:
        with GateStateStore(":memory:") as store:
            p_notok = self._start_server(_make_reconciler(), store, worker_token=None)
            p_nostore = self._start_server(_make_reconciler(), None, worker_token=TOKEN_FIXTURE)
            self.assertEqual((self._req(p_notok, "POST", "/worker/drain", {}, bearer=TOKEN_FIXTURE)[0], self._req(p_nostore, "POST", "/worker/resume", {}, bearer=TOKEN_FIXTURE)[0]), (404, 404))
            port = self._start_server(_make_reconciler(), store)
            # Bearer token required (HMAC-only without Bearer is rejected; prevents cross-endpoint signature replay).
            st_none, _, hdr_none = self._req(port, "POST", "/worker/drain", {})
            st_bad_b = self._req(port, "POST", "/worker/drain", {}, bearer="wrong")[0]
            st_hmac_only = self._req(port, "POST", "/worker/drain", {}, sign=TOKEN_FIXTURE)[0]
            st_hmac_resume = self._req(port, "POST", "/worker/resume", {}, sign=TOKEN_FIXTURE)[0]
            self.assertEqual((st_none, hdr_none.get("www-authenticate"), st_bad_b, st_hmac_only, st_hmac_resume), (401, "Bearer", 401, 401, 401))
            # Valid Bearer (with empty body or JSON) succeeds on drain & resume.
            self.assertEqual(self._req(port, "POST", "/worker/drain", None, bearer=TOKEN_FIXTURE)[0], 200)
            self.assertEqual(self._req(port, "POST", "/worker/resume", None, bearer=TOKEN_FIXTURE)[1], {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})
            self.assertEqual(self._req(port, "POST", "/worker/drain", {"worker_id": "w-1"}, bearer=TOKEN_FIXTURE)[1]["worker_id"], "w-1")
            for bad in (b"   ", b"\n\t", b"not-json", b"[]", b"\xff", {"extra": 1}, {"worker_id": None}, {"worker_id": "../bad"}, {"reason": None}):
                self.assertEqual(self._req(port, "POST", "/worker/drain", bad, bearer=TOKEN_FIXTURE)[0], 400)
            self.assertEqual(self._req(port, "POST", "/worker/resume", b"   ", bearer=TOKEN_FIXTURE)[0], 400)
            self.assertEqual(self._req(port, "POST", "/worker/resume", {"worker_id": "bad/id"}, bearer=TOKEN_FIXTURE)[0], 400)
            with mock.patch.object(store, "set_worker_drain", side_effect=sqlite3.OperationalError("locked")):
                self.assertEqual(self._req(port, "POST", "/worker/drain", {}, bearer=TOKEN_FIXTURE)[:2], (503, {"error": "state_store_unavailable", "retryable": True}))
            with mock.patch.object(store, "set_worker_drain", side_effect=GateStateStoreError("closed")):
                self.assertEqual(self._req(port, "POST", "/worker/resume", {}, bearer=TOKEN_FIXTURE)[0], 503)
            # Corrupt persisted repo_policies or worker_drain_state row fails closed with 503 on GET /worker/status.
            store._conn_or_raise().execute("INSERT INTO repo_policies (repo, policy_json, updated_at, updated_by) VALUES ('acme/widget', '{bad-json', 1.0, 'operator')")
            self.assertEqual(self._req(port, "GET", "/worker/status", bearer=TOKEN_FIXTURE)[:2], (503, {"error": "state_store_unavailable", "retryable": True}))
            store._conn_or_raise().execute("DELETE FROM repo_policies")
            store._conn_or_raise().execute("INSERT OR REPLACE INTO worker_drain_state (worker_id, reason, requested_at, requested_by) VALUES ('w-bad', 'ok', 'nan-ts', 'ops')")
            self.assertEqual(self._req(port, "GET", "/worker/status", bearer=TOKEN_FIXTURE)[:2], (503, {"error": "state_store_unavailable", "retryable": True}))

    def test_end_to_end_drain_lifecycle_status_and_worker_client_compat(self) -> None:
        checks: list[dict[str, Any]] = []
        rec = _make_reconciler(check_runs=checks)
        with GateStateStore(":memory:") as store:
            port = self._start_server(rec, store, on_audit_verdict=worker_api.wire_state_store(rec, store, None, trusted_lanes=("codex",)))
            client = worker.WorkerControlPlaneClient(f"http://127.0.0.1:{port}", TOKEN_FIXTURE, allow_insecure_localhost=True)
            store.record_worker_heartbeat("w-other", version="3.1.0", lanes=["codex"], host="mac-2")
            store.enqueue_job(AuditDispatchKey(REPO, 10, SHA_A, "codex"))
            store.enqueue_job(AuditDispatchKey(REPO, 11, SHA_A, "codex"))
            # Single-worker drain with 0 in-flight jobs must NOT mark whole fleet drained while w-other can still claim.
            self._req(port, "POST", "/worker/drain", {"worker_id": "w-mac-1", "reason": "single"}, bearer=TOKEN_FIXTURE)
            st_s0, s0, _ = self._req(port, "GET", "/worker/status", bearer=TOKEN_FIXTURE)
            self.assertEqual((st_s0, s0["draining"], s0["global_draining"], s0["drained"]), (200, True, False, False))
            self._req(port, "POST", "/worker/resume", {"worker_id": "w-mac-1"}, bearer=TOKEN_FIXTURE)
            # Claim Job 1 -> 1 in-flight job; global drain reports in_flight_jobs=1, drained=False.
            job1 = client.claim("w-mac-1", ["codex"], version="3.1.0", host="mac-1", active_jobs=0, wait_seconds=1)
            assert job1 is not None and job1["pr_number"] == 10
            st_d, d_body, _ = self._req(port, "POST", "/worker/drain", {"reason": "upgrade v3.1.0"}, bearer=TOKEN_FIXTURE)
            self.assertEqual((st_d, d_body["ok"], d_body["worker_id"], d_body["draining"], d_body["in_flight_jobs"], d_body["drained"]), (200, True, "*", True, 1, False))
            # Drained claim (wait_seconds=0) returns job=None + draining=True + in_flight_jobs=1; client.claim returns None cleanly.
            st_c, c_body, _ = self._req(port, "POST", "/worker/claim", {"worker_id": "w-mac-1", "version": "3.1.0", "lanes": ["codex"], "wait_seconds": 0.0}, sign=TOKEN_FIXTURE)
            self.assertEqual((st_c, c_body), (200, {"ok": True, "job": None, "draining": True, "in_flight_jobs": 1}))
            self.assertIsNone(client.claim("w-mac-1", ["codex"], version="3.1.0", host="mac-1", active_jobs=1, wait_seconds=0))
            # In-flight job still heartbeats & submits verdict; status flips drained False -> True on completion.
            self.assertEqual(client.heartbeat(job1["lease_token"], "w-mac-1", version="3.1.0", host="mac-1", active_jobs=1)["cancelled"], False)
            st_s1, s1, _ = self._req(port, "GET", "/worker/status", bearer=TOKEN_FIXTURE)
            w_by_id = {w["worker_id"]: w for w in s1["workers"]}
            self.assertEqual((st_s1, s1["draining"], s1["global_draining"], s1["in_flight_jobs"], s1["drained"], w_by_id["w-mac-1"]["draining"], w_by_id["w-mac-1"]["in_flight_jobs"], w_by_id["w-mac-1"]["drained"], w_by_id["w-other"]["drained"]), (200, True, True, 1, False, True, 1, False, True))
            self.assertEqual(client.submit_verdict({"lease_token": job1["lease_token"], "worker_id": "w-mac-1", "repo": REPO, "pr_number": 10, "head_sha": SHA_A, "lane": "codex", "verdict": "pass", "digest": DIGEST, "summary": "Clean", "findings_count": 0})["status"], "completed")
            st_s2, s2, _ = self._req(port, "GET", "/worker/status", bearer=TOKEN_FIXTURE)
            self.assertEqual((st_s2, s2["draining"], s2["global_draining"], s2["in_flight_jobs"], s2["drained"]), (200, True, True, 0, True))
            _, rz, _ = self._req(port, "GET", "/readyz")
            self.assertTrue("w-mac-1" not in json.dumps(rz) and "upgrade v3.1.0" not in json.dumps(rz))
            # Resume -> Job 2 can now be claimed.
            self.assertEqual(self._req(port, "POST", "/worker/resume", {}, bearer=TOKEN_FIXTURE)[:2], (200, {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0}))
            job2 = client.claim("w-mac-1", ["codex"], version="3.1.0", host="mac-1", active_jobs=0, wait_seconds=1)
            assert job2 is not None and job2["pr_number"] == 11

    def test_atomic_drain_vs_concurrent_claims_zero_toctou(self) -> None:
        with GateStateStore(":memory:") as store:
            for pr in range(1, 201):
                store.enqueue_job(AuditDispatchKey(REPO, pr, SHA_A, "codex"))
            claimed_counts, barrier, stop = [0, 0, 0, 0], threading.Barrier(5), threading.Event()

            def _claimer(idx: int, wid: str) -> None:
                barrier.wait()
                while not stop.is_set():
                    if store.claim_job(wid, ["codex"]) is not None:
                        claimed_counts[idx] += 1

            threads = [threading.Thread(target=_claimer, args=(i, f"w-{i}")) for i in range(4)]
            for t in threads: t.start()  # noqa: E701
            barrier.wait()
            res = store.set_worker_drain("*", draining=True, reason="race-check")
            # Enqueue an extra job AFTER drain while claimers are still running; it must stay queued.
            store.enqueue_job(AuditDispatchKey(REPO, 999, SHA_A, "codex"))
            time.sleep(0.04)
            stop.set()
            for t in threads: t.join(timeout=3.0)  # noqa: E701
            self.assertGreater(store.queue_summary()["counts"]["queued"], 0)
            self.assertEqual(store.count_in_flight_jobs(), res["in_flight_jobs"])
            self.assertEqual(sum(claimed_counts), res["in_flight_jobs"])

    def test_cas_drain_resume_http_409_validation_and_client_e2e(self) -> None:
        with GateStateStore(":memory:") as store:
            port = self._start_server(_make_reconciler(), store)
            url = f"http://127.0.0.1:{port}"
            first = worker_drain.drain_and_wait(url, TOKEN_FIXTURE, reason="fleet-1", requested_by="cli-a", if_not_draining=True, allow_insecure_localhost=True)
            self.assertEqual((first["drained"], len(first["drain_token"]), len(first["drain_id"]), first["drain_id"] != first["drain_token"]), (True, 32, 16, True))
            # GET /worker/status exposes public drain_id and never leaks drain_token; 409 never leaks drain_token.
            st_st, body_st, _ = self._req(port, "GET", "/worker/status", bearer=TOKEN_FIXTURE)
            self.assertEqual((st_st, body_st["draining_workers"][0]["drain_id"], first["drain_token"] in json.dumps(body_st), "drain_token" in json.dumps(body_st)), (200, first["drain_id"], False, False))
            st_c, body_c, _ = self._req(port, "POST", "/worker/drain", {"reason": "fleet-2", "requested_by": "cli-b", "if_not_draining": True}, bearer=TOKEN_FIXTURE)
            self.assertEqual((st_c, body_c["ok"], body_c["error"], body_c["draining_workers"][0]["reason"], first["drain_token"] in json.dumps(body_c)), (409, False, "drain_conflict", "fleet-1", False))
            with self.assertRaises(worker_drain.WorkerDrainConflictError) as ctx_d:
                worker_drain.drain_and_wait(url, TOKEN_FIXTURE, reason="fleet-2", requested_by="cli-b", if_not_draining=True, allow_insecure_localhost=True)
            self.assertEqual(ctx_d.exception.status_code, 409)
            with self.assertRaises(worker_drain.WorkerDrainConflictError) as ctx_r:
                worker_drain.request_worker_resume(url, TOKEN_FIXTURE, expected_reason="fleet-2", expected_requested_by="cli-a", allow_insecure_localhost=True)
            self.assertEqual(ctx_r.exception.status_code, 409)
            self.assertTrue(store.is_worker_draining("*"))
            resumed = worker_drain.request_worker_resume(url, TOKEN_FIXTURE, expected_reason="fleet-1", expected_requested_by="cli-a", expected_drain_token=first["drain_token"], allow_insecure_localhost=True)
            self.assertEqual((resumed["ok"], resumed["draining"]), (True, False))
            # ABA end-to-end: re-acquiring same reason/requested_by yields new token; stale token gets 409 and preserves active drain.
            second = worker_drain.drain_and_wait(url, TOKEN_FIXTURE, reason="fleet-1", requested_by="cli-a", if_not_draining=True, allow_insecure_localhost=True)
            self.assertNotEqual(first["drain_token"], second["drain_token"])
            with self.assertRaises(worker_drain.WorkerDrainConflictError):
                worker_drain.request_worker_resume(url, TOKEN_FIXTURE, expected_reason="fleet-1", expected_requested_by="cli-a", expected_drain_token=first["drain_token"], allow_insecure_localhost=True)
            self.assertTrue(store.is_worker_draining("*"))
            self.assertTrue(worker_drain.request_worker_resume(url, TOKEN_FIXTURE, expected_drain_token=second["drain_token"], allow_insecure_localhost=True)["ok"])
            with self.assertRaises(worker_drain.WorkerDrainConflictError):
                worker_drain.request_worker_resume(url, TOKEN_FIXTURE, expected_drain_token=second["drain_token"], allow_insecure_localhost=True)
            for path, bad in (
                ("/worker/drain", {"if_not_draining": None}), ("/worker/drain", {"if_not_draining": 1}), ("/worker/drain", {"if_not_draining": "true"}),
                ("/worker/resume", {"expected_reason": None}), ("/worker/resume", {"expected_reason": 123}),
                ("/worker/resume", {"expected_requested_by": None}), ("/worker/resume", {"expected_requested_by": "ghp_" + "A" * 36}),
                ("/worker/resume", {"expected_drain_token": None}), ("/worker/resume", {"expected_drain_token": ""}), ("/worker/resume", {"expected_drain_token": 123}),
            ):
                self.assertEqual(self._req(port, "POST", path, bad, bearer=TOKEN_FIXTURE)[0], 400)
            secret = "ghp_" + "A" * 36
            with mock.patch.object(store, "set_worker_drain", side_effect=WorkerDrainConflictError(f"bad {secret}", draining_workers=[])):
                st_s, body_s, _ = self._req(port, "POST", "/worker/drain", {"if_not_draining": True}, bearer=TOKEN_FIXTURE)
                self.assertEqual((st_s, body_s["message"], secret in json.dumps(body_s)), (409, "worker drain conflict", False))
            with mock.patch.object(store, "set_worker_drain", side_effect=WorkerDrainConflictError("conflict", draining_workers=[{"worker_id": "../bad", "reason": "ok", "requested_at": 1.0, "requested_by": "ops"}])):
                self.assertEqual(self._req(port, "POST", "/worker/drain", {"if_not_draining": True}, bearer=TOKEN_FIXTURE)[0], 503)


if __name__ == "__main__":
    unittest.main()
