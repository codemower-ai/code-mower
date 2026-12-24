"""Offline unit tests for `code_mower.worker_upgrade` and `doctor_fleet` worker_host isolation."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

if str(p := Path(__file__).resolve().parents[1] / "src") not in sys.path:
    sys.path.insert(0, str(p))

from code_mower import doctor_fleet, worker, worker_drain, worker_service, worker_upgrade  # noqa: E402

SECRET_TOKEN, DRAIN_TOKEN, GATE_URL = "cmw-secret-tok-999", "drain-cas-tok-777", "https://gate.example.com"
DRAIN_ID, OTHER_DRAIN_ID = "1111222233334444", "aaaa222233334444"


def _dres(wid: str = "*", reason: str = "r", *, drained: bool = True, in_flight: int = 0, tok: str = DRAIN_TOKEN, did: str = DRAIN_ID) -> dict[str, Any]:
    return {"ok": True, "worker_id": wid, "draining": True, "drained": drained, "in_flight_jobs": in_flight, "reason": reason, "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": did, "drain_token": tok}


def _host_ok(wid: str = "mac-1", ver: str = "3.1.0", url: str = GATE_URL) -> dict[str, Any]:
    return {"ok": True, "healthy": True, "running": True, "control_plane_auth_ready": True, "worker_id": wid, "control_plane_url": url, "version": ver}


def _upd_ok(wid: str = "mac-1", ver: str = "3.2.0", host: str | None = "mac-mini.local", *, restarted: bool = True, running: bool = True) -> dict[str, Any]:
    return {"ok": True, "status": "updated", "host": host or "local", "before_version": "3.1.0", "after_version": ver, "restart": {"ok": True, "restarted": restarted}, "service": {"ok": True, "healthy": True, "running": running, "version": ver, "worker_id": wid}}


def _status_snap(workers: list[dict[str, Any]], *, draining: list[dict[str, Any]] | None = None, global_draining: bool = False) -> dict[str, Any]:
    d_list = draining or []
    in_flight = sum(int(w.get("in_flight_jobs", 0)) for w in workers)
    return {"schema": worker_drain.WORKER_STATUS_SCHEMA, "draining": bool(d_list), "global_draining": global_draining, "drained": global_draining and in_flight == 0, "in_flight_jobs": in_flight, "draining_workers": d_list, "workers": workers}


def _wrow(wid: str, ver: str, seen: float, *, stale: bool = False, status: str = "online", draining: bool = False, drained: bool = False) -> dict[str, Any]:
    return {"worker_id": wid, "version": ver, "last_seen_at": seen, "stale": stale, "status": status, "in_flight_jobs": 0, "draining": draining, "drained": drained}


class WorkerUpgradeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_preflight_validates_actual_local_service_env_url_normalization_and_auth_ready(self) -> None:
        seen_env_file: list[Any] = []
        with mock.patch.object(worker_service, "run_worker_service_status", side_effect=lambda **kw: (seen_env_file.append(kw.get("env_file")), _host_ok())[1]):
            wid, err = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=f"{GATE_URL}/", token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", env={}, home=self.tmp)
        self.assertEqual((wid, err, seen_env_file), ("mac-1", None, [None]))

        for bad_st, expected in (
            ({**_host_ok(), "healthy": False, "issues": ["launchd down"]}, "launchd down"),
            ({**_host_ok(), "running": False}, "not verified running"),
            ({**_host_ok(), "control_plane_url_conflict": True}, "conflicting control_plane_url"),
            ({k: v for k, v in _host_ok().items() if k != "control_plane_auth_ready"}, "not auth-ready"),
            ({**_host_ok(), "control_plane_auth_ready": False}, "not auth-ready"),
            (_host_ok(url="https://other.example.com"), "control-plane mismatch"),
            (_host_ok(wid="mac-2"), "worker_id mismatch"),
            (_host_ok(ver="9.0.0"), "ahead of target"),
        ):
            _, err_bad = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id=("mac-1" if "worker_id" in expected else "*"), target_version="3.2.0", worker_status_fn=lambda _st=bad_st, **_kw: _st)
            self.assertIn(expected, err_bad or "")

        _, err_dr = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="mac-1", target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=lambda *_a, **_kw: _status_snap([], draining=[{"worker_id": "*", "reason": "ops", "requested_by": "alice", "requested_at": 5.0, "drain_id": OTHER_DRAIN_ID}], global_draining=True))
        self.assertIn("already active", err_dr or "")
        # Unregistered worker fails closed in preflight; SSH subprocess receives sanitized env without worker token.
        _, err_unreg = worker_upgrade.preflight_worker_host(ssh_host=None, cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="mac-1", target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), status_fn=lambda *_a, **_kw: _status_snap([_wrow("other-1", "3.1.0", 50.0)]))
        self.assertIn("not registered", err_unreg or "")
        ssh_envs: list[dict[str, str]] = []
        def _fake_ssh(cmd: list[str], **kw: Any) -> Any:
            ssh_envs.append(dict(kw.get("env") or {}))
            return mock.Mock(returncode=0, stdout=json.dumps({"action": "service.status", **_host_ok()}), stderr="")
        wid_ssh, err_ssh = worker_upgrade.preflight_worker_host(ssh_host="mac-mini.local", cp_url=GATE_URL, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", run=_fake_ssh, env={"PATH": "/usr/bin", worker.WORKER_TOKEN_ENV_KEY: SECRET_TOKEN}, home=self.tmp)
        self.assertEqual((wid_ssh, err_ssh, worker.WORKER_TOKEN_ENV_KEY in ssh_envs[0]), ("mac-1", None, False))
        # Remote SSH workers must reject both HTTP and HTTPS loopback control-plane URLs.
        for loop_url in ("http://127.0.0.1:8080", "https://127.0.0.1:8443", "https://localhost:8443", "https://127.1:8443", "https://2130706433:8443", "https://[::ffff:127.0.0.1]:8443", "https://[::1]:8443"):
            _, err_loop = worker_upgrade.preflight_worker_host(ssh_host="mac-mini.local", cp_url=loop_url, token=SECRET_TOKEN, worker_id="*", target_version="3.2.0", allow_insecure_localhost=True, worker_status_fn=lambda _u=loop_url, **_kw: _host_ok(url=_u))
            self.assertIsNotNone(err_loop, msg=f"url={loop_url}")
            if loop_url.startswith("https://"):
                self.assertIn("loopback", err_loop or "", msg=f"url={loop_url}")
            with self.assertRaises((worker.WorkerError, worker_drain.WorkerDrainError)):
                worker_upgrade.upgrade_worker_safely(cp_url=loop_url, token=SECRET_TOKEN, target_version="3.2.0", ssh_host="mac-mini.local", allow_insecure_localhost=True, worker_status_fn=lambda _u=loop_url, **_kw: _host_ok(url=_u))

    def test_happy_path_revalidates_drain_ownership_and_rejects_pre_restart_heartbeats(self) -> None:
        order, seen_reason, polls, now = [], [""], [0], [0.0]

        def _status(*_a: Any, **_kw: Any) -> dict[str, Any]:
            polls[0] += 1
            if polls[0] == 1:
                order.append("revalidate_drain")
                return _status_snap([_wrow("mac-1", "3.2.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": seen_reason[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True)
            if polls[0] == 2:
                # Post-update baseline sample sees an in-install heartbeat at t=112.0 from the old process.
                return _status_snap([_wrow("mac-1", "3.2.0", 112.0)])
            if polls[0] == 3:
                # Still at t=112.0 -> MUST NOT satisfy convergence!
                return _status_snap([_wrow("mac-1", "3.2.0", 112.0)])
            return _status_snap([_wrow("mac-1", "3.2.0", 120.0)])

        res = worker_upgrade.upgrade_worker_safely(
            cp_url=f"{GATE_URL}/", token=SECRET_TOKEN, target_version="3.2.0", ssh_host="mac-mini.local",
            worker_status_fn=lambda **_kw: _host_ok(ver="3.2.0"),
            drain_fn=lambda *_a, **kw: (order.append("drain"), seen_reason.__setitem__(0, kw["reason"]), self.assertTrue(kw["if_not_draining"]), _dres("*", kw["reason"]))[3],
            worker_update_fn=lambda **kw: (order.append("update"), _upd_ok("mac-1", "3.2.0", kw["host"]))[1],
            resume_fn=lambda *_a, **kw: (order.append("resume"), self.assertEqual((kw["expected_drain_token"], kw["expected_reason"]), (DRAIN_TOKEN, seen_reason[0])), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[2],
            status_fn=_status, sleep=lambda s: now.__setitem__(0, now[0] + s), monotonic=lambda: now[0],
        )
        self.assertEqual((res["ok"], order, polls[0]), (True, ["drain", "revalidate_drain", "update", "resume"], 4))
        for secret in (SECRET_TOKEN, DRAIN_TOKEN):
            self.assertNotIn(secret, json.dumps(res))

        # Convergence rejects nonpositive/NaN timeouts and responses arriving past deadline.
        for bad_to in (0.0, -5.0, float("nan")):
            with self.assertRaises((worker.WorkerError, worker_drain.WorkerDrainError)):
                worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", settle_timeout=bad_to, worker_status_fn=lambda **_kw: _host_ok())
        clk = [0.0]
        def _slow_status(*_a: Any, **_kw: Any) -> dict[str, Any]:
            clk[0] += 10.0
            return _status_snap([_wrow("mac-1", "3.2.0", 200.0)])
        self.assertFalse(worker_upgrade.wait_worker_converged(_slow_status, GATE_URL, SECRET_TOKEN, wid="*", old_wid="mac-1", expected_wid="mac-1", target_version="3.2.0", pre_upgrade_seen={"mac-1": 100.0}, timeout_seconds=5.0, sleep=lambda _s: None, monotonic=lambda: clk[0]))

        # Failed or missing post-restart baseline sample fails closed; unverified restart/runtime fails closed.
        for bad_post, expected_err in (
            (worker_drain.WorkerDrainError("status unreachable"), "post-restart heartbeat baseline"),
            (_status_snap([]), "missing post-restart heartbeat baseline"),
        ):
            seen_r2, st_calls = [""], [0]
            def _st_bp(*_a: Any, _bp: Any = bad_post, _sr: list[str] = seen_r2, _sc: list[int] = st_calls, **_kw: Any) -> dict[str, Any]:
                _sc[0] += 1
                if _sc[0] == 1:
                    return _status_snap([_wrow("mac-1", "3.2.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True)
                if isinstance(_bp, BaseException):
                    raise _bp
                return _bp
            res_fp = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(ver="3.2.0"), drain_fn=lambda *_a, _sr=seen_r2, **kw: (_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1], worker_update_fn=lambda **_kw: _upd_ok("mac-1", "3.2.0"), resume_fn=lambda *_a, **_kw: {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0}, status_fn=_st_bp)
            self.assertEqual((res_fp["ok"], expected_err in res_fp["error"]), (False, True))

        for bad_upd, exp_u in ((_upd_ok("mac-1", "3.2.0", restarted=False), "restart.restarted!=true"), (_upd_ok("mac-1", "3.2.0", running=False), "runtime verification failed")):
            sr_u = [""]
            res_bu = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), drain_fn=lambda *_a, _sr=sr_u, **kw: (_sr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1], worker_update_fn=lambda _u=bad_upd, **_kw: _u, resume_fn=lambda *_a, **_kw: {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0}, status_fn=lambda *_a, _sr=sr_u, **_kw: _status_snap([_wrow("mac-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": _sr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True))
            self.assertEqual((res_bu["ok"], exp_u in res_bu["error"], res_bu["resume"]["ok"]), (False, True, True))

    def test_revalidation_failure_aborts_before_update_and_cas_resume_handles_conflicts_and_interrupts(self) -> None:
        # Unregistered targeted worker in /worker/status aborts BEFORE update and releases drain via CAS.
        sr_nr, nr_res = [""], []
        res_nr = worker_upgrade.upgrade_worker_safely(cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(), drain_fn=lambda *_a, **kw: (sr_nr.__setitem__(0, kw["reason"]), _dres("*", kw["reason"]))[1], status_fn=lambda *_a, **_kw: _status_snap([_wrow("other-1", "3.1.0", 100.0, draining=True, drained=True)], draining=[{"worker_id": "*", "reason": sr_nr[0], "requested_by": "fleet-upgrade", "requested_at": 1.0, "drain_id": DRAIN_ID}], global_draining=True), worker_update_fn=lambda **_kw: self.fail("must not update unregistered worker"), resume_fn=lambda *_a, **kw: (nr_res.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 0})[1])
        self.assertEqual((res_nr["ok"], "not registered" in res_nr["error"], nr_res), (False, True, [DRAIN_TOKEN]))

        res_lost = worker_upgrade.upgrade_worker_safely(
            cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0",
            worker_status_fn=lambda **_kw: _host_ok(),
            drain_fn=lambda *_a, **kw: _dres("*", kw["reason"], did=DRAIN_ID),
            status_fn=lambda *_a, **_kw: _status_snap([], draining=[{"worker_id": "*", "reason": "other", "requested_by": "ops", "requested_at": 2.0, "drain_id": OTHER_DRAIN_ID}], global_draining=True),
            worker_update_fn=lambda **_kw: self.fail("must not update when drain ownership was lost"),
            resume_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainConflictError("HTTP 409", status_code=409)),
        )
        self.assertEqual((res_lost["ok"], res_lost["self_update"], res_lost["resume"]["conflict"]), (False, None, True))
        self.assertIn("cleared or replaced", res_lost["error"])

        res_409 = worker_upgrade.upgrade_worker_safely(
            cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(),
            drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainConflictError("HTTP 409", status_code=409)),
            worker_update_fn=lambda **_kw: self.fail("must not update"), resume_fn=lambda *_a, **_kw: self.fail("must not resume on 409 acquire"),
        )
        self.assertEqual((res_409["ok"], res_409["resume"]), (False, None))

        res_tok: list[str] = []
        res_to = worker_upgrade.upgrade_worker_safely(
            cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(),
            drain_fn=lambda *_a, **_kw: (_ for _ in ()).throw(worker_drain.WorkerDrainError(f"timed out {SECRET_TOKEN}", drain_token=DRAIN_TOKEN)),
            worker_update_fn=lambda **_kw: self.fail("must not update"),
            resume_fn=lambda *_a, **kw: (res_tok.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 1})[1],
        )
        self.assertEqual((res_to["ok"], res_tok, res_to["resume"]["ok"]), (False, [DRAIN_TOKEN], True))
        for secret in (SECRET_TOKEN, DRAIN_TOKEN):
            self.assertNotIn(secret, json.dumps(res_to))

        int_tok: list[str] = []
        with mock.patch.object(worker_drain, "request_worker_drain", side_effect=lambda *_a, **kw: _dres("*", kw["reason"], drained=False, in_flight=1)), mock.patch.object(worker_drain, "fetch_worker_status", side_effect=KeyboardInterrupt("sigint")), self.assertRaises(KeyboardInterrupt):
            worker_upgrade.upgrade_worker_safely(
                cp_url=GATE_URL, token=SECRET_TOKEN, target_version="3.2.0", worker_status_fn=lambda **_kw: _host_ok(),
                resume_fn=lambda *_a, **kw: (int_tok.append(kw["expected_drain_token"]), {"ok": True, "worker_id": "*", "draining": False, "in_flight_jobs": 1})[1],
            )
        self.assertEqual(int_tok, [DRAIN_TOKEN])

    def test_doctor_fleet_explicit_worker_host_probed_even_with_readyz_worker_pool(self) -> None:
        probed_w: list[str | None] = []
        rep = doctor_fleet.run_fleet_doctor(
            fleet_repos=[], worker_host="worker-only.local", cloud_gate_url=GATE_URL, target_version="3.2.0",
            offline=False, skip_smoke=True, rules_check_fn=lambda: ({"status": "ok"}, 0),
            gh_api=lambda *_a, **_kw: (None, 404, None),
            http_probe=lambda url, _t: (200, json.dumps({"schema": worker_service._CLOUD_GATE_HEALTH_SCHEMA, "status": "ok", "version": "3.2.0", "worker_pool": {"online_workers": 1, "versions": ["3.2.0"]}}), None),
            runner_status_fn=lambda *_a, **_kw: self.fail("must not probe legacy Actions runners"),
            worker_status_fn=lambda h, _t: (probed_w.append(h), {"ok": True, "healthy": True, "running": True, "version": "3.1.0"})[1],
            env={}, home=self.tmp,
        )
        host_chks = [c for c in rep.checks if c.name == "fleet.worker_host"]
        self.assertEqual((probed_w, len(host_chks), host_chks[0].status), (["worker-only.local"], 1, doctor_fleet.STATUS_FAIL))


if __name__ == "__main__":
    unittest.main()
