"""Offline unit tests for `code-mower upgrade --fleet`."""
from __future__ import annotations
import io, json, subprocess, unittest  # noqa: E401
from contextlib import redirect_stderr, redirect_stdout
from code_mower import fleet_upgrade, runners, self_update, upgrade, worker_service

def _proc(argv: list[str], rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr=stderr)

class FleetUpgradeTests(unittest.TestCase):
    def test_dry_run_default_plans_all_steps_without_executing(self) -> None:
        calls: list[list[str]] = []
        report = fleet_upgrade.run_fleet_upgrade(version="3.0.0", railway_service="cloud-gate", railway_env="production", control_plane_url="https://gate.example.invalid/", worker_hosts=("local", "ops@mac-studio.local"), run=lambda argv, **_: (calls.append(argv), _proc(argv))[1])
        self.assertEqual((calls, report["ok"], report["mode"]), ([], True, "dry_run"))
        self.assertEqual([s["step"] for s in report["steps"]], ["local_cli", "railway", "worker:local", "worker:ops@mac-studio.local", "doctor"])
        self.assertEqual((report["steps"][0]["command"], report["steps"][0]["env_overrides"]["UV_NO_CACHE"]), (["code-mower", "self-update", "--version", "3.0.0", "--skip-runner-venv", "--json"], "1"))
        self.assertEqual((report["steps"][1]["command"], report["steps"][1]["readyz_url"]), (["railway", "redeploy", "--service", "cloud-gate", "--environment", "production", "--from-source", "-y", "--json"], "https://gate.example.invalid/readyz"))
        self.assertEqual(report["steps"][2]["commands"][0], ["code-mower", "worker", "self-update", "--apply", "--version", "3.0.0", "--json"])
        self.assertEqual(report["steps"][3]["commands"][0][:6], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--"])
        self.assertEqual(report["steps"][4]["command"], ["code-mower", "doctor", "--fleet", "--json", "--target-version", "3.0.0", "--cloud-gate-url", "https://gate.example.invalid"])
        self.assertIn("Next: rerun with --apply", fleet_upgrade.render_fleet_upgrade_text(report))

    def test_apply_verifies_railway_domain_deploy_id_upgraded_cli_and_timeouts(self) -> None:
        calls, cli_timeouts, probes, dep_polls, now = [], [], [], [0], [0.0]
        def fake_upd(**kw: object) -> dict[str, object]:
            kw["run"](["uv", "tool", "install"], shell=False, timeout=300.0)
            return {"ok": True, "status": "updated", "new_version": "3.0.0", "executable": "/opt/cm/bin/code-mower", "command": ["uv", "tool", "install"]}
        def fake_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            self.assertIs(kw.get("shell"), False)
            t = kw.get("timeout") if isinstance(kw.get("timeout"), (int, float)) else None
            if argv[:2] == ["uv", "tool"]: cli_timeouts.append(t)  # noqa: E701
            else: calls.append((list(argv), t))  # noqa: E701
            if argv[:3] == ["railway", "domain", "list"]: return _proc(argv, 0, stdout=json.dumps({"serviceDomains": [{"domain": "gate.example.invalid"}]}))  # noqa: E701
            if argv[:2] == ["railway", "redeploy"]: return _proc(argv, 0, stdout=json.dumps({"id": "dep-new"}))  # noqa: E701
            if argv[:3] == ["railway", "deployment", "list"]:
                dep_polls[0] += 1
                rows = [[{"id": "dep-old", "status": "SUCCESS"}], [{"id": "dep-other", "status": "SUCCESS"}, {"id": "dep-new", "status": "BUILDING"}], [{"id": "dep-other", "status": "SUCCESS"}, {"id": "dep-new", "status": "SUCCESS"}]]
                return _proc(argv, 0, stdout=json.dumps(rows[min(dep_polls[0] - 1, 2)]))
            if any("self-update" in a for a in argv): return _proc(argv, 0, stdout=json.dumps({"schema_version": worker_service.SCHEMA_VERSION, "action": "self-update", "ok": True, "after_version": "3.0.0"}))  # noqa: E701
            if any("smoke" in a for a in argv): return _proc(argv, 0, stdout=json.dumps({"schema_version": worker_service.SCHEMA_VERSION, "action": "smoke", "ok": True, "checks": [{"provider": "codex", "ok": True}]}))  # noqa: E701
            if "doctor" in argv: return _proc(argv, 0, stdout=json.dumps({"status": "pass", "summary": {"failures": 0}}))  # noqa: E701
            return _proc(argv, 0, stdout="ok\n")
        def fake_probe(url: str, _t: float) -> tuple[int | None, str, str | None]:
            probes.append(url)
            return (503, "", "HTTP 503") if len(probes) == 1 else (200, json.dumps({"schema": fleet_upgrade.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "profile": "team", "allowlist_count": 3, "owner_action": None}), None)
        report = fleet_upgrade.run_fleet_upgrade(version="v3.0.0", railway_service="cloud-gate", railway_env="production", control_plane_url="https://gate.example.invalid", worker_hosts=("local", "ops@worker-1.local"), apply=True, timeout=25.0, poll_interval=1.0, run=fake_run, http_probe=fake_probe, self_update_fn=fake_upd, env={"PATH": "/usr/bin"}, monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
        self.assertTrue(report["ok"])
        self.assertEqual((cli_timeouts, dep_polls[0], report["steps"][1]["deployment_id"], report["steps"][2]["commands"][0][0], report["steps"][-1]["command"][0], len(probes)), ([25.0], 3, "dep-new", "/opt/cm/bin/code-mower", "/opt/cm/bin/code-mower", 2))
        rep_def = fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, worker_hosts=("ops@worker-1.local",), apply=True, run=fake_run, monotonic=lambda: 0.0)
        self.assertEqual((rep_def["ok"], calls[-1][1]), (True, runners.REMOTE_UPGRADE_SSH_TIMEOUT))

    def test_railway_domain_baseline_budget_and_failure_guards(self) -> None:
        dom_calls: list[list[str]] = []
        rep_dom = fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, railway_service="cloud-gate", railway_env="production", control_plane_url="https://gate.example.invalid", apply=True, run=lambda argv, **_: (dom_calls.append(argv), _proc(argv, 0, stdout=json.dumps({"serviceDomains": [{"domain": "other.example.invalid"}]})))[1])
        self.assertEqual((rep_dom["ok"], rep_dom["failed_step"], len(dom_calls)), (False, "railway", 1))
        base_calls: list[list[str]] = []
        rep_base = fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, railway_service="cloud-gate", worker_hosts=("local",), apply=True, run=lambda argv, **_: (base_calls.append(argv), _proc(argv, 1, stderr="auth error"))[1])
        self.assertEqual((rep_base["ok"], rep_base["failed_step"], len(base_calls)), (False, "railway", 1))
        t_now, polls, calls = [0.0], [0], []
        def fail_or_slow(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if argv[:2] == ["railway", "redeploy"]: return _proc(argv, 0, stdout=json.dumps({"id": "dep-bad"}))  # noqa: E701
            if argv[:3] == ["railway", "deployment", "list"]:
                polls[0] += 1
                return _proc(argv, 0, stdout=json.dumps([{"id": "dep-old" if polls[0] == 1 else "dep-bad", "status": "SUCCESS" if polls[0] == 1 else "FAILED"}]))
            return _proc(argv, 0)
        rep_fail = fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, version="3.0.0", railway_service="cloud-gate", worker_hosts=("local",), apply=True, timeout=5.0, poll_interval=1.0, run=fail_or_slow, monotonic=lambda: t_now[0], sleep=lambda s: t_now.__setitem__(0, t_now[0] + s))
        self.assertEqual((rep_fail["ok"], rep_fail["failed_step"], len(calls)), (False, "railway", 3))
        rep_noid = fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, railway_service="cloud-gate", apply=True, run=lambda argv, **_: _proc(argv, 0, stdout=json.dumps([{"id": "dep-old", "status": "SUCCESS"}]) if argv[:3] == ["railway", "deployment", "list"] else "{}"))
        self.assertEqual((rep_noid["ok"], rep_noid["failed_step"]), (False, "railway"))
        now2 = [0.0]
        self.assertTrue(fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, control_plane_url="https://gate.example.invalid", apply=True, timeout=2.0, http_probe=lambda _u, _t: (now2.__setitem__(0, now2[0] + 2.5), (200, json.dumps({"schema": fleet_upgrade.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok"}), None))[1], monotonic=lambda: now2[0], sleep=lambda _: None)["ok"])
        rep_ed = fleet_upgrade.run_fleet_upgrade(local_cli=True, skip_doctor=True, apply=True, self_update_fn=lambda **_: (_ for _ in ()).throw(self_update.SelfUpdateError("editable")))
        rep_wrk = fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, version="3.0.0", worker_hosts=("local",), apply=True, run=lambda argv, **_: _proc(argv, 0, stdout=json.dumps({"action": "self-update", "ok": True, "dry_run": True, "after_version": "3.0.0"})))
        rep_doc = fleet_upgrade.run_fleet_upgrade(local_cli=False, apply=True, run=lambda argv, **_: _proc(argv, 1, stdout=json.dumps({"status": "fail", "summary": {"failures": 2}})))
        self.assertEqual([(r["ok"], r["failed_step"]) for r in (rep_ed, rep_wrk, rep_doc)], [(False, "local_cli"), (False, "worker:local"), (False, "doctor")])

    def test_strict_validation_and_upgrade_cli_flag_guards(self) -> None:
        for kwargs in ({"version": "--evil"}, {"version": "3.0.0;rm -rf /"}, {"railway_service": "-oProxyCommand=id"}, {"railway_env": "prod"}, {"railway_service": "svc", "control_plane_url": "https://gate.example.invalid"}, {"control_plane_url": "http://remote.example.com"}, {"control_plane_url": "https://user:pass@gate.example.com"}, {"control_plane_url": "https://[bad"}, {"control_plane_url": "https://gate.example.com/a/../b"}, {"worker_hosts": ("-oProxyCommand=id",)}, {"timeout": 0.0}, {"timeout": float("nan")}, {"local_cli": False, "skip_doctor": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(fleet_upgrade.FleetUpgradeError): fleet_upgrade.run_fleet_upgrade(**kwargs)  # noqa: E701
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err): self.assertEqual(upgrade.main(["--fleet", "--version", "3.0.0", "--no-local-cli", "--worker-host", "local", "--skip-doctor", "--json"]), 0)  # noqa: E701
        self.assertEqual([s["step"] for s in json.loads(out.getvalue())["steps"]], ["worker:local"])
        for bad_argv, expected in ((["--no-local-cli"], "require --fleet"), (["--railway-service", "cloud-gate"], "require --fleet"), (["--fleet", "--check"], "cannot be combined"), (["--fleet", "--repo", "/tmp/x"], "cannot be combined")):
            o, e = io.StringIO(), io.StringIO()
            with redirect_stdout(o), redirect_stderr(e): self.assertEqual(upgrade.main(bad_argv), upgrade.EXIT_ERROR)  # noqa: E701
            self.assertIn(expected, e.getvalue())


if __name__ == "__main__": unittest.main()  # noqa: E701
