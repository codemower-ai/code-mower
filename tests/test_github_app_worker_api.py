"""Integration tests for worker pool HTTP API, signed DB policy sync, and state-store wiring."""
from __future__ import annotations

import http.client, io, json, os, sys, tempfile, threading, time, unittest  # noqa: E401
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from code_mower import cli as root_cli, policy_spec
from code_mower.github_app import GitHubAppClient, GitHubAppConfig, InstallationTokenProvider, RawHttpResponse, Reconciler, RepositoryAllowlist, cli, compute_webhook_signature, get_profile, worker_api
from code_mower.github_app.audit_dispatch import AuditDispatchKey
from code_mower.github_app.state_store import GateStateStore

REPO, OTHER_REPO, SHA_A, SHA_B, DIGEST, TOKEN_FIXTURE = "acme/widget", "acme/unlisted", "a" * 40, "b" * 40, "c" * 64, "worker-test-hmac-val"

def _make_reconciler(*, check_runs: list | None = None, repo_modes: dict[str, str] | None = None) -> Reconciler:
    cfg = GitHubAppConfig(app_id="123", installation_id=456, private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist((REPO,)), profile=get_profile("active_pr_ops"), app_slug="code-mower-gate", allow_checks_write=True)
    def _api(method: str, url: str, _h: Any, body: bytes | None, _t: float) -> RawHttpResponse:
        if method == "POST" and url.endswith("/check-runs"):
            if check_runs is not None: check_runs.append(json.loads((body or b"{}").decode()))  # noqa: E701
            return RawHttpResponse(201, {}, b'{"id": 1}')
        return RawHttpResponse(200, {}, b"{}")
    auth_body = json.dumps({"token": "ghs_t", "expires_at": "2099-01-01T00:00:00Z", "permissions": {"metadata": "read", "pull_requests": "write", "issues": "write", "statuses": "write", "checks": "write"}}).encode()
    return Reconciler(GitHubAppClient(InstallationTokenProvider(cfg, transport=lambda *_a: RawHttpResponse(201, {}, auth_body), signer=lambda _d: b"sig"), transport=_api, allow_checks_write=True), webhook_secret="webhook-secret", repo_modes=repo_modes)

class WorkerApiIntegrationTests(unittest.TestCase):
    def _start_server(self, rec: Reconciler, store: GateStateStore, **kwargs: Any) -> int:
        srv = cli.create_webhook_http_server(rec, host="127.0.0.1", port=0, state_store=store, worker_token=TOKEN_FIXTURE, **kwargs)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), t.join(timeout=3)))
        return int(srv.server_address[1])

    def _req(self, port: int, method: str, path: str, body: dict | bytes | None = None, *, sign: str | None = TOKEN_FIXTURE, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        hdrs = dict(headers or {})
        raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
        if method == "POST":
            hdrs.setdefault("Content-Type", "application/json")
            if sign is not None and "X-Code-Mower-Signature-256" not in hdrs:
                hdrs["X-Code-Mower-Signature-256"] = compute_webhook_signature(raw, sign)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request(method, path, body=raw if method == "POST" else None, headers=hdrs)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    def test_claim_auth_long_poll_and_heartbeat_supersession(self) -> None:
        with GateStateStore(":memory:") as store:
            port, claim = self._start_server(_make_reconciler(), store), {"worker_id": "w1", "version": "2.2.0", "lanes": ["codex"], "host": "mac-1", "active_jobs": 0}
            self.assertEqual((self._req(port, "POST", "/worker/claim", claim, sign=None)[0], self._req(port, "POST", "/worker/claim", claim, sign="wrong")[0], self._req(port, "POST", "/worker/claim", claim | {"extra": 1})[0], self._req(port, "POST", "/worker/claim", claim)), (403, 403, 400, (200, {"ok": True, "job": None})))
            box: list[tuple[int, dict[str, Any]]] = []
            poller = threading.Thread(target=lambda: box.append(self._req(port, "POST", "/worker/claim", claim | {"wait_seconds": 3.0})))
            poller.start()
            time.sleep(0.08)
            store.enqueue_job(AuditDispatchKey(REPO, 10, SHA_A, "codex"))
            poller.join(timeout=5)
            job = box[0][1]["job"]
            st, hb = self._req(port, "POST", "/worker/heartbeat", {"lease_token": job["lease_token"], "worker_id": "w1", "version": "2.2.0", "lanes": ["codex"], "active_jobs": 1})
            store.enqueue_job(AuditDispatchKey(REPO, 10, SHA_B, "codex"))
            st2, hb2 = self._req(port, "POST", "/worker/heartbeat", {"lease_token": job["lease_token"], "worker_id": "w1"})
            store.enqueue_job(AuditDispatchKey(OTHER_REPO, 9, SHA_A, "claude"))
            unlisted = self._req(port, "POST", "/worker/claim", claim | {"lanes": ["claude"]})[1]["job"]
            self.assertEqual((box[0][0], job["repo"], job["pr_number"], job["head_sha"], job["lane"], st, hb["ok"], hb["cancelled"], st2, hb2["cancelled"], hb2["reason"], unlisted), (200, REPO, 10, SHA_A, "codex", 200, True, False, 200, True, "superseded", None))

    def test_verdict_ingestion_infra_error_supersession_and_callback(self) -> None:
        checks, tasks = [], []
        rec = _make_reconciler(check_runs=checks)
        rec._dispatcher = mock.Mock(dispatch=mock.Mock(side_effect=lambda t: tasks.append(t) or mock.Mock(accepted=True)))
        with GateStateStore(":memory:") as store:
            port = self._start_server(rec, store, on_audit_verdict=worker_api.wire_state_store(rec, store, None))
            rec.audit_dispatcher.dispatch(worker_api.ReconciliationTask.create(repo=REPO, pr_number=11, head_sha=SHA_A, source="poll", lane="codex"))
            job1 = self._req(port, "POST", "/worker/claim", {"worker_id": "w1", "version": "2.2.0", "lanes": ["codex"]})[1]["job"]
            base_v = {"lease_token": job1["lease_token"], "worker_id": "w1", "repo": REPO, "pr_number": 11, "head_sha": SHA_A, "lane": "codex", "verdict": "pass", "digest": DIGEST, "summary": "All clean", "findings_count": 0}
            self.assertEqual((self._req(port, "POST", "/audit-verdicts", base_v | {"pr_number": 99})[0], self._req(port, "POST", "/audit-verdicts", {"lease_token": job1["lease_token"], "worker_id": "w1", "infra_error": True, "error_code": "provider_timeout"}), self._req(port, "POST", "/audit-verdicts", {"lease_token": job1["lease_token"], "worker_id": "w1", "infra_error": True})[0]), (400, (202, {"ok": True, "status": "requeued"}), 409))
            job2 = self._req(port, "POST", "/worker/claim", {"worker_id": "w2", "version": "2.2.0", "lanes": ["codex"]})[1]["job"]
            v2 = base_v | {"lease_token": job2["lease_token"], "worker_id": "w2"}
            with mock.patch.object(rec.client, "create_audit_check_run", side_effect=OSError("transient")):
                self.assertEqual(self._req(port, "POST", "/audit-verdicts", v2)[0], 503)
            st_ok, pl_ok = self._req(port, "POST", "/audit-verdicts", v2)
            store.enqueue_job(AuditDispatchKey(REPO, 12, SHA_A, "claude"))
            job3 = self._req(port, "POST", "/worker/claim", {"worker_id": "w2", "version": "2.2.0", "lanes": ["claude"]})[1]["job"]
            store.enqueue_job(AuditDispatchKey(REPO, 12, SHA_B, "claude"))
            st_sup, pl_sup = self._req(port, "POST", "/audit-verdicts", base_v | {"lease_token": job3["lease_token"], "worker_id": "w2", "pr_number": 12, "lane": "claude"})
            shadow_checks, shadow_tasks = [], []
            shadow_rec = _make_reconciler(check_runs=shadow_checks, repo_modes={REPO: "shadow"})
            shadow_rec._dispatcher = mock.Mock(dispatch=mock.Mock(side_effect=lambda t: shadow_tasks.append(t) or mock.Mock(accepted=True)))
            worker_api.make_verdict_callback(shadow_rec)(worker_api.AuditVerdictPayload(REPO, 11, SHA_A, "codex", verdict="pass", digest=DIGEST, summary="Clean"))
            requeued = rec.audit_dispatcher.dispatch(worker_api.ReconciliationTask.create(repo=REPO, pr_number=12, head_sha=SHA_A, source="poll", lane="claude")).accepted
            forced = rec.audit_dispatcher.dispatch(worker_api.ReconciliationTask.create(repo=REPO, pr_number=11, head_sha=SHA_A, source="poll", lane="codex"), force_retry=True).mode
            self.assertEqual((st_ok, pl_ok["ok"], pl_ok["status"], len(checks), checks[0]["name"], len(tasks), tasks[0].pr_number, st_sup, pl_sup["status"], len(shadow_checks), len(shadow_tasks), requeued, forced), (202, True, "completed", 1, "code-mower/audit/codex", 1, 11, 409, "superseded", 0, 1, True, "queued"))

    def test_status_readyz_policy_sync_and_cli_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path, pol_file, rec = root / "state" / "gate.db", root / "policy.yml", _make_reconciler()
            pol_file.write_text(policy_spec.render_policy_yml("team", protected_paths=["billing/"], max_pr_lines=450), encoding="utf-8")
            with GateStateStore(db_path) as store:
                port = self._start_server(rec, store)
                store.record_worker_heartbeat("w1", version="2.2.0", lanes=["codex", "claude"], host="secret-host")
                store.enqueue_job(AuditDispatchKey(REPO, 20, SHA_A, "codex"))
                self.assertEqual((self._req(port, "GET", "/worker/status")[0], self._req(port, "GET", "/worker/status", headers={"Authorization": "Bearer wrong"})[0]), (401, 401))
                st_ws, ws = self._req(port, "GET", "/worker/status", headers={"Authorization": f"Bearer {TOKEN_FIXTURE}"})
                st_rz, rz = self._req(port, "GET", "/readyz")
                self.assertEqual((st_ws, ws["schema"], len(ws["workers"]), ws["queue"]["counts"]["queued"], st_rz, rz["worker_pool"]["online_workers"], rz["worker_pool"]["versions"]), (200, "code_mower.workerStatus.v1", 1, 1, 200, 1, ["2.2.0"]))
                self.assertTrue(all(leak not in json.dumps(rz) for leak in (REPO, "secret-host", "w1", TOKEN_FIXTURE)))
                self.assertEqual((self._req(port, "POST", "/policy-sync", {"repo": REPO, "projection": {}}, sign="bad")[0], self._req(port, "POST", "/policy-sync", {"repo": OTHER_REPO, "projection": {"p2_round_limit": 4}})[0], self._req(port, "POST", "/policy-sync", {"repo": REPO, "projection": {"bogus": 1}})[0]), (403, 403, 400))
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.dict(os.environ, {"CODE_MOWER_WORKER_TOKEN": TOKEN_FIXTURE, "CODE_MOWER_CONFIG_DIR": str(root / "cfg")}, clear=False), redirect_stdout(out), redirect_stderr(err):
                    rc = root_cli.main(["policy", "sync-cloud", "--repo", REPO, "--policy", str(pol_file), "--cloud-gate-url", f"http://127.0.0.1:{port}", "--apply", "--json"])
                res = json.loads(out.getvalue())
                self.assertEqual((rc, err.getvalue(), res["applied"], res["cloud_gate_response"]["ok"], rec.get_repo_policy(REPO).max_pr_lines, store.get_repo_policy(REPO)["policy"]["max_pr_lines"]), (0, "", True, True, 450, 450))
            with GateStateStore(db_path) as reopened:
                rec2 = _make_reconciler()
                worker_api.wire_state_store(rec2, reopened, None)
                port2 = self._start_server(rec2, reopened, policy_sync_token="admin-only-hmac")
                self.assertEqual((rec2.get_repo_policy(REPO).max_pr_lines, rec2.audit_dispatcher is not None, self._req(port2, "POST", "/policy-sync", {"repo": REPO, "projection": {"p2_round_limit": 3}}, sign=TOKEN_FIXTURE)[0], self._req(port2, "POST", "/policy-sync", {"repo": REPO, "projection": {"p2_round_limit": 3}}, sign="admin-only-hmac")[0]), (450, True, 403, 200))
