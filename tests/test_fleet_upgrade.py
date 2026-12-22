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
        self.assertEqual((report["steps"][1]["command"], report["steps"][1]["readyz_url"]), (["railway", "redeploy", "--service", "cloud-gate", "--environment", "production", "-y"], "https://gate.example.invalid/readyz"))
        self.assertEqual(report["steps"][2]["commands"][0], ["code-mower", "worker", "self-update", "--apply", "--version", "3.0.0", "--json"])
        self.assertEqual(report["steps"][3]["commands"][0][:6], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--"])
        self.assertEqual(report["steps"][4]["command"], ["code-mower", "doctor", "--fleet", "--json", "--target-version", "3.0.0", "--cloud-gate-url", "https://gate.example.invalid"])
        self.assertIn("Next: rerun with --apply", fleet_upgrade.render_fleet_upgrade_text(report))

    def test_apply_executes_all_steps_polls_readyz_and_verifies_payloads(self) -> None:
        calls: list[tuple[list[str], float | None]] = []
        upd_envs, probes, now = [], [], [0.0]

        def fake_upd(**kw: object) -> dict[str, object]:
            upd_envs.append(kw.get("env"))
            return {"ok": True, "status": "updated", "new_version": "3.0.0", "command": ["uv", "tool", "install", "--reinstall", "code-mower==3.0.0"]}

        def fake_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
            self.assertIs(kw.get("shell"), False)
            calls.append((list(argv), kw.get("timeout") if isinstance(kw.get("timeout"), (int, float)) else None))
            if any("self-update" in a for a in argv): return _proc(argv, 0, stdout=json.dumps({"schema_version": worker_service.SCHEMA_VERSION, "action": "self-update", "ok": True, "after_version": "3.0.0"}))  # noqa: E701
            if any("smoke" in a for a in argv): return _proc(argv, 0, stdout=json.dumps({"schema_version": worker_service.SCHEMA_VERSION, "action": "smoke", "ok": True, "checks": [{"provider": "codex", "ok": True}]}))  # noqa: E701
            if argv[:3] == ["code-mower", "doctor", "--fleet"]: return _proc(argv, 0, stdout=json.dumps({"status": "pass", "summary": {"failures": 0}}))  # noqa: E701
            return _proc(argv, 0, stdout="ok\n")

        def fake_probe(url: str, _timeout: float) -> tuple[int | None, str, str | None]:
            probes.append(url)
            if len(probes) == 1: return 503, "", "HTTP 503"  # noqa: E701
            return 200, json.dumps({"schema": fleet_upgrade.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "profile": "team", "allowlist_count": 3, "owner_action": None}), None

        report = fleet_upgrade.run_fleet_upgrade(version="v3.0.0", railway_service="cloud-gate", railway_env="production", control_plane_url="https://gate.example.invalid", worker_hosts=("local", "ops@worker-1.local"), apply=True, poll_interval=1.0, run=fake_run, http_probe=fake_probe, self_update_fn=fake_upd, env={"PATH": "/usr/bin"}, monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
        self.assertTrue(report["ok"])
        self.assertEqual(((upd_envs[0] or {}).get("UV_NO_CACHE"), len(probes), report["steps"][1]["version_verified"], calls[3][1], report["steps"][-1]["failed"]), ("1", 2, False, runners.REMOTE_UPGRADE_SSH_TIMEOUT, 0))
        self.assertEqual(len(report["warnings"]), 1)

    def test_failures_self_update_refusal_deadline_and_worker_guards(self) -> None:
        rep_ed = fleet_upgrade.run_fleet_upgrade(local_cli=True, skip_doctor=True, apply=True, self_update_fn=lambda **_: (_ for _ in ()).throw(self_update.SelfUpdateError("cannot self-update (editable)")))
        self.assertEqual((rep_ed["ok"], rep_ed["failed_step"]), (False, "local_cli"))
        rep_wrk = fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, version="3.0.0", worker_hosts=("local",), apply=True, run=lambda argv, **_: _proc(argv, 0, stdout=json.dumps({"action": "self-update", "ok": True, "after_version": "2.3.0"})))
        self.assertEqual((rep_wrk["ok"], rep_wrk["failed_step"]), (False, "worker:local"))
        now = [0.0]
        rep_dl = fleet_upgrade.run_fleet_upgrade(local_cli=False, skip_doctor=True, control_plane_url="https://gate.example.invalid", apply=True, timeout=2.0, http_probe=lambda _u, _t: (now.__setitem__(0, now[0] + 5.0), (200, json.dumps({"schema": fleet_upgrade.CLOUD_GATE_HEALTH_SCHEMA, "status": "ok"}), None))[1], monotonic=lambda: now[0], sleep=lambda _: None)
        self.assertEqual((rep_dl["ok"], rep_dl["failed_step"]), (False, "control_plane"))
        rep_doc = fleet_upgrade.run_fleet_upgrade(local_cli=False, apply=True, run=lambda argv, **_: _proc(argv, 1, stdout=json.dumps({"status": "fail", "summary": {"failures": 2}})))
        self.assertEqual((rep_doc["ok"], rep_doc["failed_step"], rep_doc["steps"][0]["failed"]), (False, "doctor", 2))

    def test_strict_validation_and_upgrade_cli_flag_guards(self) -> None:
        for kwargs in ({"version": "--evil"}, {"version": "3.0.0;rm -rf /"}, {"railway_service": "-oProxyCommand=id"}, {"railway_env": "prod"}, {"control_plane_url": "http://remote.example.com"}, {"control_plane_url": "https://user:pass@gate.example.com"}, {"control_plane_url": "https://[bad"}, {"control_plane_url": "https://gate.example.com/a/../b"}, {"worker_hosts": ("-oProxyCommand=id",)}, {"timeout": 0.0}, {"timeout": float("nan")}, {"local_cli": False, "skip_doctor": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(fleet_upgrade.FleetUpgradeError):
                fleet_upgrade.run_fleet_upgrade(**kwargs)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(upgrade.main(["--fleet", "--version", "3.0.0", "--no-local-cli", "--worker-host", "local", "--skip-doctor", "--json"]), 0)
        self.assertEqual([s["step"] for s in json.loads(out.getvalue())["steps"]], ["worker:local"])
        for bad_argv, expected in ((["--no-local-cli"], "require --fleet"), (["--railway-service", "cloud-gate"], "require --fleet"), (["--fleet", "--check"], "cannot be combined"), (["--fleet", "--repo", "/tmp/x"], "cannot be combined")):
            o, e = io.StringIO(), io.StringIO()
            with redirect_stdout(o), redirect_stderr(e): self.assertEqual(upgrade.main(bad_argv), upgrade.EXIT_ERROR)  # noqa: E701
            self.assertIn(expected, e.getvalue())


if __name__ == "__main__":
    unittest.main()
