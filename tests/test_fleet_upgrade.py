"""Offline unit tests for `code-mower upgrade --fleet`."""
from __future__ import annotations
import inspect, io, json, subprocess, unittest  # noqa: E401
from contextlib import redirect_stderr, redirect_stdout
from code_mower import fleet_upgrade, runners, self_update, upgrade, worker_service
def _proc(argv: list[str], rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]: return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr=stderr)  # noqa: E704
_SHA = "a" * 40
class FleetUpgradeTests(unittest.TestCase):
    def test_dry_run_default_plans_all_steps_without_executing(self) -> None:
        calls: list[list[str]] = []
        report = fleet_upgrade.run_fleet_upgrade(version="3.0.0", railway_service="cloud-gate", railway_env="production", railway_commit=_SHA, control_plane_url="https://gate.example.invalid/", worker_hosts=("local", "ops@mac-studio.local"), run=lambda argv, **_: (calls.append(argv), _proc(argv))[1])
        self.assertEqual((calls, report["ok"], report["mode"], [s["step"] for s in report["steps"]]), ([], True, "dry_run", ["local_cli", "railway", "worker:local", "worker:ops@mac-studio.local", "doctor"]))
        self.assertEqual((report["steps"][0]["command"], report["steps"][0]["env_overrides"]["UV_NO_CACHE"], report["steps"][1]["command"], report["steps"][1]["readyz_url"]), (["code-mower", "self-update", "--version", "3.0.0", "--skip-runner-venv", "--json"], "1", ["railway", "redeploy", "--service", "cloud-gate", "--environment", "production", "--commit", _SHA, "-y", "--json"], "https://gate.example.invalid/readyz"))
        self.assertEqual((report["steps"][2]["commands"][:2], report["steps"][3]["commands"][0][:6], report["steps"][4]["command"]), ([["code-mower", "worker", "service", "status", "--json"], ["code-mower", "worker", "self-update", "--apply", "--version", "3.0.0", "--json"]], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--"], ["code-mower", "doctor", "--fleet", "--json", "--target-version", "3.0.0", "--cloud-gate-url", "https://gate.example.invalid"]))
        self.assertIn("Next: rerun with --apply", fleet_upgrade.render_fleet_upgrade_text(report))
    def test_apply_verifies_railway_domain_deploy_id_version_upgraded_cli_and_timeouts(self) -> None:
        calls, probes, dep_polls, now = [], [], [0], [0.0]
        def fake_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            self.assertIs(kw.get("shell"), False)
            t = kw.get("timeout") if isinstance(kw.get("timeout"), (int, float)) else None
            calls.append((list(argv), t))
            if "self-update" in argv and "worker" not in argv: return _proc(argv, 0, stdout=json.dumps({"ok": True, "status": "updated", "new_version": "3.0.0", "executable": "/opt/cm/bin/code-mower"}))  # noqa: E701
            if argv[:3] == ["railway", "domain", "list"]: return _proc(argv, 0, stdout=json.dumps({"serviceDomains": [{"domain": "gate.example.invalid"}]}))  # noqa: E701
            if argv[:2] == ["railway", "redeploy"]: return _proc(argv, 0, stdout=json.dumps({"id": "dep-new"}))  # noqa: E701
            if argv[:3] == ["railway", "deployment", "list"]:
                dep_polls[0] += 1
                rows = [[{"id": "dep-old", "status": "SUCCESS"}], [{"id": "dep-other", "status": "SUCCESS", "meta": {"commitHash": "b" * 40}}, {"id": "dep-new", "status": "BUILDING", "meta": {"commitHash": _SHA}}], [{"id": "dep-other", "status": "SUCCESS", "meta": {"commitHash": "b" * 40}}, {"id": "dep-new", "status": "SUCCESS", "meta": {"commitHash": _SHA}}]]
                return _proc(argv, 0, stdout=json.dumps(rows[min(dep_polls[0] - 1, 2)]))
            if any("status" in a for a in argv): return _proc(argv, 0, stdout=json.dumps({"schema_version": worker_service.SCHEMA_VERSION, "action": "service.status", "ok": True, "healthy": True, "running": True, "lanes": ["claude", "codex"], "version": "3.0.0", "control_plane_url": "https://gate.example.invalid"}))  # noqa: E701
            if any("self-update" in a for a in argv): return _proc(argv, 0, stdout=json.dumps({"schema_version": worker_service.SCHEMA_VERSION, "action": "self-update", "ok": True, "after_version": "3.0.0", "restart": {"ok": True, "restarted": True}, "update": {"daemon_python": "/opt/worker venv/bin/python"}}))  # noqa: E701
            if any("smoke" in a for a in argv): return _proc(argv, 0, stdout=json.dumps({"schema_version": worker_service.SCHEMA_VERSION, "action": "smoke", "ok": True, "lanes": ["claude", "codex"], "checks": [{"provider": "claude", "ok": True, "status": "ok"}, {"provider": "codex", "ok": True, "status": "ok"}], "summary": {"total": 2, "passed": 2, "failed": 0}}))  # noqa: E701
            if "doctor" in argv: return _proc(argv, 0, stdout=json.dumps({"status": "pass", "summary": {"failures": 0}}))  # noqa: E701
            return _proc(argv, 0, stdout="ok\n")
        def fake_probe(url: str, _t: float) -> tuple[int | None, str, str | None]:
            probes.append(url)
            ver = "2.3.0" if len(probes) == 1 else "3.0.0"
            wp = {"online_workers": 2, "versions": ["2.3.0", "3.0.0"] if len(probes) <= 3 else ["3.0.0"]}
            return 200, json.dumps({"schema": fleet_upgrade.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "version": ver, "profile": "team", "allowlist_count": 3, "owner_action": None, "worker_pool": wp}), None
        report = fleet_upgrade.run_fleet_upgrade(version="v3.0.0", railway_service="cloud-gate", railway_env="production", railway_commit=_SHA, control_plane_url="https://gate.example.invalid", worker_hosts=("local", "ops@10.0.0.5"), apply=True, timeout=25.0, poll_interval=1.0, run=fake_run, http_probe=fake_probe, which=lambda _: "/usr/local/bin/code-mower", env={"PATH": "/usr/bin"}, monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
        self.assertTrue(report["ok"])
        self.assertEqual((calls[3][1], dep_polls[0], report["steps"][1]["deployment_id"], report["steps"][1]["version_verified"], report["steps"][2]["commands"][1][0], report["steps"][2]["commands"][2][0], report["steps"][2]["commands"][2][report["steps"][2]["commands"][2].index("--timeout") + 1], "'/opt/worker venv/bin/python'" in report["steps"][3]["commands"][2][-1], report["steps"][-1]["command"][0], len(probes)), (25.0, 3, "dep-new", True, "/opt/cm/bin/code-mower", "/opt/worker venv/bin/python", "12.5", True, "/opt/cm/bin/code-mower", 4))
        rep_noup = fleet_upgrade.run_fleet_upgrade(version="3.0.0", local_cli=False, skip_doctor=False, worker_hosts=("ops@worker-1.local",), apply=True, run=fake_run, which=lambda _: "/opt/existing/code-mower", monotonic=lambda: 0.0)
        self.assertEqual((rep_noup["ok"], calls[-2][1], "--timeout 120" in rep_noup["steps"][0]["commands"][1][-1], rep_noup["steps"][-1]["command"][0].startswith("/")), (True, runners.REMOTE_UPGRADE_SSH_TIMEOUT, True, True))
    def test_railway_version_domain_baseline_and_failure_guards(self) -> None:
        dom_calls: list[list[str]] = []
        rep_dom = fleet_upgrade.run_fleet_upgrade(version="3.0.0", local_cli=False, skip_doctor=True, railway_service="cloud-gate", railway_env="production", railway_commit=_SHA, control_plane_url="https://gate.example.invalid", apply=True, run=lambda argv, **_: (dom_calls.append(argv), _proc(argv, 0, stdout=json.dumps({"serviceDomains": [{"domain": "other.example.invalid"}]})))[1])
        self.assertEqual((rep_dom["ok"], rep_dom["failed_step"], len(dom_calls)), (False, "railway", 1))
        now_v, f_cnt = [0.0], [0]
        rep_nover = fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, version="3.0.0", control_plane_url="https://gate.example.invalid", apply=True, timeout=2.0, poll_interval=2.0, http_probe=lambda _u, _t: (f_cnt.__setitem__(0, f_cnt[0] + 1), (200, json.dumps({"schema": fleet_upgrade.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok"}), None))[1], monotonic=lambda: now_v[0], sleep=lambda s: now_v.__setitem__(0, now_v[0] + s))
        self.assertEqual((rep_nover["ok"], rep_nover["failed_step"], f_cnt[0]), (False, "control_plane", 2))
        self.assertIn("omitted version", rep_nover["steps"][0]["error"])
        self.assertTrue(fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, version="3.0.0", skip_version_check=True, control_plane_url="https://gate.example.invalid", apply=True, timeout=2.0, http_probe=lambda _u, _t: (200, json.dumps({"schema": fleet_upgrade.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok"}), None), monotonic=lambda: 0.0, sleep=lambda _: None)["ok"])
        rep_base = fleet_upgrade.run_fleet_upgrade(version="3.0.0", local_cli=False, skip_doctor=True, railway_service="cloud-gate", railway_env="production", railway_commit=_SHA, control_plane_url="https://gate.example.invalid", worker_hosts=("local",), apply=True, run=lambda argv, **_: _proc(argv, 0, stdout=json.dumps({"serviceDomains": [{"domain": "gate.example.invalid"}]})) if argv[:3] == ["railway", "domain", "list"] else (_proc(argv, 0, stdout=json.dumps({"action": "service.status", "ok": True, "control_plane_url": "https://gate.example.invalid"})) if "status" in argv else _proc(argv, 1, stderr="auth error")))
        noid_polls = [0]
        def noid_run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if argv[:3] == ["railway", "domain", "list"]: return _proc(argv, 0, stdout=json.dumps({"serviceDomains": [{"domain": "gate.example.invalid"}]}))  # noqa: E701
            if argv[:2] == ["railway", "redeploy"]: return _proc(argv, 0, stdout="{}")  # noqa: E701
            noid_polls[0] += 1
            return _proc(argv, 0, stdout=json.dumps([[{"id": "dep-old", "status": "SUCCESS", "createdAt": "2020-01-01T00:00:00Z"}], [{"id": "dep-stale", "status": "SUCCESS", "createdAt": "2020-01-01T00:00:00Z", "meta": {"commitHash": _SHA}}, {"id": "dep-a", "status": "BUILDING", "createdAt": "2099-01-01T00:00:00Z", "meta": {"commitHash": _SHA}}], [{"id": "dep-a", "status": "SUCCESS", "createdAt": "2099-01-01T00:00:00Z", "meta": {"commitHash": _SHA}}, {"id": "dep-b", "status": "BUILDING", "createdAt": "2099-01-01T00:00:01Z", "meta": {"commitHash": _SHA}}]][min(noid_polls[0] - 1, 2)]))
        rep_ambig = fleet_upgrade.run_fleet_upgrade(version="3.0.0", local_cli=False, skip_doctor=True, railway_service="cloud-gate", railway_env="production", railway_commit=_SHA, control_plane_url="https://gate.example.invalid", apply=True, poll_interval=0.0, run=noid_run, monotonic=lambda: 0.0, sleep=lambda _: None)
        cmm_n = [0]
        rep_cmm = fleet_upgrade.run_fleet_upgrade(version="3.0.0", local_cli=False, skip_doctor=True, railway_service="cloud-gate", railway_env="production", railway_commit=_SHA, control_plane_url="https://gate.example.invalid", apply=True, poll_interval=0.0, run=lambda argv, **_: _proc(argv, 0, stdout=json.dumps({"serviceDomains": [{"domain": "gate.example.invalid"}]})) if argv[:3] == ["railway", "domain", "list"] else (_proc(argv, 0, stdout=json.dumps({"id": "dep-bad"})) if argv[:2] == ["railway", "redeploy"] else (cmm_n.__setitem__(0, cmm_n[0] + 1), _proc(argv, 0, stdout=json.dumps([{"id": "dep-old", "status": "SUCCESS"}] if cmm_n[0] == 1 else [{"id": "dep-bad", "status": "SUCCESS", "meta": {"commitHash": "b" * 40}}])))[1]), monotonic=lambda: 0.0, sleep=lambda _: None)
        self.assertEqual(("ambiguous Railway rollout: 2 concurrent" in rep_ambig["steps"][0]["error"], "commit mismatch" in rep_cmm["steps"][0]["error"]), (True, True))
        wcp_calls: list[list[str]] = []
        rep_wcp = fleet_upgrade.run_fleet_upgrade(version="3.0.0", local_cli=True, skip_doctor=True, control_plane_url="https://gate.example.invalid", worker_hosts=("local",), apply=True, run=lambda argv, **_: (wcp_calls.append(argv), _proc(argv, 0, stdout=json.dumps({"action": "service.status", "ok": True, "control_plane_url": "https://other.example.invalid"})))[1])
        rep_rst = fleet_upgrade.run_fleet_upgrade(version="3.0.0", local_cli=False, skip_doctor=True, worker_hosts=("local",), apply=True, run=lambda argv, **_: _proc(argv, 0, stdout=json.dumps({"action": "self-update", "ok": True, "after_version": "3.0.0"})))
        rep_smk = fleet_upgrade.run_fleet_upgrade(version="3.0.0", local_cli=False, skip_doctor=True, worker_hosts=("local",), apply=True, run=lambda argv, **_: _proc(argv, 0, stdout=json.dumps({"action": "self-update", "ok": True, "after_version": "3.0.0", "restart": {"ok": True, "restarted": True}})) if "self-update" in argv else _proc(argv, 1, stdout=json.dumps({"action": "smoke", "ok": False, "checks": [{"provider": "claude", "ok": False, "status": "auth_error", "detail": "token expired"}]})))
        rep_smk_inc = fleet_upgrade.run_fleet_upgrade(version="3.0.0", local_cli=False, skip_doctor=True, worker_hosts=("local",), apply=True, run=lambda argv, **_: _proc(argv, 0, stdout=json.dumps({"action": "self-update", "ok": True, "after_version": "3.0.0", "restart": {"ok": True, "restarted": True}})) if "self-update" in argv else _proc(argv, 0, stdout=json.dumps({"action": "smoke", "ok": True, "checks": [{"ok": True, "status": "ok"}]})))
        self.assertEqual((len(wcp_calls), "control_plane_url mismatch" in rep_wcp["steps"][0]["error"], "restart" in rep_rst["steps"][0]["error"], "claude:auth_error" in rep_smk["steps"][0]["error"], "provider identity" in rep_smk_inc["steps"][0]["error"]), (1, True, True, True, True))
        rep_ed = fleet_upgrade.run_fleet_upgrade(local_cli=True, skip_doctor=True, apply=True, self_update_fn=lambda **kw: (self.assertTrue(kw.keys() <= inspect.signature(self_update.run_self_update).parameters.keys()), (_ for _ in ()).throw(self_update.SelfUpdateError("editable")))[1])
        rep_wrk = fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, version="3.0.0", worker_hosts=("local",), apply=True, run=lambda argv, **_: _proc(argv, 0, stdout=json.dumps({"action": "self-update", "ok": True, "dry_run": True, "after_version": "3.0.0"})))
        rep_doc = fleet_upgrade.run_fleet_upgrade(local_cli=False, apply=True, run=lambda argv, **_: _proc(argv, 1, stdout=json.dumps({"status": "fail", "summary": {"failures": 2}})))
        self.assertEqual([(r["ok"], r["failed_step"]) for r in (rep_base, rep_ambig, rep_wcp, rep_smk, rep_smk_inc, rep_ed, rep_wrk, rep_doc)], [(False, "railway"), (False, "railway"), (False, "worker:local"), (False, "worker:local"), (False, "worker:local"), (False, "local_cli"), (False, "worker:local"), (False, "doctor")])
    def test_strict_validation_and_upgrade_cli_flag_guards(self) -> None:
        for kwargs in ({"version": "--evil"}, {"version": "3.0.0;rm -rf /"}, {"railway_service": "-oProxyCommand=id"}, {"railway_env": "prod"}, {"railway_commit": _SHA}, {"railway_service": "svc", "railway_env": "prod", "railway_commit": "badsha", "version": "3.0.0", "control_plane_url": "https://gate.example.invalid"}, {"railway_service": "svc"}, {"worker_hosts": ("local",)}, {"railway_service": "svc", "railway_env": "prod", "version": "3.0.0", "control_plane_url": "https://gate.example.invalid"}, {"railway_service": "svc", "railway_env": "prod", "railway_commit": _SHA, "version": "3.0.0", "control_plane_url": "https://gate.example.invalid", "skip_version_check": True}, {"control_plane_url": "http://remote.example.com"}, {"control_plane_url": "https://user:pass@gate.example.com"}, {"control_plane_url": "https://[bad"}, {"control_plane_url": "https://gate.example.com/a/../b"}, {"worker_hosts": ("-oProxyCommand=id",)}, {"timeout": 0.0}, {"timeout": float("nan")}, {"local_cli": False, "skip_doctor": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(fleet_upgrade.FleetUpgradeError): fleet_upgrade.run_fleet_upgrade(**kwargs)  # noqa: E701
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err): self.assertEqual(upgrade.main(["--fleet", "--version", "3.0.0", "--no-local-cli", "--worker-host", "local", "--skip-doctor", "--json"]), 0)  # noqa: E701
        self.assertEqual([s["step"] for s in json.loads(out.getvalue())["steps"]], ["worker:local"])
        for bad_argv, expected in ((["--no-local-cli"], "require --fleet"), (["--railway-service", "cloud-gate"], "require --fleet"), (["--fleet", "--check"], "cannot be combined"), (["--fleet", "--repo", "/tmp/x"], "cannot be combined")):
            o, e = io.StringIO(), io.StringIO()
            with redirect_stdout(o), redirect_stderr(e): self.assertEqual(upgrade.main(bad_argv), upgrade.EXIT_ERROR)  # noqa: E701
            self.assertIn(expected, e.getvalue())
if __name__ == "__main__": unittest.main()  # noqa: E701
