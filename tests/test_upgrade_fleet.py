"""Offline unit tests for `code-mower upgrade --fleet`."""
from __future__ import annotations

import io
import json
import os
import plistlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

if str(p := Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(p))

from code_mower import doctor_fleet, upgrade, upgrade_fleet, worker_drain, worker_service  # noqa: E402

SECRET_TOKEN, DRAIN_TOKEN, GATE_URL = "cmw-secret-fleet-tok-999", "drain-secret-cas-tok-777", "https://gate.example.com"


def _readyz(ver: str) -> tuple[int, bytes, None]:
    return 200, json.dumps({"schema": worker_service._CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "version": ver}).encode(), None


def _dres(wid: str = "*", reason: str = "r", *, drained: bool = True, in_flight: int = 0, tok: str = DRAIN_TOKEN) -> dict[str, Any]:
    return {"ok": True, "worker_id": wid, "draining": True, "drained": drained, "in_flight_jobs": in_flight, "reason": reason, "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": "d-1", "drain_token": tok}


class UpgradeFleetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.fleet_cfg = self.tmp / "fleet.json"
        self.fleet_cfg.write_text(json.dumps({"repos": ["owner/repo"], "cloud_gate_url": GATE_URL, "runners_host": "mac-mini.local"}), encoding="utf-8")

    def _run(self, **kw: Any) -> dict[str, Any]:
        kw.setdefault("fleet_config", self.fleet_cfg)
        kw.setdefault("env", {})
        kw.setdefault("home", self.tmp)
        kw.setdefault("worker_status_fn", lambda **_k: {"ok": True, "healthy": True, "worker_id": kw.get("worker_id") or "mac-1", "control_plane_url": GATE_URL, "version": "3.1.0"})
        return upgrade_fleet.run_fleet_upgrade_orchestrator(**kw)

    def test_dry_run_previews_all_five_phases_without_mutating_or_leaking_token(self) -> None:
        calls: list[str] = []
        report = self._run(
            apply=False, fetch_version=lambda: "9.9.0", env={"CODE_MOWER_FLEET_REPOS": "owner/env-repo"},
            local_update_fn=lambda **kw: (calls.append(f"local:{kw['apply']}"), {"ok": True, "status": "dry_run", "command": ["pipx", "install", "code-mower==9.9.0"]})[1],
            run=lambda *_a, **_kw: self.fail("dry-run must not run subprocess"), resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN),
            readyz_get_fn=lambda *_a: self.fail("dry-run must not probe /readyz"),
            drain_fn=lambda *_a, **_kw: self.fail("dry-run must not drain"), worker_update_fn=lambda **_kw: self.fail("dry-run must not update"),
            resume_fn=lambda *_a, **_kw: self.fail("dry-run must not resume"), doctor_fn=lambda **_kw: self.fail("dry-run must not run doctor"),
        )
        self.assertEqual((report["ok"], report["mode"], report["status"], report["target_version"], calls), (True, "dry_run", "dry_run", "9.9.0", ["local:False"]))
        self.assertEqual([s["step"] for s in report["steps"]], ["discovery", "local_cli", "cloud_gate", "worker", "doctor"])
        self.assertEqual((report["steps"][0]["repos"], report["steps"][4]["repos"]), (["owner/env-repo"], ["owner/env-repo"]))
        self.assertEqual((report["steps"][2]["status"], report["steps"][2]["action"]), ("dry_run", "verify_readyz"))
        self.assertEqual([a["action"] for a in report["steps"][3]["planned_actions"]], ["drain", "worker_self_update", "resume"])
        text = upgrade_fleet.render_fleet_upgrade_text(report)
        self.assertNotIn(SECRET_TOKEN, json.dumps(report) + text)
        self.assertIn("--apply", text)

    def test_apply_happy_path_cas_drain_cloud_gate_verify_and_doctor_isolation(self) -> None:
        order, doc_kwargs, seen_reason = [], {}, [""]
        rz_seq, now_r = [_readyz("3.1.0"), _readyz("3.2.0")], [0.0]
        report = self._run(
            version="3.2.0", apply=True,
            readyz_get_fn=lambda *_a: (order.append("cloud_gate"), rz_seq.pop(0))[1],
            sleep=lambda s: now_r.__setitem__(0, now_r[0] + s), monotonic=lambda: now_r[0],
            resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN),
            local_update_fn=lambda **kw: (order.append("local_cli"), {"ok": True, "status": "updated", "current_version": "3.1.0", "new_version": kw["version"]})[1],
            drain_fn=lambda url, tok, **kw: (order.append("drain"), seen_reason.__setitem__(0, kw["reason"]), self.assertTrue(kw["if_not_draining"] and kw["reason"].startswith("fleet upgrade to 3.2.0 [")), _dres("*", kw["reason"]))[3],
            worker_update_fn=lambda **kw: (order.append("worker_self_update"), self.assertEqual((kw["version"], kw["host"], kw["apply"]), ("3.2.0", "mac-mini.local", True)), {"ok": True, "status": "updated", "host": "mac-mini.local", "before_version": "3.1.0", "after_version": "3.2.0"})[2],
            resume_fn=lambda url, tok, **kw: (order.append("resume"), self.assertEqual((url, tok, kw["worker_id"], kw["expected_drain_token"], kw["expected_reason"], kw["expected_requested_by"]), (GATE_URL, SECRET_TOKEN, "*", DRAIN_TOKEN, seen_reason[0], "fleet-upgrade")), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[2],
            doctor_fn=lambda **kw: (order.append("doctor"), doc_kwargs.update(kw), {"status": "pass", "summary": {"failures": 0, "passed": 5}, "checks": []})[2],
        )
        self.assertEqual((report["ok"], order, rz_seq, doc_kwargs["cloud_gate_url"], doc_kwargs["worker_host"]), (True, ["local_cli", "cloud_gate", "cloud_gate", "drain", "worker_self_update", "resume", "doctor"], [], GATE_URL, "mac-mini.local"))
        self.assertEqual(report["steps"][2]["status"], "verified")
        for secret in (SECRET_TOKEN, DRAIN_TOKEN):
            self.assertNotIn(secret, json.dumps(report) + upgrade_fleet.render_fleet_upgrade_text(report))

        # Cloud Gate /readyz timeout fails closed with docker/gate.Dockerfile remediation & skips worker.
        now_rf = [0.0]
        rep_rf = self._run(version="3.2.0", apply=True, skip_local=True, cloud_gate_timeout=4.0, readyz_get_fn=lambda *_a: _readyz("3.1.0"), sleep=lambda s: now_rf.__setitem__(0, now_rf[0] + s), monotonic=lambda: now_rf[0], resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN), drain_fn=lambda *_a, **_kw: self.fail("must not drain"))
        self.assertEqual((rep_rf["ok"], "did not reach v3.2.0" in rep_rf["steps"][2]["error"], "docker/gate.Dockerfile" in rep_rf["steps"][2]["remediation"], rep_rf["steps"][3]["status"]), (False, True, True, "skipped"))

        # --skip-worker discovers Cloud Gate URL from valid worker.env, and fails closed on invalid explicit --env-file.
        w_env = self.tmp / "worker.env"
        w_env.write_text(f"CODE_MOWER_CONTROL_PLANE_URL={GATE_URL}\n", encoding="utf-8")
        os.chmod(w_env, 0o600)
        bare_cfg = self.tmp / "bare.json"
        bare_cfg.write_text(json.dumps({"repos": ["owner/repo"]}), encoding="utf-8")
        rep_sw = self._run(version="3.2.0", fleet_config=bare_cfg, env_file=w_env, apply=True, skip_local=True, skip_worker=True, skip_doctor=True, readyz_get_fn=lambda *_a: _readyz("3.2.0"))
        self.assertEqual((rep_sw["ok"], rep_sw["steps"][0]["cloud_gate_url"], rep_sw["steps"][2]["status"]), (True, GATE_URL, "verified"))
        with self.assertRaises(upgrade_fleet.UpgradeFleetError):
            self._run(version="3.2.0", fleet_config=bare_cfg, env_file=self.tmp / "missing.env", apply=True, skip_local=True, skip_worker=True, skip_doctor=True)

        # Scoped convergence waits out old_wid, ignores other hosts, and doctor_fleet isolates worker_host from legacy runners_host.
        doc2, now_t, polls_t = {}, [0.0], [0]
        def _st_t(*_a: Any, **_kw: Any) -> dict[str, Any]:
            polls_t[0] += 1
            if polls_t[0] == 1:
                return {"draining_workers": [], "global_draining": False, "workers": []}
            return {"workers": [{"worker_id": "other-host", "stale": False, "version": "3.1.0"}, {"worker_id": "mac-1", "stale": polls_t[0] > 2, "version": "3.1.0"}, {"worker_id": "mac-2", "stale": False, "version": "3.2.0"}]}
        rep_t = self._run(version="3.2.0", fleet_config=bare_cfg, worker_host="worker-only.local", apply=True, skip_local=True, skip_cloud_gate=True, resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN), status_fn=_st_t, drain_fn=lambda *_a, **kw: _dres("*", kw["reason"]), worker_update_fn=lambda **_kw: {"ok": True, "status": "updated", "service": {"worker_id": "mac-2"}}, resume_fn=lambda *_a, **_kw: {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0}, doctor_fn=lambda **kw: (doc2.update(kw), {"status": "fail", "summary": {"failures": 1}, "checks": [{"name": "fleet.worker", "status": "fail", "message": "mismatch"}]})[1], sleep=lambda s: now_t.__setitem__(0, now_t[0] + s), monotonic=lambda: now_t[0])
        self.assertEqual((rep_t["ok"], rep_t["steps"][2]["status"], polls_t[0], doc2["cloud_gate_url"], doc2["worker_host"], len(rep_t["steps"][4]["failed_checks"])), (False, "skipped", 3, GATE_URL, "worker-only.local", 1))

        probed_w: list[str | None] = []
        d_rep = doctor_fleet.run_fleet_doctor(fleet_repos=[], worker_host="worker-only.local", target_version="3.2.0", offline=False, skip_smoke=True, rules_check_fn=lambda: ({"status": "ok"}, 0), runner_status_fn=lambda *_a, **_kw: self.fail("must not probe legacy runners"), worker_status_fn=lambda h, _t: (probed_w.append(h), {"ok": True, "healthy": True, "running": True, "version": "3.2.0"})[1], env={}, home=self.tmp)
        self.assertEqual((probed_w, d_rep.failures), (["worker-only.local"], 0))

        now_c = [0.0]
        rep_nc = self._run(version="3.2.0", apply=True, skip_local=True, skip_cloud_gate=True, skip_doctor=True, worker_settle_timeout=4.0, resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN), status_fn=lambda *_a, **_kw: {"draining_workers": [], "global_draining": False, "workers": [{"worker_id": "mac-1", "stale": False, "version": "3.1.0"}]}, drain_fn=lambda *_a, **kw: _dres("*", kw["reason"]), worker_update_fn=lambda **_kw: {"ok": True, "status": "updated"}, resume_fn=lambda *_a, **_kw: {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0}, sleep=lambda s: now_c.__setitem__(0, now_c[0] + s), monotonic=lambda: now_c[0])
        self.assertEqual((rep_nc["ok"], "convergence:" in rep_nc["steps"][3]["error"]), (False, True))

    def test_cas_conflict_recovery_prechecks_recheck_and_shared_venv(self) -> None:
        # Worker self-update failure resumes atomically with expected_drain_token & scrubs secrets.
        ev1 = []
        rep1 = self._run(version="3.2.0", apply=True, skip_local=True, skip_cloud_gate=True, worker_id="w1", resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN), drain_fn=lambda *_a, **kw: (ev1.append("drain"), _dres("w1", kw["reason"]))[1], worker_update_fn=lambda **_kw: (_ for _ in ()).throw(worker_service.WorkerServiceError(f"ssh boom {SECRET_TOKEN} {DRAIN_TOKEN}")), resume_fn=lambda *_a, **kw: (ev1.append(("resume", kw["expected_drain_token"])), {"ok": True, "worker_id": "w1", "draining": False, "in_flight_jobs": 0})[1], doctor_fn=lambda **_kw: self.fail("doctor must not run"))
        self.assertEqual((rep1["ok"], ev1, rep1["steps"][3]["resume"]["ok"], rep1["steps"][4]["status"]), (False, ["drain", ("resume", DRAIN_TOKEN)], True, "skipped"))
        for secret in (SECRET_TOKEN, DRAIN_TOKEN):
            self.assertNotIn(secret, json.dumps(rep1) + upgrade_fleet.render_fleet_upgrade_text(rep1))

        # Drain wait timeout carrying exc.drain_token releases ONLY that exact drain token; 409 on acquire NEVER resumes.
        ev2 = []
        rep2 = self._run(version="3.2.0", apply=True, skip_local=True, skip_cloud_gate=True, drain_timeout=30.0, resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN), drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainError(f"timed out ({SECRET_TOKEN})", drain_token=DRAIN_TOKEN)), worker_update_fn=lambda **_kw: self.fail("must not update"), resume_fn=lambda *_a, **kw: (ev2.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 1})[1])
        self.assertEqual((rep2["ok"], ev2, rep2["steps"][3]["self_update"], rep2["steps"][3]["resume"]["ok"]), (False, [DRAIN_TOKEN], None, True))
        rep_409_acq = self._run(version="3.2.0", apply=True, skip_local=True, skip_cloud_gate=True, resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN), drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainConflictError("HTTP 409", status_code=409)), worker_update_fn=lambda **_kw: self.fail("must not update"), resume_fn=lambda *_a, **_kw: self.fail("must not resume after 409 acquire"))
        self.assertEqual((rep_409_acq["ok"], rep_409_acq["steps"][3]["resume"]), (False, None))

        # 409 on resume records conflict cleanly without masking failure.
        rep_409_res = self._run(version="3.2.0", apply=True, skip_local=True, skip_cloud_gate=True, resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN), drain_fn=lambda *_a, **kw: _dres("*", kw["reason"]), worker_update_fn=lambda **_kw: {"ok": True, "status": "updated"}, resume_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainConflictError("HTTP 409", status_code=409)))
        self.assertEqual((rep_409_res["ok"], rep_409_res["steps"][3]["resume"]["conflict"]), (False, True))

        # Phase 0 rejects unhealthy / conflicting control_plane_url / mismatched worker / active drain BEFORE mutating CLI or probing Cloud Gate.
        for bad_st, expected in (
            ({"ok": True, "healthy": False, "issues": ["launchd down"], "worker_id": "mac-1", "control_plane_url": GATE_URL}, "launchd down"),
            ({"ok": True, "healthy": True, "control_plane_url_conflict": True, "worker_id": "mac-1", "control_plane_url": GATE_URL}, "conflicting control_plane_url"),
            ({"ok": True, "healthy": True, "worker_id": "mac-1", "control_plane_url": "https://other.example.com"}, "control-plane mismatch"),
        ):
            rep_pre0 = self._run(version="3.2.0", apply=True, local_update_fn=lambda **_kw: self.fail("must not upgrade CLI"), readyz_get_fn=lambda *_a: self.fail("must not probe gate"), worker_status_fn=lambda _st=bad_st, **_kw: _st, resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN))
            self.assertEqual((rep_pre0["ok"], rep_pre0["steps"][1]["status"], rep_pre0["steps"][2]["status"], expected in rep_pre0["steps"][3]["error"]), (False, "skipped", "skipped", True))
        rep_pre_dr = self._run(version="3.2.0", apply=True, skip_local=True, skip_cloud_gate=True, worker_id="w1", resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN), status_fn=lambda *_a, **_kw: {"global_draining": True, "draining_workers": [{"worker_id": "*", "reason": "ops", "requested_by": "alice", "requested_at": 5.0}]}, drain_fn=lambda *_a, **_kw: self.fail("must not drain"), resume_fn=lambda *_a, **_kw: self.fail("must not resume"))
        self.assertIn("already active", rep_pre_dr["steps"][3]["error"])

        # KeyboardInterrupt during drain_and_wait polling still releases the acquired drain_token via on_acquired.
        int_res: list[str] = []
        with mock.patch.object(worker_drain, "request_worker_drain", side_effect=lambda *_a, **kw: _dres("*", kw["reason"], drained=False, in_flight=1)), mock.patch.object(worker_drain, "fetch_worker_status", side_effect=[{"draining_workers": [], "global_draining": False, "workers": []}, KeyboardInterrupt("sigint")]), self.assertRaises(KeyboardInterrupt):
            self._run(version="3.2.0", apply=True, skip_local=True, skip_cloud_gate=True, resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN), resume_fn=lambda *_a, **kw: (int_res.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 1})[1])
        self.assertEqual(int_res, [DRAIN_TOKEN])

        # Scoped drain identity drift during wait aborts BEFORE worker_self_update and releases drain_token.
        ws_post = [{"ok": True, "healthy": True, "worker_id": "mac-1", "control_plane_url": GATE_URL, "version": "3.1.0"}, {"ok": True, "healthy": True, "worker_id": "mac-2", "control_plane_url": GATE_URL, "version": "3.1.0"}]
        res_post: list[str] = []
        rep_pd = self._run(version="3.2.0", apply=True, skip_local=True, skip_cloud_gate=True, worker_id="mac-1", worker_status_fn=lambda **_kw: ws_post.pop(0), resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN), drain_fn=lambda *_a, **kw: _dres("mac-1", kw["reason"]), worker_update_fn=lambda **_kw: self.fail("must not update drifted worker"), resume_fn=lambda *_a, **kw: (res_post.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "mac-1", "draining": False, "in_flight_jobs": 0})[1])
        self.assertEqual((rep_pd["ok"], "worker_id mismatch" in rep_pd["steps"][3]["error"], res_post), (False, True, [DRAIN_TOKEN]))

        # Worker identity re-checked after Phase 3 fails closed if worker_id changed before drain.
        ws_seq = [{"ok": True, "healthy": True, "worker_id": "mac-1", "control_plane_url": GATE_URL, "version": "3.1.0"}, {"ok": True, "healthy": True, "worker_id": "mac-2", "control_plane_url": GATE_URL, "version": "3.1.0"}]
        rep_drift = self._run(version="3.2.0", apply=True, skip_local=True, worker_id="mac-1", readyz_get_fn=lambda *_a: _readyz("3.2.0"), worker_status_fn=lambda **_kw: ws_seq.pop(0), resolve_connection_fn=lambda **_kw: (GATE_URL, SECRET_TOKEN), drain_fn=lambda *_a, **_kw: self.fail("must not drain stale worker_id"))
        self.assertEqual((rep_drift["ok"], "worker_id mismatch" in rep_drift["steps"][3]["error"]), (False, True))

        pl = self.tmp / worker_service.DEFAULT_PLIST_REL
        pl.parent.mkdir(parents=True)
        pl.write_bytes(plistlib.dumps({"Label": worker_service.LAUNCHAGENT_LABEL, "ProgramArguments": [str(self.tmp / "venvA/bin/python"), "-P", "-m", "code_mower.worker"]}))
        for mode_apply in (False, True):
            rep_sh = self._run(fleet_config=None, version="3.2.0", apply=mode_apply, skip_cloud_gate=True, skip_worker=True, cli_executable=self.tmp / "venvA/bin/python", local_update_fn=lambda **_kw: self.fail("must not mutate shared venv"))
            self.assertEqual((rep_sh["ok"], "shares the active local worker interpreter" in rep_sh["steps"][1]["error"]), (False, True))
        self.assertFalse(upgrade_fleet._shares_local_worker_venv(self.tmp, {}, self.tmp / "venvB/bin/python"))
        with self.assertRaisesRegex(upgrade_fleet.UpgradeFleetError, "older than installed CLI"):
            self._run(fleet_config=None, fetch_version=lambda: "0.0.1")

    def test_invalid_flags_single_repo_conflicts_and_cli_dispatch(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            for argv in (["--fleet", "--version", "not-a-version", "--json"], ["--fleet", "--cloud-gate-timeout", "-1", "--json"], ["--fleet", "--repo", str(self.tmp), "--json"], ["--fleet", "--to-zero-workflow", "--json"], ["--fleet", "--pin-only", "--json"], ["--version", "3.2.0", "--json"]):
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    rc = upgrade.main(argv)
                self.assertEqual((rc, json.loads(out.getvalue())["status"]), (2, "error"), msg=f"argv={argv}")
            out_ok = io.StringIO()
            with redirect_stdout(out_ok):
                rc_ok = upgrade.main(["--fleet", "--fleet-config", str(self.fleet_cfg), "--version", "3.2.0", "--skip-local", "--skip-worker", "--json"])
            self.assertEqual((rc_ok, json.loads(out_ok.getvalue())["mode"]), (0, "dry_run"))


if __name__ == "__main__":
    unittest.main()
