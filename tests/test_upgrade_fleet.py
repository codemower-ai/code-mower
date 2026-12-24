"""Offline unit tests for `code_mower.upgrade_fleet` and `upgrade --fleet` CLI wiring."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

if str(p := Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(p))

from code_mower import doctor_fleet, upgrade, upgrade_fleet, worker, worker_drain, worker_service  # noqa: E402

SECRET_TOKEN = "cmw-fleet-tok-99"
DRAIN_TOKEN = "drain-cas-tok-" + ("8" * 16)
DRAIN_ID = hashlib.sha256(DRAIN_TOKEN.encode("ascii")).hexdigest()[:16]
GATE_URL = "https://gate.example.com"


def _readyz(ver: str = "3.2.0", status: str = "ok") -> bytes:
    return json.dumps({"schema": doctor_fleet.CLOUD_GATE_HEALTH_SCHEMA, "status": status, "version": ver}).encode("utf-8")


def _wrow(wid: str = "mac-1", ver: str = "3.1.0", seen: float = 100.0, *, draining: bool = False) -> dict[str, Any]:
    return {"worker_id": wid, "status": "online", "stale": False, "version": ver, "last_seen_at": seen, "in_flight_jobs": 0, "active_jobs": 0, "draining": draining, "drained": draining}


def _wsnap(workers: list[dict[str, Any]], *, draining: list[dict[str, Any]] | None = None, g: bool = False) -> dict[str, Any]:
    return {"schema": worker_drain.WORKER_STATUS_SCHEMA, "ok": True, "draining": g, "global_draining": g, "drained": g, "in_flight_jobs": 0, "online_workers": len(workers), "draining_workers": list(draining or ()), "workers": workers}


class UpgradeFleetTests(unittest.TestCase):
    def test_dry_run_and_shared_local_venv_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            plist = home / worker_service.DEFAULT_PLIST_REL
            plist.parent.mkdir(parents=True)
            shared_py = home / "venv" / "bin" / "python"
            shared_py.parent.mkdir(parents=True)
            (home / "venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            shared_py.write_text("", encoding="utf-8")
            other_py = home / "other-venv" / "bin" / "python"
            other_py.parent.mkdir(parents=True)
            (home / "other-venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            other_py.symlink_to(shared_py)
            plist.write_bytes(plistlib.dumps({"Label": worker_service.LAUNCHAGENT_LABEL, "ProgramArguments": [str(shared_py), "-P", "-m", "code_mower.worker"]}))
            os.chmod(plist, 0o600)
            cfg = home / "fleet.json"
            cfg.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL}), encoding="utf-8")

            # Shared venv fails closed EVEN with --skip-worker, while distinct venvs sharing a base interpreter symlink are allowed.
            for sw_flag in (False, True):
                with self.assertRaisesRegex(ValueError, "share the same Python environment"):
                    upgrade_fleet.run_fleet_upgrade_orchestrator(apply=False, version="3.2.0", fleet_config=cfg, skip_worker=sw_flag, cli_python=shared_py, self_update_fn=lambda **_kw: {"ok": True, "status": "dry_run"}, env={"HOME": str(home)}, home=home)

            rep_sep = upgrade_fleet.run_fleet_upgrade_orchestrator(apply=False, version="3.2.0", fleet_config=cfg, cli_python=other_py, self_update_fn=lambda **_kw: {"ok": True, "status": "dry_run"}, env={"HOME": str(home)}, home=home)
            self.assertEqual((rep_sep["ok"], [s["status"] for s in rep_sep["steps"]]), (True, ["planned", "planned", "planned", "planned"]))

            # Implicit latest version ahead of PyPI fails closed against downgrading local CLI.
            with self.assertRaisesRegex(ValueError, "ahead of target 0.0.1"):
                upgrade_fleet.run_fleet_upgrade_orchestrator(apply=False, fleet_config=cfg, fetch_version=lambda: "0.0.1", cli_python=other_py, env={"HOME": str(home)}, home=home)

            rep = upgrade_fleet.run_fleet_upgrade_orchestrator(apply=False, version="3.2.0", fleet_config=cfg, skip_local=True, cli_python=shared_py, env={"HOME": str(home)}, home=home)
            self.assertEqual((rep["ok"], rep["mode"], [s["status"] for s in rep["steps"]]), (True, "dry-run", ["planned", "skipped", "planned", "planned"]))
            self.assertIn("Code Mower upgrade --fleet (dry-run)", upgrade_fleet.render_fleet_upgrade_text(rep))

            # Unreadable/corrupt local worker plist fails closed rather than bypassing shared-venv guard.
            plist.write_text("not-a-plist", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unable to inspect local worker LaunchAgent plist"):
                upgrade_fleet.run_fleet_upgrade_orchestrator(apply=False, version="3.2.0", fleet_config=cfg, cli_python=other_py, env={"HOME": str(home)}, home=home)

    def test_apply_happy_path_ordering_and_secret_scrubbing(self) -> None:
        order: list[str] = []
        seen_reason, polls, now = [""], [0], [0.0]
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = home / "fleet.json"
            cfg.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL, "runners_host": "mac-mini.local"}), encoding="utf-8")

            def _status(*_a: Any, **_kw: Any) -> dict[str, Any]:
                polls[0] += 1
                d_mk = [{"worker_id": "*", "reason": seen_reason[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}]
                if "drain" not in order:
                    return _wsnap([_wrow("mac-1", "3.1.0", 95.0)])
                if "worker_update:mac-mini.local" not in order:
                    return _wsnap([_wrow("mac-1", "3.1.0", 98.0 + polls[0] * 2.0, draining=True)], draining=d_mk, g=True)
                if "resume" not in order:
                    return _wsnap([_wrow("mac-1", "3.2.0", 120.0 + polls[0] * 2.0, draining=True)], draining=d_mk, g=True)
                return _wsnap([_wrow("mac-1", "3.2.0", 160.0 + polls[0] * 5.0)])

            rep = upgrade_fleet.run_fleet_upgrade_orchestrator(
                apply=True, version="3.2.0", fleet_config=cfg,
                env={"HOME": str(home), worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}, home=home,
                self_update_fn=lambda **kw: (order.append("local_cli"), {"ok": True, "status": "updated", "new_version": kw["version"]})[1],
                http_get=lambda url, _h, _t: (order.append("cloud_gate"), (200, _readyz("3.2.0"), None))[1],
                worker_status_fn=lambda **_kw: {"ok": True, "healthy": True, "running": True, "version": "3.1.0", "worker_id": "mac-1", "control_plane_url": GATE_URL, "control_plane_auth_ready": True, "control_plane_checked": True, "control_plane_ok": True, "control_plane": {"ok": True, "worker_status": {"ok": True, "worker_online": True}}},
                drain_fn=lambda *_a, **kw: (order.append("drain"), seen_reason.__setitem__(0, kw["reason"]), {"ok": True, "worker_id": "*", "draining": True, "drained": True, "in_flight_jobs": 0, "reason": kw["reason"], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID, "drain_token": DRAIN_TOKEN})[2],
                worker_update_fn=lambda **kw: (order.append(f"worker_update:{kw['host']}"), {"ok": True, "status": "updated", "host": kw["host"], "before_version": "3.1.0", "after_version": "3.2.0", "restart": {"ok": True, "restarted": True}, "service": {"ok": True, "healthy": True, "running": True, "version": "3.2.0", "worker_id": "mac-1", "control_plane_url": GATE_URL, "control_plane_auth_ready": True}})[1],
                resume_fn=lambda *_a, **_kw: (order.append("resume"), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1],
                status_fn=_status,
                doctor_fn=lambda **kw: (order.append(f"doctor:{kw['worker_host']}"), doctor_fleet.FleetReport("3.2.0", None, (), (), 5))[1],
                sleep=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0],
            )
            self.assertEqual((rep["ok"], rep["status"], order), (True, "upgraded", ["cloud_gate", "local_cli", "drain", "worker_update:mac-mini.local", "resume", "doctor:mac-mini.local"]))
            rendered = json.dumps(rep) + upgrade_fleet.render_fleet_upgrade_text(rep)
            for secret in (SECRET_TOKEN, DRAIN_TOKEN):
                self.assertNotIn(secret, rendered)

    def test_scoped_gate_discovery_preflight_abort_and_cloud_gate_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            wenv = home / worker.DEFAULT_WORKER_ENV_REL
            wenv.parent.mkdir(parents=True)
            wenv.write_text(f"CODE_MOWER_CONTROL_PLANE_URL=https://ambient.example.com\n{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n", encoding="utf-8")
            os.chmod(wenv, 0o600)
            cfg = home / "custom-fleet.json"
            cfg.write_text(json.dumps({"repos": []}), encoding="utf-8")
            # Explicit --fleet-config must NOT fall back to ambient CODE_MOWER_CLOUD_GATE_URL or ~/.code-mower/worker.env.
            with self.assertRaisesRegex(ValueError, "cloud_gate_url is required"):
                upgrade_fleet.run_fleet_upgrade_orchestrator(
                    apply=False, version="3.2.0", fleet_config=cfg,
                    env={"HOME": str(home), "CODE_MOWER_CLOUD_GATE_URL": "https://ambient-env.example.com"}, home=home,
                )
            with self.assertRaisesRegex(ValueError, "control-plane URL is required in selected --fleet-config"):
                upgrade_fleet.run_fleet_upgrade_orchestrator(
                    apply=False, version="3.2.0", fleet_config=cfg, skip_cloud_gate=True,
                    env={"HOME": str(home), "CODE_MOWER_CLOUD_GATE_URL": "https://ambient-env.example.com"}, home=home,
                )

            cfg.write_text(json.dumps({"repos": [], "cloud_gate_url": GATE_URL}), encoding="utf-8")
            # Explicit --env-file or ambient default worker.env targeting a different/unspecified control plane is rejected before sending credentials.
            with self.assertRaisesRegex(ValueError, "does not match selected control-plane URL"):
                upgrade_fleet.run_fleet_upgrade_orchestrator(apply=True, version="3.2.0", fleet_config=cfg, env_file=wenv, env={"HOME": str(home)}, home=home)
            wenv.write_text(f"{worker.WORKER_TOKEN_ENV_KEY}={SECRET_TOKEN}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not match selected control-plane URL"):
                upgrade_fleet.run_fleet_upgrade_orchestrator(apply=True, version="3.2.0", fleet_config=cfg, env={"HOME": str(home)}, home=home)
            # Worker preflight failure (after Cloud Gate readyz) aborts BEFORE mutating local_cli and scrubs secrets.
            local_called: list[bool] = []
            pre_rep = upgrade_fleet.run_fleet_upgrade_orchestrator(
                apply=True, version="3.2.0", fleet_config=cfg, env={"HOME": str(home), worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}, home=home,
                http_get=lambda *_a: (200, _readyz("3.2.0"), None),
                worker_status_fn=lambda **_kw: (_ for _ in ()).throw(worker_service.WorkerServiceError(f"down {SECRET_TOKEN}")),
                self_update_fn=lambda **_kw: (local_called.append(True), {"ok": True})[1],
            )
            pre_step = next(s for s in pre_rep["steps"] if s["step"] == "preflight")
            local_step = next(s for s in pre_rep["steps"] if s["step"] == "local_cli")
            self.assertEqual((pre_rep["ok"], local_called, local_step["status"], "down" in pre_step["error"], SECRET_TOKEN not in json.dumps(pre_rep)), (False, [], "aborted", True, True))
            # Skipping worker upgrade still forwards an explicit --worker-host to fleet doctor.
            doc_hosts: list[str | None] = []
            sw_rep = upgrade_fleet.run_fleet_upgrade_orchestrator(
                apply=True, version="3.2.0", fleet_config=cfg, worker_host="mac-mini.local", skip_local=True, skip_cloud_gate=True, skip_worker=True,
                doctor_fn=lambda **kw: (doc_hosts.append(kw["worker_host"]), doctor_fleet.FleetReport("3.2.0", None, (), (), 1))[1],
                env={"HOME": str(home)}, home=home,
            )
            self.assertEqual((sw_rep["ok"], doc_hosts), (True, ["mac-mini.local"]))

            # Cloud Gate version mismatch fails closed with docker/gate.Dockerfile remediation before touching worker.
            now = [0.0]
            cg_rep = upgrade_fleet.run_fleet_upgrade_orchestrator(
                apply=True, version="3.2.0", fleet_config=cfg, skip_local=True, skip_worker=True, cloud_gate_timeout=3.0,
                http_get=lambda *_a: (200, _readyz("3.1.0"), None),
                sleep=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0], env={"HOME": str(home)}, home=home,
            )
            cg_step = next(s for s in cg_rep["steps"] if s["step"] == "cloud_gate")
            self.assertEqual((cg_rep["ok"], cg_step["ok"], "docker/gate.Dockerfile" in cg_step["remediation"]), (False, False, True))

    def test_upgrade_cli_fleet_flag_conflicts(self) -> None:
        for argv, exp in ((["--fleet", "--repo", ".", "--json"], "--fleet cannot be combined"), (["--fleet", "--pin-only", "--json"], "--pin-only"), (["--worker-host", "mac-mini.local", "--json"], "require --fleet")):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = upgrade.main(argv)
            self.assertEqual((rc, exp in buf.getvalue()), (2, True))


if __name__ == "__main__":
    unittest.main()
