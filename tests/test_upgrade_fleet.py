"""Unit and live HTTP integration tests for `code-mower upgrade --fleet` (#1458)."""
from __future__ import annotations

import io, json, os, subprocess, sys, tempfile, threading, unittest  # noqa: E401
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from code_mower import __version__, upgrade, upgrade_fleet, worker
from code_mower.github_app import GitHubAppClient, GitHubAppConfig, InstallationTokenProvider, RawHttpResponse, Reconciler, RepositoryAllowlist, cli, get_profile, worker_api
from code_mower.github_app.audit_dispatch import AuditDispatchKey
from code_mower.github_app.state_store import GateStateStore

REPO, SHA_A, DIGEST = "acme/widget", "a" * 40, "c" * 64
TOKEN_FIXTURE, HOST_A, HOST_B = "fleet-upgrade-test-token", "worker-a.example.internal", "ops@worker-b.example.internal"


def _cp(argv: list[str], rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, rc, stdout=out, stderr=err)


def _status_json(url: str, *, ver: str = __version__, healthy: bool = True, running: bool = True, cp_ok: bool = True) -> str:
    return json.dumps({"action": "service.status", "ok": cp_ok, "healthy": healthy, "running": running, "launchctl_checked": True, "control_plane_ok": cp_ok, "control_plane_url": url, "version": ver})


def _make_reconciler() -> Reconciler:
    cfg = GitHubAppConfig(app_id="123", installation_id=456, private_key_pem="dummy-pem", repository_allowlist=RepositoryAllowlist((REPO,)), profile=get_profile("active_pr_ops"), app_slug="code-mower-gate", allow_checks_write=True)
    auth_body = json.dumps({"token": "ghs_t", "expires_at": "2099-01-01T00:00:00Z", "permissions": {"metadata": "read", "pull_requests": "write", "issues": "write", "statuses": "write", "checks": "write"}}).encode()
    api = lambda m, u, _h, _b, _t: RawHttpResponse(201 if m == "POST" else 200, {}, b'{"id":1}' if m == "POST" else b'{"total_count":0,"check_runs":[]}')  # noqa: E731
    return Reconciler(GitHubAppClient(InstallationTokenProvider(cfg, transport=lambda *_a: RawHttpResponse(201, {}, auth_body), signer=lambda _d: b"sig"), transport=api, allow_checks_write=True), webhook_secret="webhook-secret", trusted_audit_app_slugs=("code-mower-gate",))


class UpgradeFleetTests(unittest.TestCase):
    def _start_gate(self, store: GateStateStore) -> int:
        rec = _make_reconciler()
        srv = cli.create_webhook_http_server(rec, host="127.0.0.1", port=0, state_store=store, worker_token=TOKEN_FIXTURE, on_audit_verdict=worker_api.wire_state_store(rec, store, None, trusted_lanes=("codex",)))
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), t.join(timeout=3)))
        return int(srv.server_address[1])

    def test_validation_fails_closed_on_bad_version_url_ipv6_hosts_timeout_and_tokens(self) -> None:
        for bad_ver in ("", "v3.1.0", "3.1", "01.2.3", "3.1.0-rc1", "3.1.0;id", " 3.1.0"):
            with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.validate_semver(bad_ver)  # noqa: E701
        for bad_url in ("", "http://gate.example.com", "https://u:p@gate.example.com", "https://gate.example.com?q=1", "ftp://127.0.0.1", "http://[::1/"):
            with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.validate_cloud_gate_url(bad_url)  # noqa: E701
        self.assertEqual(upgrade_fleet.validate_cloud_gate_url("http://127.0.0.1:8787/"), "http://127.0.0.1:8787")
        for bad_host in ("", ",", "-oProxyCommand=id", "bad host", "host;id", "a..b"):
            with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.parse_worker_hosts([bad_host])  # noqa: E701
        self.assertEqual(upgrade_fleet.parse_worker_hosts([f"{HOST_A},{HOST_B}", HOST_A]), (HOST_A, HOST_B))
        for bad_to in (0, -1, 3601, True):
            with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.validate_drain_timeout(bad_to)  # type: ignore[arg-type]  # noqa: E701
        with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.run_fleet_upgrade(worker_hosts=[HOST_A], env={})  # noqa: E701
        with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.run_fleet_upgrade(apply=True, cloud_gate_url="https://gate.example.com", worker_hosts=[HOST_A], env={})  # noqa: E701
        with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.run_fleet_upgrade(apply=True, cloud_gate_url="https://gate.example.com", worker_hosts=[HOST_A], skip_cloud_gate=True, worker_token_stdin=True, stdin=io.StringIO(f"{TOKEN_FIXTURE}\n"), env={})  # noqa: E701
        with tempfile.TemporaryDirectory() as tmp:
            env_f, link_f, empty_f = Path(tmp) / "worker.env", Path(tmp) / "link.env", Path(tmp) / "empty.env"
            env_f.write_text(f"CODE_MOWER_WORKER_TOKEN={TOKEN_FIXTURE}\n", encoding="utf-8")
            os.chmod(env_f, 0o644)
            if os.name == "posix":
                with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.run_fleet_upgrade(worker_token_env_file=env_f, env={})  # noqa: E701
            os.chmod(env_f, 0o600)
            link_f.symlink_to(env_f)
            with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.run_fleet_upgrade(worker_token_env_file=link_f, env={})  # noqa: E701
            empty_f.write_text("OTHER_KEY=1\n", encoding="utf-8")
            os.chmod(empty_f, 0o600)
            with self.assertRaises(upgrade_fleet.FleetUpgradeError): upgrade_fleet.run_fleet_upgrade(worker_token_env_file=empty_f, env={"CODE_MOWER_WORKER_TOKEN": TOKEN_FIXTURE})  # noqa: E701

    def test_dry_run_default_and_unpinned_version_pins_to_cloud_gate(self) -> None:
        calls: list[tuple[str, str]] = []
        fake_http = lambda m, u, _h, _b, _t: (calls.append((m, u)) or (200, json.dumps({"schema": upgrade_fleet.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "version": "3.0.0", "owner_action": None, "worker_api_enabled": True}).encode(), None))  # noqa: E731
        out = io.StringIO()
        with mock.patch.object(upgrade_fleet, "_default_http_request", side_effect=fake_http), mock.patch.object(subprocess, "run", side_effect=AssertionError("dry-run must not run subprocess")), redirect_stdout(out):
            rc = upgrade.main(["--fleet", "--cloud-gate-url", "https://gate.example.com", "--worker-hosts", HOST_A, "--fleet-repos", REPO, "--gate-app-slug", "code-mower-gate", "--json"])
        rep = json.loads(out.getvalue())
        by_step = {s["step"]: s for s in rep["steps"]}
        self.assertEqual((rc, calls, rep["target_version"], by_step["local_cli"]["target_version"], by_step["workers"]["target_version"]), (0, [("GET", "https://gate.example.com/readyz")], "3.0.0", "3.0.0", "3.0.0"))
        self.assertIn("PATH=", by_step["workers"]["plan"]["hosts"][0]["upgrade_command"][-1])
        self.assertIn("warning", by_step["workers"])
        bad_rep, bad_rc = upgrade_fleet.run_fleet_upgrade(cloud_gate_url="https://gate.example.com", http_request=lambda *_a: (503, b'{"status":"degraded"}', None), env={})
        self.assertEqual((bad_rc, bad_rep["ok"], bad_rep["steps"][1]["status"]), (1, False, "unhealthy"))

    def test_live_http_end_to_end_deterministic_drain_ssh_resume_and_doctor(self) -> None:
        with GateStateStore(":memory:") as store:
            port = self._start_gate(store)
            gate_url = f"http://127.0.0.1:{port}"
            client = worker.WorkerControlPlaneClient(gate_url, TOKEN_FIXTURE, allow_insecure_localhost=True)
            store.enqueue_job(AuditDispatchKey(REPO, 42, SHA_A, "codex"))
            job = client.claim("w-1", ["codex"], version=__version__, host="mac-1", active_jobs=0, wait_seconds=1)
            assert job is not None
            seen_cmds, first_wait_poll, job_done = [], threading.Event(), threading.Event()
            status_hits = [0]

            def wrapped_http(m: str, u: str, h: Any, b: Any, t: float) -> tuple[int | None, bytes, str | None]:
                res = upgrade_fleet._default_http_request(m, u, h, b, t)
                if m == "GET" and u.endswith("/worker/status"):
                    status_hits[0] += 1
                    if status_hits[0] == 2:
                        first_wait_poll.set()
                        job_done.wait(timeout=3.0)
                return res

            def fake_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                seen_cmds.append(list(argv))
                if argv == ["code-mower", "--version"]: return _cp(argv, 0, f"code-mower {__version__}\n")  # noqa: E701
                if argv[0] == "ssh" and "service" in argv[-1]: return _cp(argv, 0, _status_json(gate_url))  # noqa: E701
                if argv[0] == "ssh": return _cp(argv, 0, json.dumps({"ok": True}))  # noqa: E701
                return _cp(argv, 0, "ok\n")

            def complete_on_signal() -> None:
                if first_wait_poll.wait(timeout=3.0):
                    client.submit_verdict({"lease_token": job["lease_token"], "worker_id": "w-1", "repo": REPO, "pr_number": 42, "head_sha": SHA_A, "lane": "codex", "verdict": "pass", "digest": DIGEST, "summary": "ok", "findings_count": 0})
                    job_done.set()

            finisher = threading.Thread(target=complete_on_signal, daemon=True)
            finisher.start()
            rep, rc = upgrade_fleet.run_fleet_upgrade(apply=True, version=__version__, cloud_gate_url=gate_url, worker_hosts=[HOST_A], worker_token_stdin=True, stdin=io.StringIO(f"{TOKEN_FIXTURE}\n"), drain_timeout=10, poll_interval=0.01, fleet_repos=[REPO], gate_app_slug="code-mower-gate", run=fake_run, http_request=wrapped_http, env={})
            finisher.join(timeout=3)
            self.assertEqual((rc, rep["ok"], store.is_worker_draining("*")), (0, True, False))
            w_step = rep["steps"][2]
            self.assertGreaterEqual(w_step["wait"]["polls"], 2)
            self.assertEqual((w_step["drain"]["in_flight_jobs"], w_step["wait"]["in_flight_jobs"], w_step["resume"]["ok"], w_step["resume"]["draining"]), (1, 0, True, False))
            self.assertEqual(seen_cmds[0], ["code-mower", "self-update", "--version", __version__])
            self.assertEqual(seen_cmds[-1], ["code-mower", "doctor", "--fleet", "--fleet-repos", REPO, "--cloud-gate-url", gate_url, "--gate-app-slug", "code-mower-gate", "--target-version", __version__])
            self.assertNotIn(TOKEN_FIXTURE, json.dumps(rep) + upgrade_fleet.render_fleet_upgrade_text(rep))

    def test_existing_drain_pairing_lost_drain_unhealthy_and_resume_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_f = Path(tmp) / "worker.env"
            env_f.write_text(f"CODE_MOWER_WORKER_TOKEN={TOKEN_FIXTURE}\n", encoding="utf-8")
            os.chmod(env_f, 0o600)
            url_g = "https://gate.example.com"

            def mk_http(*, pre_draining: bool = False, in_flight: int = 0, status_seq: list[bool] | None = None, resume_payload: bytes | None = None, resume_code: int = 200, log: list[str] | None = None) -> upgrade_fleet.HttpRequestFn:
                idx = [0]
                def _fn(m: str, u: str, _h: Any, _b: Any, _t: float) -> tuple[int | None, bytes, str | None]:
                    if log is not None: log.append(f"{m} {u}")  # noqa: E701
                    if u.endswith("/readyz"): return 200, json.dumps({"schema": upgrade_fleet.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "version": "3.1.0", "owner_action": None}).encode(), None  # noqa: E701
                    if u.endswith("/worker/drain"): return 200, json.dumps({"ok": True, "worker_id": "*", "draining": True, "in_flight_jobs": in_flight, "drained": in_flight == 0}).encode(), None  # noqa: E701
                    if u.endswith("/worker/status"):
                        i = idx[0]
                        idx[0] += 1
                        gd = pre_draining if i == 0 else (status_seq[min(i - 1, len(status_seq) - 1)] if status_seq else True)
                        return 200, json.dumps({"schema": upgrade_fleet.WORKER_STATUS_SCHEMA, "draining": gd, "global_draining": gd, "in_flight_jobs": in_flight, "drained": gd and in_flight == 0, "workers": [], "queue": {}}).encode(), None
                    return (resume_code, resume_payload if resume_payload is not None else json.dumps({"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": in_flight}).encode(), None)
                return _fn

            ok_ssh = lambda argv, **_k: _cp(argv, 0, _status_json(url_g, ver="3.1.0") if "service" in argv[-1] else '{"ok":true}')  # noqa: E731
            # 1) Pre-existing global drain aborts WITHOUT calling POST /worker/drain or /worker/resume.
            log1: list[str] = []
            r1, c1 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=ok_ssh, http_request=mk_http(pre_draining=True, log=log1), env={})
            self.assertEqual((c1, r1["steps"][2]["status"], r1["steps"][2]["resume"]["attempted"], any("/worker/resume" in x for x in log1)), (1, "already_draining", False, False))
            # 2) Worker paired to different control plane fails before draining.
            bad_pair_ssh = lambda argv, **_k: _cp(argv, 0, _status_json("https://other.example.com", ver="3.1.0"))  # noqa: E731
            r2, c2 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=bad_pair_ssh, http_request=lambda *_a: self.fail("must not drain"), env={})
            self.assertEqual((c2, r2["steps"][2]["status"]), (1, "host_pairing_failed"))
            # 3) Lost drain between HOST_A and HOST_B stops before HOST_B and still resumes.
            upgraded: list[str] = []
            def track_ssh(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
                if "self-update" in argv[-1]: upgraded.append(argv[6])  # noqa: E701
                return ok_ssh(argv)
            r3, c3 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A, HOST_B], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=track_ssh, http_request=mk_http(status_seq=[True, False]), env={})
            self.assertEqual((c3, upgraded, r3["steps"][2]["status"], r3["steps"][2]["resume"]["ok"]), (1, [HOST_A], "drain_interrupted", True))
            # 4) Post-upgrade offline/unhealthy daemon fails verification even when exit code is 0.
            st_calls = [0]
            def unhealthy_after(argv: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
                if "service" in argv[-1]:
                    st_calls[0] += 1
                    return _cp(argv, 0, _status_json(url_g, ver="3.1.0", healthy=(st_calls[0] == 1), running=(st_calls[0] == 1)))
                return _cp(argv, 0, '{"ok":true}')
            r4, c4 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=unhealthy_after, http_request=mk_http(), env={})
            self.assertEqual((c4, r4["steps"][2]["status"], r4["steps"][2]["resume"]["ok"]), (1, "host_verify_failed", True))
            # 5) Malformed resume payload containing bearer token never leaks token into report.
            bad_res = json.dumps({"ok": True, "worker_id": "*", "draining": f"leak-{TOKEN_FIXTURE}"}).encode()
            r5, c5 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=ok_ssh, http_request=mk_http(resume_payload=bad_res), env={})
            self.assertEqual((c5, r5["steps"][2]["status"], r5["steps"][2]["resume"]["draining"]), (1, "resume_failed", None))
            self.assertNotIn(TOKEN_FIXTURE, json.dumps(r5) + upgrade_fleet.render_fleet_upgrade_text(r5))
            # 6) Drain timeout skips SSH yet calls resume; drain takeover refuses resume; pool rejoin timeout fails closed; CLI rejects --fl abbrev & invalid semver.
            now, log6 = [0.0], []
            r6, c6 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, drain_timeout=5, poll_interval=2.0, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=ok_ssh, http_request=mk_http(in_flight=2, log=log6), clock=lambda: now[0], sleep_fn=lambda s: now.__setitem__(0, now[0] + s), env={})
            self.assertEqual((c6, r6["steps"][2]["status"], r6["steps"][2]["resume"]["ok"], log6[-1]), (1, "drain_timeout", True, f"POST {url_g}/worker/resume"))
            log7, st7 = [], [0]
            def takeover_http(m: str, u: str, _h: Any, _b: Any, _t: float) -> tuple[int | None, bytes, str | None]:
                log7.append(f"{m} {u}")
                if u.endswith("/worker/drain"): return 200, json.dumps({"ok": True, "worker_id": "*", "draining": True, "in_flight_jobs": 0, "drained": True}).encode(), None  # noqa: E701
                st7[0] += 1
                dws = [] if st7[0] == 1 else [{"worker_id": "*", "requested_by": "other-operator-run", "reason": "other", "requested_at": 1.0}]
                return 200, json.dumps({"schema": upgrade_fleet.WORKER_STATUS_SCHEMA, "draining": bool(dws), "global_draining": bool(dws), "draining_workers": dws, "in_flight_jobs": 0, "drained": bool(dws), "workers": [], "queue": {}}).encode(), None
            r7, c7 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, skip_local=True, skip_cloud_gate=True, skip_doctor=True, run=ok_ssh, http_request=takeover_http, env={})
            self.assertEqual((c7, r7["steps"][2]["status"], any("/worker/resume" in x for x in log7)), (1, "drain_interrupted", False))
            now8, base8 = [0.0], mk_http()
            def no_rejoin_http(m: str, u: str, h: Any, b: Any, t: float) -> tuple[int | None, bytes, str | None]:
                if u.endswith("/readyz"): return 200, json.dumps({"schema": upgrade_fleet.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "version": "3.1.0", "owner_action": None, "worker_pool": {"online_workers": 0, "versions": []}}).encode(), None  # noqa: E701
                return base8(m, u, h, b, t)
            r8, c8 = upgrade_fleet.run_fleet_upgrade(apply=True, version="3.1.0", cloud_gate_url=url_g, worker_hosts=[HOST_A], worker_token_env_file=env_f, drain_timeout=4, poll_interval=2.0, skip_local=True, skip_doctor=True, run=ok_ssh, http_request=no_rejoin_http, clock=lambda: now8[0], sleep_fn=lambda s: now8.__setitem__(0, now8[0] + s), env={})
            self.assertEqual((c8, r8["ok"], r8["steps"][2]["status"]), (1, False, "worker_pool_not_ready"))
            err_out = io.StringIO()
            with redirect_stderr(err_out):
                self.assertEqual(upgrade.main(["--fleet", "--version", "not-semver"]), 2)
                with self.assertRaises(SystemExit) as abbrev_exc: upgrade.main(["--fl"])  # noqa: E701
            self.assertEqual(abbrev_exc.exception.code, 2)
            self.assertIn("strict semver", err_out.getvalue())


if __name__ == "__main__":
    unittest.main()
