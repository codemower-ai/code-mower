"""Integration tests for worker pool HTTP API, signed DB policy sync, and state-store wiring."""
from __future__ import annotations

import http.client, json, sys, tempfile, threading, time, unittest  # noqa: E401
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from code_mower import policy_spec, worker
from code_mower.github_app import GitHubAppClient, GitHubAppConfig, InstallationTokenProvider, RawHttpResponse, Reconciler, RepositoryAllowlist, cli, compute_webhook_signature, get_profile, policy_parity, worker_api
from code_mower.github_app.audit_dispatch import AuditDispatchKey
from code_mower.github_app.state_store import GateStateStore

REPO, OTHER_REPO, SHA_A, SHA_B, DIGEST = "acme/widget", "acme/unlisted", "a" * 40, "b" * 40, "c" * 64
TOKEN_FIXTURE, AUDIT_FIXTURE = "worker-test-hmac-val", "audit-legacy-hmac-val"

def _make_reconciler(*, check_runs: list | None = None, repo_modes: dict[str, str] | None = None, profile: str = "active_pr_ops", allow_policy_auto_read: bool = False) -> Reconciler:
    cfg = GitHubAppConfig(app_id="123", installation_id=456, private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist((REPO,)), profile=get_profile(profile), app_slug="code-mower-gate", allow_checks_write=(profile == "active_pr_ops"), allow_contents_read=(allow_policy_auto_read and profile == "active_pr_ops"))
    def _api(method: str, url: str, _h: Any, body: bytes | None, _t: float) -> RawHttpResponse:
        if method == "POST" and url.endswith("/check-runs"):
            if check_runs is not None: check_runs.append(json.loads((body or b"{}").decode()))  # noqa: E701
            return RawHttpResponse(201, {}, b'{"id": 1}')
        if method == "GET" and "/check-runs" in url:
            matched = [{"app": {"slug": "code-mower-gate"}, **r} for r in (check_runs or ()) if f"/commits/{r['head_sha']}/check-runs" in url]
            return RawHttpResponse(200, {}, json.dumps({"total_count": len(matched), "check_runs": matched}).encode())
        return RawHttpResponse(200, {}, b"{}")
    auth_body = json.dumps({"token": "ghs_t", "expires_at": "2099-01-01T00:00:00Z", "permissions": {"metadata": "read", "pull_requests": "write", "issues": "write", "statuses": "write", "checks": "write"}}).encode()
    return Reconciler(GitHubAppClient(InstallationTokenProvider(cfg, transport=lambda *_a: RawHttpResponse(201, {}, auth_body), signer=lambda _d: b"sig"), transport=_api, allow_checks_write=(profile == "active_pr_ops"), allow_policy_auto_read=allow_policy_auto_read, allow_private_policy_read=(allow_policy_auto_read and profile == "active_pr_ops")), webhook_secret="webhook-secret", repo_modes=repo_modes, trusted_audit_app_slugs=("code-mower-gate",))

class WorkerApiIntegrationTests(unittest.TestCase):
    def _start_server(self, rec: Reconciler, store: GateStateStore, **kwargs: Any) -> int:
        srv = cli.create_webhook_http_server(rec, host="127.0.0.1", port=0, state_store=store, worker_token=TOKEN_FIXTURE, **kwargs)
        t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()  # noqa: E702
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), t.join(timeout=3)))
        return int(srv.server_address[1])
    def _req(self, port: int, method: str, path: str, body: dict | bytes | None = None, *, sign: str | None = TOKEN_FIXTURE, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        hdrs, raw = dict(headers or {}), (b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")))
        if method == "POST":
            hdrs.setdefault("Content-Type", "application/json")
            if sign is not None and "X-Code-Mower-Signature-256" not in hdrs: hdrs["X-Code-Mower-Signature-256"] = compute_webhook_signature(raw, sign)  # noqa: E701
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try: conn.request(method, path, body=raw if method == "POST" else None, headers=hdrs); resp = conn.getresponse(); return resp.status, json.loads(resp.read().decode("utf-8"))  # noqa: E701,E702
        finally: conn.close()  # noqa: E701
    def test_claim_auth_long_poll_and_heartbeat_liveness(self) -> None:
        now = [1000.0]
        with GateStateStore(":memory:", clock=lambda: now[0]) as store:
            port, claim = self._start_server(_make_reconciler(), store), {"worker_id": "w1", "version": "2.2.0", "lanes": ["codex"], "host": "mac-1", "active_jobs": 0}
            self.assertEqual((self._req(port, "POST", "/worker/claim", claim, sign=None)[0], self._req(port, "POST", "/worker/claim", claim, sign="wrong")[0], self._req(port, "POST", "/worker/claim", claim | {"extra": 1})[0], self._req(port, "POST", "/worker/claim", claim)), (403, 403, 400, (200, {"ok": True, "job": None})))
            box: list[tuple[int, dict[str, Any]]] = []
            poller = threading.Thread(target=lambda: box.append(self._req(port, "POST", "/worker/claim", claim | {"wait_seconds": 3.0})))
            poller.start(); time.sleep(0.08); store.enqueue_job(AuditDispatchKey(REPO, 10, SHA_A, "codex")); poller.join(timeout=5)  # noqa: E702
            job = box[0][1]["job"]
            now[0] = 1050.0
            st, hb = self._req(port, "POST", "/worker/heartbeat", {"lease_token": job["lease_token"], "worker_id": "w1", "active_jobs": 1})
            w_seen = store.list_workers()[0]
            store.enqueue_job(AuditDispatchKey(REPO, 10, SHA_B, "codex"))
            st2, hb2 = self._req(port, "POST", "/worker/heartbeat", {"lease_token": job["lease_token"], "worker_id": "w1"})
            store.enqueue_job(AuditDispatchKey(OTHER_REPO, 9, SHA_A, "claude"))
            unlisted = self._req(port, "POST", "/worker/claim", claim | {"lanes": ["claude"]})[1]["job"]
            self.assertEqual((box[0][0], job["repo"], job["pr_number"], st, hb["ok"], hb["cancelled"], w_seen["last_seen_at"], w_seen["active_jobs"], st2, hb2["cancelled"], hb2["reason"], unlisted), (200, REPO, 10, 200, True, False, 1050.0, 1, 200, True, "superseded", None))
    def test_worker_client_heartbeat_wire_compatibility(self) -> None:
        with GateStateStore(":memory:") as store:
            port = self._start_server(_make_reconciler(), store)
            client = worker.WorkerControlPlaneClient(f"http://127.0.0.1:{port}", TOKEN_FIXTURE, allow_insecure_localhost=True)
            store.enqueue_job(AuditDispatchKey(REPO, 15, SHA_A, "codex"))
            job = client.claim("w-wire", ["codex"], version="2.2.0", host="mac-1", active_jobs=0, wait_seconds=1)
            self.assertIsNotNone(job)
            assert job is not None
            hb_no_lanes = client.heartbeat(job["lease_token"], "w-wire", version="2.2.0", host="mac-1", active_jobs=1)
            hb_with_lanes = client.heartbeat(job["lease_token"], "w-wire", version="2.2.0", host="mac-1", active_jobs=1, lanes=["codex", "claude"])
            store.enqueue_job(AuditDispatchKey(REPO, 15, SHA_B, "codex"))
            hb_superseded = client.heartbeat(job["lease_token"], "w-wire", version="2.2.0", host="mac-1", active_jobs=1, lanes=["codex", "claude"])
            bad_lanes_only = self._req(port, "POST", "/worker/heartbeat", {"lease_token": job["lease_token"], "worker_id": "w-wire", "lanes": ["codex"]})[0]
            bad_ver = self._req(port, "POST", "/worker/heartbeat", {"lease_token": job["lease_token"], "worker_id": "w-wire", "version": 123})[0]
            self.assertEqual((hb_no_lanes["ok"], hb_no_lanes["cancelled"], hb_with_lanes["ok"], hb_with_lanes["cancelled"], hb_superseded["cancelled"], hb_superseded["reason"], store.list_workers()[0]["lanes"], bad_lanes_only, bad_ver), (True, False, True, False, True, "superseded", ["codex", "claude"], 400, 400))
    def test_verdict_reservation_shadow_reconcile_and_secret_isolation(self) -> None:
        now, checks, tasks = [1000.0], [], []; rec = _make_reconciler(check_runs=checks)  # noqa: E702
        rec._dispatcher = mock.Mock(dispatch=mock.Mock(side_effect=lambda t: tasks.append(t) or mock.Mock(accepted=True)))
        with GateStateStore(":memory:", clock=lambda: now[0]) as store:
            port = self._start_server(rec, store, audit_verdict_secret=AUDIT_FIXTURE, on_audit_verdict=worker_api.wire_state_store(rec, store, None, trusted_lanes=("codex", "claude")))
            self.assertFalse(rec.audit_dispatcher.dispatch(worker_api.ReconciliationTask.create(repo=REPO, pr_number=11, head_sha=SHA_A, source="poll", lane="muse")).accepted)
            rec.audit_dispatcher.dispatch(worker_api.ReconciliationTask.create(repo=REPO, pr_number=11, head_sha=SHA_A, source="poll", lane="codex"))
            job1 = self._req(port, "POST", "/worker/claim", {"worker_id": "w1", "version": "2.2.0", "lanes": ["codex"]})[1]["job"]
            base_v = {"lease_token": job1["lease_token"], "worker_id": "w1", "repo": REPO, "pr_number": 11, "head_sha": SHA_A, "lane": "codex", "verdict": "pass", "digest": DIGEST, "summary": "All clean", "findings_count": 0}
            self.assertEqual((self._req(port, "POST", "/audit-verdicts", base_v, sign=AUDIT_FIXTURE)[0], self._req(port, "POST", "/audit-verdicts", base_v | {"pr_number": 99})[0], self._req(port, "POST", "/audit-verdicts", {"lease_token": job1["lease_token"], "worker_id": "w1", "infra_error": True, "error_code": "provider_timeout"}), self._req(port, "POST", "/audit-verdicts", {"lease_token": job1["lease_token"], "worker_id": "w1", "infra_error": True})[0]), (403, 400, (202, {"ok": True, "status": "requeued"}), 409))
            job2 = self._req(port, "POST", "/worker/claim", {"worker_id": "w2", "version": "2.2.0", "lanes": ["codex"]})[1]["job"]
            v2, dup_status, orig_pub = base_v | {"lease_token": job2["lease_token"], "worker_id": "w2"}, [], rec.client.create_audit_check_run
            def _ambiguous_timeout(*a: Any, **kw: Any) -> Any:
                dup_status.append(self._req(port, "POST", "/audit-verdicts", v2)[0]); orig_pub(*a, **kw); raise json.JSONDecodeError("truncated", "{", 1)  # noqa: E702
            with mock.patch.object(rec.client, "create_audit_check_run", side_effect=_ambiguous_timeout):
                st_amb = self._req(port, "POST", "/audit-verdicts", v2)
            st_amb_retry = self._req(port, "POST", "/audit-verdicts", v2)
            now[0] += 1000.0; reap_none = store.claim_job("w2", ["codex"])  # noqa: E702
            row_unc = store._conn_or_raise().execute("SELECT status, error_code FROM audit_jobs WHERE dispatch_id=?", (job2["dispatch_id"],)).fetchone()
            store.enqueue_job(AuditDispatchKey(REPO, 12, SHA_A, "claude"))
            job3 = self._req(port, "POST", "/worker/claim", {"worker_id": "w2", "version": "2.2.0", "lanes": ["claude"]})[1]["job"]
            rec._repo_modes[REPO] = "shadow"; st_sh, pl_sh = self._req(port, "POST", "/audit-verdicts", base_v | {"lease_token": job3["lease_token"], "worker_id": "w2", "pr_number": 12, "lane": "claude"})  # noqa: E702
            shadow_skip = rec.audit_dispatcher.dispatch(worker_api.ReconciliationTask.create(repo=REPO, pr_number=13, head_sha=SHA_A, source="poll", lane="codex")).accepted
            rec._repo_modes[REPO] = "active"; re_active = rec.audit_dispatcher.dispatch(worker_api.ReconciliationTask.create(repo=REPO, pr_number=12, head_sha=SHA_A, source="poll", lane="claude")).mode  # noqa: E702
            forced = rec.audit_dispatcher.dispatch(worker_api.ReconciliationTask.create(repo=REPO, pr_number=11, head_sha=SHA_A, source="poll", lane="codex"), force_retry=True).mode
            rec._dispatcher.dispatch.side_effect = RuntimeError("queue full")
            v5 = base_v | {"lease_token": self._req(port, "POST", "/worker/claim", {"worker_id": "w2", "version": "2.2.0", "lanes": ["codex"]})[1]["job"]["lease_token"], "worker_id": "w2"}
            with mock.patch.object(rec.client, "list_check_runs", side_effect=OSError("gh 502")): st_lkp = self._req(port, "POST", "/audit-verdicts", v5)  # noqa: E701
            st_ok, pl_ok = self._req(port, "POST", "/audit-verdicts", v5)
            v4 = base_v | {"lease_token": self._req(port, "POST", "/worker/claim", {"worker_id": "w2", "version": "2.2.0", "lanes": ["claude"]})[1]["job"]["lease_token"], "worker_id": "w2", "pr_number": 12, "lane": "claude"}
            with mock.patch.object(store, "complete_job", side_effect=worker_api.sqlite3.OperationalError("disk full")): st_db_err = self._req(port, "POST", "/audit-verdicts", v4)[0]  # noqa: E701
            self.assertEqual((dup_status, st_amb, st_amb_retry, reap_none, tuple(row_unc), st_lkp, st_ok, pl_ok["status"], len(checks), worker_api._has_matching_check_run(rec.client, REPO, checks[0], "code-mower-gate"), worker_api._has_matching_check_run(rec.client, REPO, checks[0] | {"details_url": "https://example.com/run/2"}, "code-mower-gate"), st_sh, pl_sh["status"], pl_sh["reason"], shadow_skip, re_active, forced, st_db_err, self._req(port, "POST", "/audit-verdicts", v4)[0]), ([409], (503, {"error": "audit_verdict_handler_failed", "retryable": False}), (409, {"ok": False, "status": "rejected", "reason": "lease_in_progress"}), None, ("failed", "publication_state_uncertain"), (503, {"error": "audit_verdict_handler_failed", "retryable": True}), 202, "completed", 2, True, False, 409, "superseded", "shadow_mode_blocked", False, "queued", "queued", 503, 409))
    def test_status_readyz_policy_store_and_cli_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            db_path, pol_file, rec = r / "state" / "gate.db", r / "policy.yml", _make_reconciler()
            pol_file.write_text(policy_spec.render_policy_yml("team", protected_paths=["billing/"], max_pr_lines=450), encoding="utf-8")
            with GateStateStore(db_path) as store:
                port = self._start_server(rec, store)
                store.record_worker_heartbeat("w1", version="2.2.0", lanes=["codex", "claude"], host="secret-host")
                store.enqueue_job(AuditDispatchKey(REPO, 20, SHA_A, "codex"))
                self.assertEqual((self._req(port, "GET", "/worker/status")[0], self._req(port, "GET", "/worker/status", headers={"Authorization": "Bearer wrong"})[0]), (401, 401))
                st_ws, ws = self._req(port, "GET", "/worker/status", headers={"Authorization": f"Bearer {TOKEN_FIXTURE}"})
                st_rz, rz = self._req(port, "GET", "/readyz")
                self.assertEqual((st_ws, ws["schema"], len(ws["workers"]), ws["queue"]["counts"]["queued"], st_rz, rz["worker_pool"]["online_workers"], rz["worker_pool"]["versions"], rz["policy_auto_read_enabled"], rz["worker_clone_tokens_enabled"]), (200, "code_mower.workerStatus.v1", 1, 1, 200, 1, ["2.2.0"], False, False))
                self.assertTrue(all(leak not in json.dumps(rz) for leak in (REPO, "secret-host", "w1", TOKEN_FIXTURE)))
                st_gone1, body_gone1 = self._req(port, "POST", "/policy-sync", {"repo": REPO, "projection": {}})
                st_gone2, body_gone2 = self._req(port, "POST", "/policy-sync", {"repo": REPO, "projection": {}}, sign=None)
                sig_ok = [compute_webhook_signature(b"{}", TOKEN_FIXTURE)]
                st_gone3, body_gone3 = worker_api.dispatch_worker_post("/policy-sync", sig_ok, b"{}", state_store=store, worker_token=TOKEN_FIXTURE, reconciler=rec)
                expected_404 = (404, {"error": "not_found"})
                self.assertEqual(((st_gone1, body_gone1), (st_gone2, body_gone2), (st_gone3, body_gone3)), (expected_404, expected_404, expected_404))
                default_pin = store.upsert_repo_policy(REPO, {"p2_round_limit": 4})
                self.assertEqual((default_pin["updated_by"], store.delete_repo_policy(REPO, auto_read_only=True)), ("operator", False))
                store.upsert_repo_policy(REPO, policy_parity.export_repo_policy_projection(pol_file.read_text(encoding="utf-8")), updated_by=f"github_api_auto_read:{rec._branch_tag('main')}")
            with GateStateStore(db_path) as reopened, GateStateStore(db_path) as peer_conn:
                rec2, shadow_rec = _make_reconciler(allow_policy_auto_read=True), _make_reconciler(profile="shadow")
                worker_api.wire_state_store(rec2, reopened, None); worker_api.wire_state_store(shadow_rec, reopened, None)  # noqa: E702
                j = reopened.claim_job("w1", ["codex"], now=100.0)
                r1, r2 = reopened.reserve_lease_for_completion(j["lease_token"], "w1", now=100.0), peer_conn.reserve_lease_for_completion(j["lease_token"], "w1", now=100.0)
                hb_ext, r3 = reopened.heartbeat_job(j["lease_token"], "w1", now=150.0), peer_conn.reserve_lease_for_completion(j["lease_token"], "w1", now=200.0)
                not_requeued, row_err = reopened.claim_job("w2", ["codex"], now=300.0), reopened._conn_or_raise().execute("SELECT status, error_code FROM audit_jobs WHERE dispatch_id=?", (j["dispatch_id"],)).fetchone()
                self.assertEqual((rec2.get_repo_policy(REPO).max_pr_lines, REPO in rec2._pinned_policy_repos, shadow_rec.get_repo_policy(REPO), rec2.audit_dispatcher is not None, shadow_rec.audit_dispatcher, r1["ok"], r2["ok"], r2["reason"], hb_ext["ok"], r3["reason"], not_requeued, row_err["status"], row_err["error_code"]), (450, False, None, True, None, True, False, "lease_in_progress", True, "lease_in_progress", None, "failed", "publication_state_uncertain"))

    def test_blocked_verdict_forwards_findings_and_check_run_text_idempotency(self) -> None:
        checks: list[dict[str, Any]] = []
        rec = _make_reconciler(check_runs=checks)
        with GateStateStore(":memory:") as store:
            port = self._start_server(rec, store, on_audit_verdict=worker_api.wire_state_store(rec, store, None, trusted_lanes=("codex",)))
            store.enqueue_job(AuditDispatchKey(REPO, 30, SHA_A, "codex"))
            job = self._req(port, "POST", "/worker/claim", {"worker_id": "w-f", "version": "2.3.0", "lanes": ["codex"]})[1]["job"]
            finding = {"finding_id": "F1", "severity": "P1", "file": "src/app.py", "line": 12, "title": "Null dereference on empty body", "fix_hint": "Guard against None before decoding"}
            bad_v = {"lease_token": job["lease_token"], "worker_id": "w-f", "repo": REPO, "pr_number": 30, "head_sha": SHA_A, "lane": "codex", "verdict": "blocked", "digest": DIGEST, "summary": "Blocked with findings", "findings": [{**finding, "fix_hint": "Bearer " + "x" * 20}]}
            self.assertEqual(self._req(port, "POST", "/audit-verdicts", bad_v), (400, {"error": "invalid_audit_verdict"}))
            self.assertEqual(checks, [])
            # Pre-seed a legacy blocked check run lacking output.text; idempotency must NOT treat it as matching.
            legacy = {"name": "code-mower/audit/codex", "head_sha": SHA_A, "status": "completed", "conclusion": "failure", "output": {"title": "PR #30 codex audit - blocked", "summary": f"PR #30 codex audit - blocked. Digest: {DIGEST}\n\nBlocked with findings", "text": None}}
            checks.append(legacy)
            blocked_v = {"lease_token": job["lease_token"], "worker_id": "w-f", "repo": REPO, "pr_number": 30, "head_sha": SHA_A, "lane": "codex", "verdict": "blocked", "digest": DIGEST, "summary": "Blocked with findings", "findings": [finding], "findings_truncated": True}
            st, body = self._req(port, "POST", "/audit-verdicts", blocked_v)
            self.assertEqual((st, body["ok"], body["status"], len(checks)), (202, True, "completed", 2))
            posted = checks[-1]
            self.assertIn("| F1 | P1 | `src/app.py` | 12 | Null dereference on empty body | Guard against None before decoding |", posted["output"]["text"])
            self.assertIn("Showing 1 of 1+ findings (truncated).", posted["output"]["text"])
            self.assertEqual(posted["output"]["annotations"], [{"path": "src/app.py", "start_line": 12, "end_line": 12, "annotation_level": "failure", "title": "[P1] F1", "message": "Null dereference on empty body\nFix hint: Guard against None before decoding"}])
            self.assertTrue(worker_api._has_matching_check_run(rec.client, REPO, posted, "code-mower-gate"))
            self.assertFalse(worker_api._has_matching_check_run(rec.client, REPO, posted | {"output": {**posted["output"], "text": "different"}}, "code-mower-gate"))
            row = store._conn_or_raise().execute("SELECT status, verdict, findings_count FROM audit_jobs WHERE dispatch_id=?", (job["dispatch_id"],)).fetchone()
            self.assertEqual(tuple(row), ("completed", "blocked", None))
            # Truncated verdicts with severity_counts must never persist truncated slice length or contradictory/inconsistent totals (#1616).
            for pr_num, extra_fields, expected_persisted in (
                (31, {"severity_counts": {"P0": 1, "P1": 1, "P2": 10, "P3": 0}}, 12),
                (32, {"severity_counts": {"P0": 0, "P1": 1, "P2": 0, "P3": 0}}, None),
                (33, {"findings_count": 1, "severity_counts": {"P0": 1, "P1": 1, "P2": 10, "P3": 0}}, None),
                (34, {"findings_count": 5, "severity_counts": {"P0": 1, "P1": 1, "P2": 10, "P3": 0}}, None),
                (35, {"findings_count": 12, "severity_counts": {"P0": 1, "P1": 1, "P2": 10, "P3": 0}}, 12),
                (36, {"findings_count": 13, "severity_counts": {"P0": 1, "P1": 1, "P2": 10, "P3": 0}}, None),
                (37, {"severity_counts": {"P0": 600_000, "P1": 600_000, "P2": 0, "P3": 0}}, None),
                (38, {"severity_counts": {"P0": 1, "P1": 0, "P2": 11, "P3": 0}}, None),
                (39, {"findings_count": 12, "severity_counts": {"P0": 1, "P1": 0, "P2": 11, "P3": 0}}, None),
                (40, {"findings_truncated": False, "findings_count": 12, "severity_counts": {"P0": 1, "P1": 1, "P2": 10, "P3": 0}}, 12),
                (41, {"findings_truncated": False, "severity_counts": {"P0": 1, "P1": 1, "P2": 10, "P3": 0}}, 12),
            ):
                store.enqueue_job(AuditDispatchKey(REPO, pr_num, SHA_A, "codex"))
                _, cj = self._req(port, "POST", "/worker/claim", {"worker_id": "w-f", "version": "2.2.0", "lanes": ["codex"]})
                tv = {"lease_token": cj["job"]["lease_token"], "worker_id": "w-f", "repo": REPO, "pr_number": pr_num, "head_sha": SHA_A, "lane": "codex", "verdict": "blocked", "digest": DIGEST, "summary": "Blocked with findings", "findings": [finding], "findings_truncated": True, **extra_fields}
                st_tv, _ = self._req(port, "POST", "/audit-verdicts", tv)
                row_tv = store._conn_or_raise().execute("SELECT findings_count FROM audit_jobs WHERE dispatch_id=?", (cj["job"]["dispatch_id"],)).fetchone()
                self.assertEqual((st_tv, row_tv[0]), (202, expected_persisted), pr_num)

    def test_mint_worker_clone_token_contract_and_claim_wiring(self) -> None:
        import socket
        from code_mower.github_app.auth import DEFAULT_CLONE_TOKEN_TIMEOUT_SECONDS, GitHubAppAuthError, GitHubAppRateLimitError, _connect_tcp_deadline, _read_bounded_deadline, default_http_transport
        def _tok_resp(tok: str = "ghs_ok", perms: dict[str, str] | None = None, sel: str = "selected", repos: list[dict[str, str]] | None = None) -> RawHttpResponse:
            body: dict[str, Any] = {"token": tok, "expires_at": "2099-01-01T00:00:00Z", "repository_selection": sel, "permissions": perms or {"contents": "read", "pull_requests": "read", "metadata": "read"}}
            if repos is not None: body["repositories"] = repos  # noqa: E701
            return RawHttpResponse(201, {}, json.dumps(body).encode())
        for bad_prof in ("shadow", "active"):
            with self.assertRaises(GitHubAppAuthError): GitHubAppConfig(app_id="123", installation_id=456, private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist((REPO,)), profile=get_profile(bad_prof), allow_worker_clone_tokens=True)  # noqa: E701
        disabled_prov = InstallationTokenProvider(GitHubAppConfig(app_id="123", installation_id=456, private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist((REPO,)), profile=get_profile("active_pr_ops")), transport=lambda *_a: (_ for _ in ()).throw(AssertionError("must not call transport")), signer=lambda _d: b"sig")
        with self.assertRaisesRegex(GitHubAppAuthError, "not enabled"): disabled_prov.mint_worker_clone_token(REPO)  # noqa: E701
        now, calls, mode, signer_calls = [1000.0], [], ["ok"], [0]
        cfg = GitHubAppConfig(app_id="123", private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist((REPO, "other/lib")), profile=get_profile("active_pr_ops"), app_slug="code-mower-gate", allow_checks_write=True, allow_worker_clone_tokens=True, repo_installations={REPO: 456, "other/lib": 789})
        def _auth_transport(method: str, url: str, _h: Any, body: bytes | None, timeout: float) -> RawHttpResponse:
            calls.append((method, url, json.loads((body or b"{}").decode("utf-8")), timeout))
            m = mode[0]
            if m == "422": return RawHttpResponse(422, {}, b'{"message":"contents not granted"}')  # noqa: E701
            if m == "429": return RawHttpResponse(429, {"Retry-After": "30"}, b'{"message":"rate limit"}')  # noqa: E701
            if m == "write": return _tok_resp("ghs_w", {"contents": "write", "pull_requests": "read"}, repos=[{"full_name": REPO}])  # noqa: E701
            if m == "extra": return _tok_resp("ghs_e", {"contents": "read", "pull_requests": "read", "issues": "read"}, repos=[{"full_name": REPO}])  # noqa: E701
            if m == "all_repos": return _tok_resp("ghs_a", sel="all", repos=[{"full_name": REPO}])  # noqa: E701
            if m == "missing_repos": return _tok_resp("ghs_m", repos=None)  # noqa: E701
            if m == "invalidate_midflight": provider.invalidate_repo_installation(REPO)  # noqa: E701
            if m == "ctrl": return _tok_resp("ghs_ctrl_tok", {"metadata": "read", "pull_requests": "write", "issues": "write", "statuses": "write", "checks": "write"})  # noqa: E701
            return _tok_resp(f"ghs_clone_{len(calls)}", repos=[{"full_name": REPO if "/456/" in url else "other/lib"}])
        provider = InstallationTokenProvider(cfg, transport=_auth_transport, signer=lambda _d: (signer_calls.__setitem__(0, signer_calls[0] + 1) or b"sig"), clock=lambda: now[0])
        t1, t2, t_other = provider.mint_worker_clone_token(REPO), provider.mint_worker_clone_token(REPO), provider.mint_worker_clone_token("other/lib")
        self.assertEqual((t1.token, t2.token, t_other.token, t1.installation_id, t_other.installation_id, provider.token_refresh_count, provider.health_snapshot()["installations"]["456"]["has_cached_token"], calls[0][2], calls[0][3], calls[2][1].endswith("/app/installations/789/access_tokens"), calls[2][2]["repositories"]), ("ghs_clone_1", "ghs_clone_2", "ghs_clone_3", 456, 789, 0, False, {"permissions": {"contents": "read", "pull_requests": "read"}, "repositories": ["widget"]}, DEFAULT_CLONE_TOKEN_TIMEOUT_SECONDS, True, ["lib"]))
        for bad_mode in ("422", "write", "extra", "all_repos", "missing_repos"):
            mode[0] = bad_mode
            with self.assertRaises(GitHubAppAuthError): provider.mint_worker_clone_token(REPO)  # noqa: E701
            self.assertEqual((provider.is_halted, provider.is_halted_for(repo=REPO)), (False, False))
        mode[0] = "invalidate_midflight"
        with self.assertRaises(GitHubAppAuthError): provider.mint_worker_clone_token(REPO)  # noqa: E701
        provider.register_repo_installation(REPO, 456); mode[0] = "429"  # noqa: E702
        with self.assertRaises(GitHubAppRateLimitError): provider.mint_worker_clone_token(REPO)  # noqa: E701
        c_before, s_before = len(calls), signer_calls[0]
        with self.assertRaises(GitHubAppRateLimitError): provider.mint_worker_clone_token(REPO)  # noqa: E701
        self.assertEqual((len(calls), signer_calls[0]), (c_before, s_before))
        mode[0] = "ctrl"; self.assertEqual(provider.get_token(repo=REPO).token, "ghs_ctrl_tok"); now[0] += 35.0  # noqa: E702
        disc_cfg = GitHubAppConfig(app_id="123", private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist((REPO,)), profile=get_profile("active_pr_ops"), allow_worker_clone_tokens=True)
        disc_prov = InstallationTokenProvider(disc_cfg, transport=lambda *_a: RawHttpResponse(404, {}, b"{}"), signer=lambda _d: b"sig")
        with self.assertRaises(GitHubAppAuthError): disc_prov.mint_worker_clone_token(REPO)  # noqa: E701
        self.assertEqual((disc_prov.is_halted, disc_prov.is_halted_for(repo=REPO)), (False, False))
        disc_timeouts, disc_clock, post_delay = [], [2000.0], [1.5]
        def _slow_disc(method: str, _u: str, _h: Any, _b: bytes | None, timeout: float) -> RawHttpResponse:
            disc_timeouts.append(timeout); disc_clock[0] += 3.0 if method == "GET" else post_delay[0]  # noqa: E702
            return RawHttpResponse(200, {}, b'{"id": 456}') if method == "GET" else _tok_resp("ghs_budget_ok", repos=[{"full_name": REPO}])
        self.assertEqual(InstallationTokenProvider(disc_cfg, transport=_slow_disc, signer=lambda _d: b"sig", clock=lambda: disc_clock[0]).mint_worker_clone_token(REPO).token, "ghs_budget_ok")
        self.assertEqual(disc_timeouts, [5.0, 2.0])
        post_delay[0] = 6.0; over_prov = InstallationTokenProvider(disc_cfg, transport=_slow_disc, signer=lambda _d: b"sig", clock=lambda: disc_clock[0])  # noqa: E702
        with self.assertRaisesRegex(GitHubAppAuthError, "timeout budget"): over_prov.mint_worker_clone_token(REPO)  # noqa: E701
        self.assertFalse(over_prov.is_halted)
        late_now, parsed_flag, orig_loads = [3000.0], [False], json.loads
        late_prov = InstallationTokenProvider(cfg, transport=lambda *_a: _tok_resp("ghs_too_late", repos=[{"full_name": REPO}]), signer=lambda _d: b"sig", clock=lambda: late_now[0])
        with mock.patch("code_mower.github_app.auth.json.loads", side_effect=lambda raw: (parsed_flag.__setitem__(0, True), late_now.__setitem__(0, 3006.0), orig_loads(raw))[2]), self.assertRaisesRegex(GitHubAppAuthError, "timeout budget"):
            late_prov.mint_worker_clone_token(REPO)
        self.assertTrue(parsed_flag[0])
        trickle_t, seen_so = [100.0], []
        class _TrickleStream:
            def __init__(self) -> None: self._c, self.fp = [b"abc", b"def"], type("_FP", (), {"raw": type("_R", (), {"_sock": type("_S", (), {"settimeout": staticmethod(seen_so.append)})()})()})()  # noqa: E704
            def read(self, _n: int) -> bytes: raise AssertionError("must prefer read1")  # noqa: E704
            def read1(self, _n: int) -> bytes: trickle_t[0] += 0.6; return self._c.pop(0) if self._c else b""  # noqa: E702, E704
        with self.assertRaisesRegex(GitHubAppAuthError, "timeout budget"): _read_bounded_deadline(_TrickleStream(), max_bytes=1024, deadline=101.0, monotonic=lambda: trickle_t[0])  # noqa: E701
        self.assertEqual([round(x, 2) for x in seen_so], [1.0, 0.4])
        srv, stop_hdr = socket.socket(socket.AF_INET, socket.SOCK_STREAM), threading.Event()
        srv.bind(("127.0.0.1", 0)); srv.listen(1); hdr_port = srv.getsockname()[1]  # noqa: E702
        def _trickle_headers() -> None:
            try:
                conn, _ = srv.accept()
                try:
                    conn.recv(4096)
                    for b in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"a" * 40 + b"\r\n\r\n":
                        if stop_hdr.is_set(): break  # noqa: E701
                        conn.sendall(bytes([b])); time.sleep(0.04)  # noqa: E702
                finally: conn.close()  # noqa: E701
            except OSError: pass  # noqa: E701
        hdr_t = threading.Thread(target=_trickle_headers, daemon=True); hdr_t.start(); t_hdr = time.monotonic()  # noqa: E702
        try:
            with self.assertRaises(GitHubAppAuthError): default_http_transport("GET", f"http://127.0.0.1:{hdr_port}/slow", {}, None, 0.18)  # noqa: E701
            self.assertLess(time.monotonic() - t_hdr, 1.5)
        finally: stop_hdr.set(); srv.close(); hdr_t.join(timeout=2.0)  # noqa: E701, E702
        tcp_t, tcp_attempts = [500.0], []
        class _SlowFailSock:
            def settimeout(self, t: float) -> None: tcp_attempts.append(round(t, 2))  # noqa: E704
            def connect(self, _sa: Any) -> None: tcp_t[0] += 0.6; raise OSError("refused")  # noqa: E702, E704
            def close(self) -> None: return None  # noqa: E704
        with mock.patch("code_mower.github_app.auth.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 1)), (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 2)), (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 3))]), mock.patch("code_mower.github_app.auth.socket.socket", side_effect=lambda *_a: _SlowFailSock()), self.assertRaises(TimeoutError):
            _connect_tcp_deadline("example.test", 443, 501.0, monotonic=lambda: tcp_t[0])
        self.assertEqual(tcp_attempts, [1.0, 0.4])
        dns_unblock, t_dns = threading.Event(), time.monotonic()
        try:
            with mock.patch("code_mower.github_app.auth.socket.getaddrinfo", side_effect=lambda *_a: (dns_unblock.wait(2.0), [])[1]), self.assertRaisesRegex(TimeoutError, "DNS resolution"):
                _connect_tcp_deadline("hung.example.test", 443, time.monotonic() + 0.05)
            self.assertLess(time.monotonic() - t_dns, 0.5)
        finally: dns_unblock.set()  # noqa: E701
        lock_prov, acq, rel = InstallationTokenProvider(cfg, transport=_auth_transport, signer=lambda _d: b"sig"), threading.Event(), threading.Event()
        holder = threading.Thread(target=lambda: (lock_prov._lock.acquire(), acq.set(), rel.wait(2.0), lock_prov._lock.release()), daemon=True)
        holder.start(); acq.wait(2.0); t0 = time.monotonic()  # noqa: E702
        try:
            with self.assertRaisesRegex(GitHubAppAuthError, "timeout budget"): lock_prov.mint_worker_clone_token(REPO, timeout_seconds=0.05)  # noqa: E701
            self.assertLess(time.monotonic() - t0, 0.5)
        finally: rel.set(); holder.join(timeout=2.0)  # noqa: E701, E702
        mode[0] = "ok"
        mk_rec = lambda p: Reconciler(GitHubAppClient(p, transport=lambda *_a: RawHttpResponse(200, {}, b"{}"), allow_checks_write=True), webhook_secret="webhook-secret", trusted_audit_app_slugs=("code-mower-gate",))  # noqa: E731
        rec, disabled_rec, over_rec = mk_rec(provider), mk_rec(disabled_prov), mk_rec(over_prov)
        with GateStateStore(":memory:") as store:
            raw_claim = json.dumps({"worker_id": "w-clone", "version": "2.3.0", "lanes": ["codex"]}).encode("utf-8")
            sig = [compute_webhook_signature(raw_claim, TOKEN_FIXTURE)]
            store.enqueue_job(AuditDispatchKey(REPO, 40, SHA_A, "codex"))
            st0, body0 = worker_api.dispatch_worker_post("/worker/claim", sig, raw_claim, state_store=store, worker_token=TOKEN_FIXTURE, reconciler=disabled_rec)
            store.enqueue_job(AuditDispatchKey(REPO, 44, SHA_A, "codex"))
            st_over, body_over = worker_api.dispatch_worker_post("/worker/claim", sig, raw_claim, state_store=store, worker_token=TOKEN_FIXTURE, reconciler=over_rec)
            self.assertEqual((st0, "clone_token" in body0["job"], "clone_token_error" in body0["job"], st_over, "clone_token" in body_over["job"], "clone_token_expires_at" in body_over["job"], body_over["job"]["clone_token_error"]), (200, False, False, 200, False, False, "clone_token_auth_unavailable"))
            port = self._start_server(rec, store)
            store.enqueue_job(AuditDispatchKey(REPO, 41, SHA_A, "codex"))
            st, body = self._req(port, "POST", "/worker/claim", {"worker_id": "w-clone", "version": "2.3.0", "lanes": ["codex"]})
            claimed = body["job"]
            self.assertEqual((st, claimed["clone_token"].startswith("ghs_clone_"), claimed["clone_token_expires_at"], "clone_token_error" in claimed), (200, True, "2099-01-01T00:00:00+00:00", False))
            self.assertNotIn(claimed["clone_token"], "\n".join(store._conn_or_raise().iterdump()))
            mode[0] = "422"; store.enqueue_job(AuditDispatchKey(REPO, 42, SHA_A, "codex"))  # noqa: E702
            st2, body2 = self._req(port, "POST", "/worker/claim", {"worker_id": "w-clone", "version": "2.3.0", "lanes": ["codex"]})
            self.assertEqual((st2, "clone_token" in body2["job"], body2["job"]["clone_token_error"], provider.is_halted), (200, False, "clone_token_scope_rejected", False))
            store.enqueue_job(AuditDispatchKey(REPO, 43, SHA_A, "codex"))
            st3, body3 = worker_api.dispatch_worker_post("/worker/claim", sig, raw_claim, state_store=store, worker_token=TOKEN_FIXTURE, reconciler=rec, mint_clone_token=lambda _r: (_ for _ in ()).throw(RuntimeError("secret-leak-token-xyz")))
            self.assertEqual((st3, "clone_token" in body3["job"], body3["job"]["clone_token_error"]), (200, False, "clone_token_unavailable"))
            self.assertNotIn("secret-leak-token-xyz", json.dumps(body3))
            # CLI env wiring into GitHubAppConfig enables minting + /readyz flags end-to-end.
            cli_env = {cli.ENV_APP_ID: "123", cli.ENV_INSTALLATION_ID: "456", cli.ENV_APP_SLUG: "code-mower-gate", cli.ENV_PRIVATE_KEY: "dummy-pem", cli.ENV_REPO_ALLOWLIST: REPO, cli.ENV_PROFILE: "active_pr_ops", cli.ENV_ALLOW_POLICY_AUTO_READ: "1", cli.ENV_ALLOW_WORKER_CLONE_TOKENS: "1"}
            cli_rec = cli._build_reconciler_from_args(cli.build_parser().parse_args(["serve"]), env=cli_env, webhook_secret="webhook-secret", state_store=store)
            cli_rec.client.token_provider._transport = lambda *_a: _tok_resp("ghs_cli_wired", repos=[{"full_name": REPO}])
            cli_rec.client.token_provider._signer = lambda _d: b"sig"
            port_cli = self._start_server(cli_rec, store)
            store.enqueue_job(AuditDispatchKey(REPO, 45, SHA_A, "codex"))
            st_cli, body_cli = self._req(port_cli, "POST", "/worker/claim", {"worker_id": "w-clone", "version": "2.3.0", "lanes": ["codex"]})
            st_rz_cli, rz_cli = self._req(port_cli, "GET", "/readyz")
            self.assertEqual((st_cli, body_cli["job"]["clone_token"], st_rz_cli, rz_cli["policy_auto_read_enabled"], rz_cli["worker_clone_tokens_enabled"]), (200, "ghs_cli_wired", 200, True, True))

    def test_worker_lane_health_defaults_updates_and_rejects_invalid(self) -> None:
        with GateStateStore(":memory:") as store:
            rec = _make_reconciler(profile="active_pr_ops")
            port = self._start_server(rec, store)
            self.assertEqual(self._req(port, "POST", "/worker/claim", {"worker_id": "w-legacy", "version": "3.7.0", "lanes": ["codex", "claude"]})[0], 200)
            self.assertEqual(self._req(port, "POST", "/worker/claim", {"worker_id": "w-new", "version": "3.8.0", "lanes": ["codex", "claude"], "lane_health": {"codex": "healthy", "claude": "unavailable"}})[0], 200)
            self.assertEqual(self._req(port, "POST", "/worker/claim", {"worker_id": "w-bad", "version": "3.8.0", "lanes": ["codex"], "lane_health": {"codex": "bogus"}})[0], 400)
            by_id = {w["worker_id"]: w for w in store.list_workers()}
            self.assertEqual(by_id["w-legacy"]["lane_health"], {"codex": "healthy", "claude": "healthy"})
            self.assertEqual(by_id["w-new"]["lane_health"], {"codex": "healthy", "claude": "unavailable"})
            with mock.patch.dict("os.environ", {"CODEX_CLI_PATH": sys.executable}, clear=False):
                self.assertEqual(worker._probe_lane_health(("codex",), {}, ambient_env={"PATH": ""}), {"codex": "unavailable"})
                self.assertEqual(worker._probe_lane_health(("codex",), {"CODEX_CLI_PATH": sys.executable}, ambient_env={"PATH": ""}), {"codex": "healthy"})
