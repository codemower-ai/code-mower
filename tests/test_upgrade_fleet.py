"""Unit and live HTTP integration tests for `code-mower upgrade --fleet` (#1458)."""
from __future__ import annotations

import io, json, os, plistlib, subprocess, sys, tempfile, threading, time, unittest  # noqa: E401
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from code_mower import __version__, runners, self_update, upgrade, upgrade_fleet, worker, worker_service
from code_mower.github_app import GitHubAppClient, GitHubAppConfig, InstallationTokenProvider, RawHttpResponse, Reconciler, RepositoryAllowlist, cli, get_profile, worker_api
from code_mower.github_app.audit_dispatch import AuditDispatchKey
from code_mower.github_app.state_store import GateStateStore
REPO, SHA_A, DIGEST, TOKEN_FIXTURE, HOST_A, HOST_B = "acme/widget", "a" * 40, "c" * 64, "fleet-upgrade-test-token", "worker-a.example.internal", "ops@worker-b.example.internal"

def _cp(argv: list[str], rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]: return subprocess.CompletedProcess(argv, rc, stdout=out, stderr=err)  # noqa: E704
def _status_json(url: str, *, wid: str = "w-1", ver: str = __version__, healthy: bool = True, running: bool = True, cp_ok: bool = True) -> str: return json.dumps({"action": "service.status", "ok": cp_ok, "healthy": healthy, "running": running, "launchctl_checked": True, "control_plane_ok": cp_ok, "control_plane_auth_ready": cp_ok, "control_plane_url": url, "worker_id": wid, "version": ver})  # noqa: E704
def _make_reconciler() -> Reconciler:
    cfg = GitHubAppConfig(app_id="123", installation_id=456, private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist((REPO,)), profile=get_profile("active_pr_ops"), app_slug="code-mower-gate", allow_checks_write=True)
    auth_body = json.dumps({"token": "ghs_t", "expires_at": "2099-01-01T00:00:00Z", "permissions": {"metadata": "read", "pull_requests": "write", "issues": "write", "statuses": "write", "checks": "write"}}).encode()
    api = lambda m, u, _h, _b, _t: RawHttpResponse(201 if m == "POST" else 200, {}, b'{"id":1}' if m == "POST" else b'{"total_count":0,"check_runs":[]}')  # noqa: E731
    return Reconciler(GitHubAppClient(InstallationTokenProvider(cfg, transport=lambda *_a: RawHttpResponse(201, {}, auth_body), signer=lambda _d: b"sig"), transport=api, allow_checks_write=True), webhook_secret="webhook-secret", trusted_audit_app_slugs=("code-mower-gate",))

class UpgradeFleetTests(unittest.TestCase):
    def _start_gate(self, store: GateStateStore) -> int:
        rec = _make_reconciler()
        srv = cli.create_webhook_http_server(rec, host="127.0.0.1", port=0, state_store=store, worker_token=TOKEN_FIXTURE, on_audit_verdict=worker_api.wire_state_store(rec, store, None, trusted_lanes=("codex",)))
        t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()  # noqa: E702
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), t.join(timeout=3)))
        return int(srv.server_address[1])

    def test_validation_fails_closed_on_bad_version_url_ipv6_hosts_timeout_and_tokens(self) -> None:
        for fn, vals in ((upgrade_fleet.validate_semver, ("", "v3.1.0", "3.1", "01.2.3", "3.1.0-rc1", "3.1.0;id", " 3.1.0", "1.0." + "9" * 64)), (upgrade_fleet.validate_cloud_gate_url, ("", "http://gate.example.com", "https://u:p@gate.example.com", "https://gate.example.com?q=1", "ftp://127.0.0.1", "http://[::1/")), (lambda h: upgrade_fleet.parse_worker_hosts([h]), ("", ",", "-oProxyCommand=id", "bad host", "host;id", "a..b")), (upgrade_fleet.validate_drain_timeout, (0, -1, 3601, True))):
            for v in vals:
                with self.assertRaises(upgrade_fleet.FleetUpgradeError): fn(v)  # type: ignore[operator]  # noqa: E701
        self.assertEqual((upgrade_fleet.validate_cloud_gate_url("http://127.0.0.1:8787/"), upgrade_fleet.parse_worker_hosts([f"{HOST_A},{HOST_B}", HOST_A])), ("http://127.0.0.1:8787", (HOST_A, HOST_B)))
        for kw in ({"worker_hosts": [HOST_A]}, {"cloud_gate_url": "http://127.0.0.1:8787", "worker_hosts": [HOST_A]}, {"apply": True, "cloud_gate_url": "https://gate.example.com", "worker_hosts": [HOST_A]}, {"cloud_gate_url": "https://gate.example.com", "worker_hosts": [HOST_A], "skip_cloud_gate": True}):
            with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.run_fleet_upgrade(env={}, **kw)  # type: ignore[arg-type]  # noqa: E701
        with tempfile.TemporaryDirectory() as tmp:
            env_f, link_f, empty_f = Path(tmp) / "worker.env", Path(tmp) / "link.env", Path(tmp) / "empty.env"
            env_f.write_text(f"CODE_MOWER_WORKER_TOKEN={TOKEN_FIXTURE}\n", encoding="utf-8"); os.chmod(env_f, 0o644)  # noqa: E702
            if os.name == "posix":
                with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.run_fleet_upgrade(worker_token_env_file=env_f, env={})  # noqa: E701
            os.chmod(env_f, 0o600); link_f.symlink_to(env_f); empty_f.write_text("OTHER_KEY=1\n", encoding="utf-8"); os.chmod(empty_f, 0o600)  # noqa: E702
            for fp, env_d in ((link_f, {}), (empty_f, {"CODE_MOWER_WORKER_TOKEN": TOKEN_FIXTURE})):
                with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.run_fleet_upgrade(worker_token_env_file=fp, env=env_d)  # noqa: E701
    def test_dry_run_default_and_unpinned_version_pins_to_cloud_gate(self) -> None:
        calls, out = [], io.StringIO()
        fake_http = lambda m, u, _h, _b, _t: (calls.append((m, u)) or (200, json.dumps({"schema": upgrade_fleet.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "version": "3.0.0", "owner_action": None, "worker_api_enabled": True}).encode(), None))  # noqa: E731
        with mock.patch.object(upgrade_fleet, "_default_http_request", side_effect=fake_http), mock.patch.object(subprocess, "run", side_effect=AssertionError("dry-run must not run subprocess")), redirect_stdout(out):
            rc = upgrade.main(["--fleet", "--cloud-gate-url", "https://gate.example.com", "--worker-hosts", HOST_A, "--fleet-repos", REPO, "--gate-app-slug", "code-mower-gate", "--json"])
        rep = json.loads(out.getvalue()); by_step = {s["step"]: s for s in rep["steps"]}  # noqa: E702
        self.assertEqual((rc, calls, rep["target_version"], by_step["local_cli"]["target_version"], by_step["workers"]["target_version"], "--no-downgrade" in by_step["local_cli"]["command"], "--skip-runner-venv" not in by_step["local_cli"]["command"], "--no-downgrade" in by_step["workers"]["plan"]["hosts"][0]["upgrade_command"][-1], "--check-control-plane" in by_step["workers"]["plan"]["hosts"][0]["verify_command"][-1], "PATH=" in by_step["workers"]["plan"]["hosts"][0]["upgrade_command"][-1], by_step["workers"]["plan"]["drain"]["body"]["if_not_draining"], by_step["workers"]["plan"]["resume"]["body"]["expected_requested_by"], "warning" in by_step["workers"]), (0, [("GET", "https://gate.example.com/readyz")], "3.0.0", "3.0.0", "3.0.0", True, True, True, True, True, True, "<run-owner>", True))
        bad_rep, bad_rc = upgrade_fleet.run_fleet_upgrade(cloud_gate_url="https://gate.example.com", http_request=lambda *_a: (503, b'{"status":"degraded"}', None), env={})
        mm_rep, mm_rc = upgrade_fleet.run_fleet_upgrade(version="3.2.0", cloud_gate_url="https://gate.example.com", http_request=fake_http, env={})
        emp_rep, emp_rc = upgrade_fleet.run_fleet_upgrade(version="3.1.0", fleet_repos="", cloud_gate_url="https://gate.example.com", worker_hosts=[HOST_A], gate_app_slug="code-mower-gate", skip_cloud_gate=True, env={})
        self.assertEqual((bad_rc, bad_rep["ok"], bad_rep["steps"][1]["status"], mm_rc, mm_rep["ok"], mm_rep["steps"][1]["status"], emp_rc, emp_rep["steps"][3]["command"], "--check-control-plane" not in emp_rep["steps"][2]["plan"]["hosts"][0]["verify_command"][-1], upgrade_fleet.MAX_HTTP_BYTES >= worker.MAX_RESPONSE_BYTES, upgrade_fleet.LOCAL_UPGRADE_TIMEOUT >= (2.0 * self_update.INSTALLER_TIMEOUT) + runners.MAX_LOCAL_UPGRADE_SECONDS), (1, False, "unhealthy", 1, False, "version_mismatch", 0, ["code-mower", "doctor", "--fleet", "--json", "--fleet-repos", "", "--cloud-gate-url", "", "--target-version", "3.1.0"], True, True, True))
        with tempfile.TemporaryDirectory() as tmp:
            vp, pl = Path(tmp) / "venv", Path(tmp) / "worker.plist"; (vp / "bin").mkdir(parents=True); (vp / "pyvenv.cfg").write_text("", encoding="utf-8"); py = vp / "bin" / "python"; py.write_text("", encoding="utf-8"); pl.write_bytes(plistlib.dumps({"Label": worker_service.LAUNCHAGENT_LABEL, "ProgramArguments": [str(py), "-m", "code_mower.worker"]}))  # noqa: E702
            with self.assertRaisesRegex(self_update.SelfUpdateError, "refusing downgrade from 3.1.0 to 3.0.0"): self_update.run_self_update(version="3.0.0", no_downgrade=True, current_version="2.9.0", install_info=self_update.InstallInfo("pip", str(py), "pip"), opener=lambda *_a, **_k: io.BytesIO(json.dumps({"releases": {"3.0.0": [{"filename": "code_mower-3.0.0-py3-none-any.whl", "url": "https://files.pythonhosted.org/x.whl", "yanked": False}]}}).encode()), run=lambda argv, **_k: _cp(argv, 0, "code-mower 3.1.0\n"), env={})  # noqa: E701
            with self.assertRaisesRegex(worker_service.WorkerServiceError, "refusing worker downgrade from 3.1.0 to 3.0.0"): worker_service.run_worker_self_update(version="3.0.0", no_downgrade=True, apply=True, plist_path=pl, home=Path(tmp), run=lambda argv, **_k: _cp(argv, 0, "code-mower 3.1.0\n"), env={})  # noqa: E701
    def test_live_http_end_to_end_atomic_drain_ownership_and_rejoin(self) -> None:
        with GateStateStore(":memory:") as store:
            gate_url = f"http://127.0.0.1:{self._start_gate(store)}"
            client = worker.WorkerControlPlaneClient(gate_url, TOKEN_FIXTURE, allow_insecure_localhost=True); store.enqueue_job(AuditDispatchKey(REPO, 42, SHA_A, "codex"))  # noqa: E702
            job = client.claim("w-1", ["codex"], version=__version__, host="mac-1", active_jobs=0, wait_seconds=1); assert job is not None  # noqa: E702
            seen_cmds, first_wait_poll, job_done, status_hits = [], threading.Event(), threading.Event(), [0]
            def wrapped_http(m: str, u: str, h: Any, b: Any, t: float) -> tuple[int | None, bytes, str | None]:
                res = upgrade_fleet._default_http_request(m, u, h, b, t)
                if m == "GET" and u.endswith("/worker/status"):
                    status_hits[0] += 1
                    if status_hits[0] == 1: first_wait_poll.set(); job_done.wait(timeout=3.0)  # noqa: E701, E702
                if m == "POST" and u.endswith("/worker/resume") and res[0] == 200: store.record_worker_heartbeat("w-1", version=__version__, lanes=["codex"], host="mac-1", now=time.time() + 2.0)  # noqa: E701
                return res
            def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                seen_cmds.append(list(argv)); self.assertNotIn(worker.WORKER_TOKEN_ENV_KEY, kw.get("env") or {}); self.assertNotIn(TOKEN_FIXTURE, (kw.get("env") or {}).values())  # noqa: E702
                if argv == ["code-mower", "self-update", "--version", __version__]: self.assertTrue(store.is_worker_draining("*"))  # noqa: E701
                if argv == ["code-mower", "--version"]: return _cp(argv, 0, f"code-mower {__version__}\n")  # noqa: E701
                if argv[0] == "ssh": return _cp(argv, 0, _status_json(gate_url, wid="w-1") if "service" in argv[-1] else json.dumps({"action": "self-update", "ok": True}))  # noqa: E701
                return _cp(argv, 0, json.dumps({"mode": "doctor-fleet", "status": "pass", "checks": []}))
            finisher = threading.Thread(target=lambda: (client.submit_verdict({"lease_token": job["lease_token"], "worker_id": "w-1", "repo": REPO, "pr_number": 42, "head_sha": SHA_A, "lane": "codex", "verdict": "pass", "digest": DIGEST, "summary": "ok", "findings_count": 0}), job_done.set()) if first_wait_poll.wait(timeout=3.0) else None, daemon=True); finisher.start()  # noqa: E702
            rep, rc = upgrade_fleet.run_fleet_upgrade(apply=True, version=__version__, cloud_gate_url=gate_url, worker_hosts=[HOST_A], allow_insecure_localhost=True, worker_token_stdin=True, stdin=io.StringIO(f"{TOKEN_FIXTURE}\n"), drain_timeout=10, poll_interval=0.01, fleet_repos=[REPO], gate_app_slug="code-mower-gate", run=fake_run, http_request=wrapped_http, env={worker.WORKER_TOKEN_ENV_KEY: TOKEN_FIXTURE, "CUSTOM_SECRET": TOKEN_FIXTURE, "SAFE": "1"})
            finisher.join(timeout=3); w_step = rep["steps"][2]  # noqa: E702
            self.assertEqual((rc, rep["ok"], store.is_worker_draining("*"), w_step["drain"]["in_flight_jobs"], w_step["wait"]["in_flight_jobs"], w_step["wait"]["polls"] >= 2, w_step["resume"]["ok"], w_step["resume"]["draining"], seen_cmds[-1], TOKEN_FIXTURE not in (json.dumps(rep) + upgrade_fleet.render_fleet_upgrade_text(rep))), (0, True, False, 1, 0, True, True, False, ["code-mower", "doctor", "--fleet", "--json", "--fleet-repos", REPO, "--cloud-gate-url", gate_url, "--gate-app-slug", "code-mower-gate", "--target-version", __version__], True))
            store.set_worker_drain("w-1", draining=True, reason="ops maintenance", requested_by="ops-admin")
            r_ext, c_ext = upgrade_fleet.run_fleet_upgrade(apply=True, version=__version__, cloud_gate_url=gate_url, worker_hosts=[HOST_A], allow_insecure_localhost=True, worker_token_stdin=True, stdin=io.StringIO(f"{TOKEN_FIXTURE}\n"), skip_local=True, skip_doctor=True, run=fake_run, env={})
            store.set_worker_drain("w-1", draining=False)
            r_drop, c_drop = upgrade_fleet.run_fleet_upgrade(apply=True, version=__version__, cloud_gate_url=gate_url, worker_hosts=[HOST_A], allow_insecure_localhost=True, worker_token_stdin=True, stdin=io.StringIO(f"{TOKEN_FIXTURE}\n"), skip_local=True, skip_doctor=True, run=lambda argv, **_k: (store.set_worker_drain("*", draining=False), fake_run(argv))[1] if (argv[0] == "ssh" and "self-update" in argv[-1]) else fake_run(argv), env={})
            c409, b409, _ = upgrade_fleet._default_http_request("POST", f"{gate_url}/worker/resume", {"Authorization": f"Bearer {TOKEN_FIXTURE}", "Content-Type": "application/json"}, b'{"worker_id":"*","expected_requested_by":"other"}', 5.0)
            self.assertEqual((c_ext, r_ext["steps"][2]["status"], r_ext["steps"][2]["drain"]["draining"], r_ext["steps"][2]["resume"]["attempted"], c_drop, r_drop["ok"], r_drop["steps"][2]["status"], c409, json.loads(b409.decode())["error"]), (1, "already_draining", False, False, 1, False, "drain_interrupted", 409, "not_draining"))
    def test_pairing_unhealthy_rejoin_missing_pool_timeout_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_f, url_g = Path(tmp) / "worker.env", "https://gate.example.com"
            env_f.write_text(f"CODE_MOWER_WORKER_TOKEN={TOKEN_FIXTURE}\n", encoding="utf-8"); os.chmod(env_f, 0o600)  # noqa: E702
            def mk_http(*, in_flight: int = 0, readyz_wp: Any = "default", workers_list: list[dict[str, Any]] | None = None, resume_payload: bytes | None = None, resume_code: int = 200, log: list[str] | None = None) -> upgrade_fleet.HttpRequestFn:
                owner = [""]
                def _fn(m: str, u: str, _h: Any, b: Any, _t: float) -> tuple[int | None, bytes, str | None]:
                    if log is not None: log.append(f"{m} {u}")  # noqa: E701
                    if u.endswith("/readyz"): return 200, json.dumps({"schema": upgrade_fleet.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "version": "3.1.0", "owner_action": None, **({"worker_pool": {"online_workers": 1, "versions": ["3.1.0"]} if readyz_wp == "default" else readyz_wp} if readyz_wp is not None else {})}).encode(), None  # noqa: E701
                    if u.endswith("/worker/drain"): owner[0] = json.loads((b or b"{}").decode()).get("requested_by", ""); return 200, json.dumps({"ok": True, "worker_id": "*", "draining": True, "requested_by": owner[0], "in_flight_jobs": in_flight, "drained": in_flight == 0}).encode(), None  # noqa: E701, E702
                    if u.endswith("/worker/status"): dws = [{"worker_id": "*", "requested_by": owner[0], "reason": "upgrade --fleet", "requested_at": 1.0}] if owner[0] else []; ws = workers_list if workers_list is not None else [{"worker_id": "w-1", "version": "3.1.0", "stale": False, "draining": False, "last_seen_at": 100.0 if owner[0] else 200.0}]; return 200, json.dumps({"schema": upgrade_fleet.WORKER_STATUS_SCHEMA, "draining": bool(dws), "global_draining": bool(dws), "draining_workers": dws, "in_flight_jobs": in_flight, "drained": bool(dws) and in_flight == 0, "workers": ws, "queue": {}}).encode(), None  # noqa: E701, E702
                    owner[0] = ""; return (resume_code, resume_payload if resume_payload is not None else json.dumps({"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": in_flight, "resumed_at": 150.0}).encode(), None)  # noqa: E702
                return _fn
            ok_ssh = lambda argv, **_k: _cp(argv, 0, _status_json(url_g, wid="w-1", ver="3.1.0") if "service" in argv[-1] else '{"action":"self-update","ok":true}')  # noqa: E731
            r1, c1 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=lambda argv, **_k: _cp(argv, 0, _status_json("https://other.example.com", ver="3.1.0")), http_request=lambda *_a: self.fail("must not drain"), env={})
            upgraded = [False]
            def unhealthy_after(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
                if "service" in argv[-1]: return _cp(argv, 0, _status_json(url_g, ver="3.1.0", healthy=not upgraded[0], running=not upgraded[0]))  # noqa: E701
                upgraded[0] = True; return _cp(argv, 0, '{"action":"self-update","ok":true}')  # noqa: E702
            r2, c2 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=unhealthy_after, http_request=mk_http(), env={})
            bump_n, bump_up = [0], [False]
            def bump_after_drain(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
                if "service" in argv[-1]: bump_n[0] += 1; h = argv[6]; return _cp(argv, 0, _status_json(url_g, wid="w-1" if h == HOST_A else "w-2", ver="3.2.0" if (h == HOST_A and bump_n[0] >= 5) else "3.0.0"))  # noqa: E701, E702
                if "--apply" in argv[-1]: bump_up[0] = True  # noqa: E701
                return _cp(argv, 0, '{"action":"self-update","ok":true,"dry_run":true}')
            r_bp, c_bp = upgrade_fleet.run_fleet_upgrade(apply=True, cloud_gate_url=url_g, worker_hosts=[HOST_A, HOST_B], worker_token_env_file=env_f, skip_local=True, skip_doctor=True, run=bump_after_drain, http_request=mk_http(), env={})
            r_old, c_old = upgrade_fleet.run_fleet_upgrade(apply=True, cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_doctor=True, run=lambda argv, **_k: _cp(argv, 0, _status_json(url_g, wid="w-1", ver="3.0.0")) if "service" in argv[-1] else _cp(argv, 2, err="unrecognized arguments: --no-downgrade"), http_request=lambda m, u, h, b, t: mk_http()(m, u, h, b, t) if u.endswith("/readyz") else self.fail("must not drain"), env={})
            r_osp, c_osp = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=lambda argv, **_k: (_ for _ in ()).throw(FileNotFoundError("ssh")) if "self-update" in argv[-1] else ok_ssh(argv), http_request=mk_http(), env={})
            r_losp, c_losp = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_cloud_gate=True, skip_doctor=True, run=lambda argv, **_k: (_ for _ in ()).throw(FileNotFoundError("code-mower")) if argv[:2] == ["code-mower", "self-update"] else ok_ssh(argv), http_request=mk_http(), env={})
            self.assertEqual((c1, r1["steps"][2]["status"], c2, r2["steps"][2]["status"], r2["steps"][2]["resume"]["ok"], c_bp, r_bp["steps"][2]["status"], bump_up[0], r_bp["steps"][2]["resume"]["ok"], c_old, r_old["steps"][2]["status"], c_osp, r_osp["steps"][2]["resume"]["ok"], c_losp, r_losp["steps"][2]["resume"]["ok"]), (1, "host_pairing_failed", 1, "host_verify_failed", True, 1, "host_pairing_failed", False, True, 1, "host_pairing_failed", 1, True, 1, True))
            now3, now4, log_to = [0.0], [0.0], []
            r3, c3 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, rejoin_timeout=4.0, poll_interval=2.0, skip_local=True, skip_doctor=True, run=ok_ssh, http_request=mk_http(readyz_wp=None), clock=lambda: now3[0], sleep_fn=lambda s: now3.__setitem__(0, now3[0] + s), env={})
            r4, c4 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, rejoin_timeout=4.0, poll_interval=2.0, skip_local=True, skip_doctor=True, run=ok_ssh, http_request=mk_http(workers_list=[{"worker_id": "w-1", "version": "3.1.0", "stale": False, "draining": False, "last_seen_at": 100.0}]), clock=lambda: now4[0], sleep_fn=lambda s: now4.__setitem__(0, now4[0] + s), env={})
            r_to, c_to = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=lambda argv, **_k: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 10)) if "self-update" in argv[-1] else ok_ssh(argv), http_request=mk_http(log=log_to), env={})
            self.assertEqual((c3, r3["steps"][2]["status"], c4, r4["steps"][2]["status"], c_to, r_to["steps"][2]["resume"]["attempted"], any("/worker/resume" in x for x in log_to)), (1, "worker_pool_not_ready", 1, "worker_pool_not_ready", 1, False, False))
            r_255, c_255 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=lambda argv, **_k: _cp(argv, 0, _status_json(url_g, wid="w-1", ver="3.1.0")) if "service" in argv[-1] else _cp(argv, 255, err="Connection closed"), http_request=mk_http(), env={})
            r_dup, c_dup = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A, HOST_B], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=ok_ssh, http_request=lambda *_a: self.fail("must not drain"), env={})
            r_badj, c_badj = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=lambda argv, **_k: _cp(argv, 0, _status_json(url_g, wid="w-1", ver="3.1.0") if "service" in argv[-1] else '{"ok":true}'), http_request=mk_http(), env={})
            r_jerr, c_jerr = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=lambda argv, **_k: _cp(argv, 0, _status_json(url_g, wid="w-1", ver="3.1.0")) if "service" in argv[-1] else _cp(argv, 1, json.dumps({"action": "self-update", "ok": False, "error": "installer failed: boom"}, indent=2)), http_request=mk_http(), env={})
            r_lto, c_lto = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_cloud_gate=True, skip_doctor=True, run=lambda argv, **_k: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 10)) if argv[:2] == ["code-mower", "self-update"] else ok_ssh(argv), http_request=mk_http(), env={})
            r_lsig, c_lsig = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_cloud_gate=True, skip_doctor=True, run=lambda argv, **_k: _cp(argv, -9) if argv[:2] == ["code-mower", "self-update"] else ok_ssh(argv), http_request=mk_http(), env={})
            self.assertEqual((c_255, r_255["steps"][2]["resume"]["attempted"], c_dup, r_dup["steps"][2]["status"], c_badj, r_badj["steps"][2]["resume"]["attempted"], c_jerr, r_jerr["steps"][2]["host_results"][0]["error"], r_jerr["steps"][2]["resume"]["ok"], c_lto, r_lto["steps"][2]["resume"]["attempted"], c_lsig, r_lsig["steps"][2]["resume"]["attempted"]), (1, False, 1, "host_pairing_failed", 1, False, 1, "installer failed: boom", True, 1, False, 1, False))
            r_no, c_no = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=ok_ssh, http_request=lambda m, u, h, b, t: (200, json.dumps({"schema": upgrade_fleet.WORKER_STATUS_SCHEMA, "draining": True, "global_draining": True, "in_flight_jobs": 0, "drained": True, "workers": [], "queue": {}}).encode(), None) if u.endswith("/worker/status") else mk_http()(m, u, h, b, t), env={})
            r_dg, c_dg = upgrade_fleet.run_fleet_upgrade(apply=True, cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_doctor=True, run=lambda argv, **_k: _cp(argv, 0, _status_json(url_g, wid="w-1", ver="unknown")), http_request=mk_http(), env={})
            r_lk, c_lk = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=lambda argv, **_k: _cp(argv, 0, _status_json(url_g, wid=TOKEN_FIXTURE, ver="3.1.0")), http_request=lambda *_a: self.fail("must not drain"), env={})
            self.assertEqual((c_no, r_no["steps"][2]["status"], c_dg, r_dg["steps"][2]["status"], c_lk, TOKEN_FIXTURE not in json.dumps(r_lk)), (1, "drain_interrupted", 1, "host_pairing_failed", 1, True))
            doc_out = json.dumps({"mode": "doctor-fleet", "status": "fail", "checks": [{"name": "fleet.repo.acme/widget", "status": "fail", "message": f"workflow drifted {TOKEN_FIXTURE}", "remediation": "Run upgrade"}, {"name": "fleet.worker_smoke", "status": "pass", "message": "ok"}]})
            r_doc, c_doc = upgrade_fleet.run_fleet_upgrade(apply=True, skip_local=True, skip_cloud_gate=True, skip_workers=True, worker_token_env_file=env_f, run=lambda argv, **_k: _cp(argv, 1, doc_out), env={})
            r_bdoc, c_bdoc = upgrade_fleet.run_fleet_upgrade(apply=True, skip_local=True, skip_cloud_gate=True, skip_workers=True, run=lambda argv, **_k: _cp(argv, 0, json.dumps({"mode": "doctor-fleet", "status": "unknown", "checks": []})), env={})
            self.assertEqual((c_doc, r_doc["steps"][3]["status"], len(r_doc["steps"][3]["failed_checks"]), r_doc["steps"][3]["failed_checks"][0]["name"], c_bdoc, r_bdoc["steps"][3]["status"], "fleet.repo.acme/widget" in r_doc["steps"][3]["error"], TOKEN_FIXTURE not in (json.dumps(r_doc) + upgrade_fleet.render_fleet_upgrade_text(r_doc))), (1, "failed", 1, "fleet.repo.acme/widget", 1, "failed", True, True))
            r5, c5 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=ok_ssh, http_request=mk_http(resume_payload=json.dumps({"ok": True, "worker_id": "*", "draining": f"leak-{TOKEN_FIXTURE}"}).encode()), env={})
            now6, log6, now7, h7 = [0.0], [], [0.0], mk_http(in_flight=0)
            r6, c6 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, drain_timeout=5, poll_interval=2.0, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=ok_ssh, http_request=mk_http(in_flight=2, log=log6), clock=lambda: now6[0], sleep_fn=lambda s: now6.__setitem__(0, now6[0] + s), env={})
            r7, c7 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, drain_timeout=5, poll_interval=2.0, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=ok_ssh, http_request=lambda m, u, h, b, t: (200, json.dumps({**json.loads(h7(m, u, h, b, t)[1].decode()), "in_flight_jobs": 0 if now7[0] >= 5.0 else 1}).encode(), None) if u.endswith("/worker/status") else h7(m, u, h, b, t), clock=lambda: now7[0], sleep_fn=lambda s: now7.__setitem__(0, now7[0] + s), env={})
            self.assertEqual((c5, r5["steps"][2]["status"], r5["steps"][2]["resume"]["draining"], TOKEN_FIXTURE not in json.dumps(r5), c6, r6["steps"][2]["status"], r6["steps"][2]["resume"]["ok"], log6[-1], c7, r7["steps"][2]["wait"]["polls"]), (1, "resume_failed", None, True, 1, "drain_timeout", True, f"POST {url_g}/worker/resume", 0, 4))
            with redirect_stderr(io.StringIO()):
                self.assertEqual(upgrade.main(["--fleet", "--version", "not-semver"]), 2)
                for bad_cli in (["--fl"], ["--fleet", "--app"]):
                    with self.assertRaises(SystemExit) as abbrev_exc: upgrade.main(bad_cli)  # noqa: E701
                    self.assertEqual(abbrev_exc.exception.code, 2)
